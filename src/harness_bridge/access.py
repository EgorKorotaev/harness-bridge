from harness_bridge.i18n import fragment
from harness_bridge.recovery import Recovery
from harness_bridge.interactive import permission
from pathlib import Path

MODES = {"base": "Штатный", "auto": "Автономный", "full": "Полный"}


class Access(Recovery):
    def current_session(self):
        s = self.s
        sid = s.get("current_session")
        if not sid:
            # Migrate only from an actual Telegram conversation, never from an indexed thread.
            last = s.one("""select sid from jobs where mid is not null and sid is not null
                            and state in ('running','done','ready','queued','steered')
                            order by rowid desc limit 1""")
            if last:
                sid = last["sid"]
                s.put("current_session", sid)
        return sid

    def rights(self, sid):
        ses = self.session(sid)
        mode = ses["mode"]
        left = max(0, int(ses["until"] - self.s.now()))
        duration = (
            f"{fragment(self.s, ' · ещё ')}{left // 60}:{left % 60:02d}"
            if ses["until"]
            else (fragment(self.s, " · на сессию") if mode != "base" else "")
        )
        name = "Codex" if ses["h"] == "codex" else "OpenCode"
        policy = (
            "Автономный — в песочнице проекта. Полный — вне песочницы."
            if ses["h"] == "codex"
            else "Автономный — файлы проекта. Полный — также за его пределами. Запреты OpenCode сохраняются."
        )
        epoch = self.s.get("epoch:" + sid, 0)
        keys = [
            (
                fragment(self.s, MODES[m]) + fragment(self.s, " · 15 мин" if n else " · на сессию"),
                "grant",
                sid,
                m,
                n,
                epoch,
            )
            for m in ("full", "auto")
            for n in (0, 900)
            if m != mode or bool(n) != bool(ses["until"])
        ]
        if ses["until"]:
            keys.append(("Продлить на 15 мин", "extend", sid, mode, ses["until"]))
        if mode != "base":
            keys.append(("Отозвать доступ", "revoke", sid))
        keys.append(("Закрыть", "close"))
        self.say(
            f"{name} · {Path(ses['path']).name}\n{ses['title']}{fragment(self.s, '\nСейчас · ')}{fragment(self.s, MODES[mode])}{duration}\n\n{fragment(self.s, policy)}{fragment(self.s, '\nБез администрирования. Отзыв прерывает ход, но не гарантирует остановку внешних процессов.')}",
            keys,
            menu=True,
            localize=False,
        )

    def setmode(self, sid, mode, seconds):
        s = self.s
        if mode != "base" and self.active(sid):
            return self.say("Смена режима доступна после завершения хода.")
        deadline = s.now() + seconds if seconds else 0
        s.put("epoch:" + sid, s.get("epoch:" + sid, 0) + 1)
        s.sql("update sessions set mode=?,until=? where sid=?", mode, deadline, sid)
        s.event("mode", sid, mode=mode, seconds=seconds)
        if mode == "base":
            job = self.active(sid)
            if job and job["state"] == "running":
                self.stop(job["id"])

    def revoke(self):
        self.s.sql(
            """delete from buttons where json_extract(action,'$[0]') in ('grant','extend')"""
        )
        active = {t.sid for t in self.live.values() if t.session.get("mode", "base") != "base"}
        active.update(row[0] for row in self.s.sql("select sid from sessions where mode!='base'"))
        for sid in active:
            self.setmode(sid, "base", 0)

    def tick(self):
        for r in list(
            self.s.sql("select sid from sessions where until>0 and until<=?", self.s.now())
        ):
            self.setmode(r[0], "base", 0)
        super().tick()

    def more(self, op, *a):
        if op in ("access", "grant", "extend", "revoke"):
            if not a or a[0] != self.current_session() or not self.session(a[0]):
                return self.say("Сессия сменилась. Открой /access заново.", menu=True)
            if op == "access":
                return self.rights(a[0])
        if op == "grant":
            if a[-1] != self.s.get("epoch:" + a[0], 0):
                return self.finish_menu("Права уже менялись. Открой /access.")
            if self.active(a[0]):
                return self.finish_menu("Дождись завершения хода и открой /access.")
            self.setmode(*a[:-1])
            return self.finish_menu(
                MODES[a[1]]
                + fragment(self.s, " доступ ")
                + ("на 15 минут" if a[2] else "на сессию")
            )
        if op == "extend":
            sid, mode, until = a
            if self.session(sid)["until"] == until and until > self.s.now():
                self.s.sql("update sessions set until=until+900 where sid=?", sid)
                for t in self.live.values():
                    if t.sid == sid:
                        t.session["until"] = until + 900
                        if hasattr(t, "worker"):
                            t.commands.put(("extend", until + 900))
                return self.finish_menu("Доступ продлён на 15 минут")
            return self.finish_menu("Срок уже изменился. Открой /access.")
        if op == "revoke":
            self.setmode(a[0], "base", 0)
            return self.finish_menu("Доступ отозван")
        return super().more(op, *a)

    def command(self, cmd, rest, mid):
        if cmd == "/access":
            sid = self.current_session()
            if not sid or not self.session(sid):
                return self.say("Сначала выбери сессию через /codex или /opencode.")
            if rest:
                return self.say("Вызови /access без аргументов для текущей сессии.")
            return self.rights(sid)
        if cmd == "/revoke":
            self.revoke()
            return self.say("Повышения сняты. Остановку смотри в /status.")
        return super().command(cmd, rest, mid)

    def ask(self, j, request, answers=None):
        sid = self.job(j)["sid"]
        ses = self.session(sid)
        if self.job(j)["state"] == "external" or (
            j in self.live and self.live[j].session.get("reconnect")
        ):
            return super().ask(j, request, answers)
        if request["method"] == "permission":
            p = request["params"]
            inside = False
            if p["action"] in ("read", "edit", "write") and p.get("resources"):
                inside = all(
                    Path(x).is_absolute() and Path(x).resolve().is_relative_to(Path(ses["path"]))
                    for x in p["resources"]
                )
            if ses["mode"] == "full" or ses["mode"] == "auto" and inside:
                if not ses["until"] or self.s.now() < ses["until"]:
                    self.s.event("auto_permission", sid, mode=ses["mode"])
                    return self.control(j, "answer", permission(request, True))
        return super().ask(j, request, answers)

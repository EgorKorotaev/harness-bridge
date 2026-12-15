"""Queue controls carry server-side job IDs and never redirect to another turn."""

from harness_bridge.i18n import fragment

import json

from harness_bridge import cards
from harness_bridge import channels
from harness_bridge import cleanup
from harness_bridge.catalog import safe, visible
from harness_bridge.dialog_state import label
from harness_bridge.store import uid


def waiting(s, sid):
    return list(s.sql("select * from jobs where sid=? and state='queued' order by rowid", sid))


def release(app, sid):
    s = app.s
    if app.active(sid) or s.get("paused_queue:" + sid):
        return
    rows = waiting(s, sid)
    if rows and rows[0]["turn"] != "local":
        s.sql("update jobs set state='ready' where id=?", rows[0]["id"])
        cards.close(s, "queue:" + rows[0]["id"])


def close_queue(s, j):
    cards.close(s, "queue:" + j)
    cards.close(s, "edit:" + j)


class WorkQueue:
    def enqueue_request(self, mid, sid, body, way):
        s = self.s
        ses = self.session(sid)
        if not ses or not visible(s, sid, ses["path"]):
            return self.say("Диалог недоступен.")
        j = uid()
        s.sql(
            "insert into jobs values(?,?,?,?,?,'held',?,null,?,null)",
            j,
            s.now(),
            mid,
            sid,
            ses["h"],
            json.dumps(body),
            s.now(),
        )
        s.event("route", sid, way=way, job=j)
        s.put("current_session", sid)
        self.react(mid, "👀")
        from harness_bridge.dialog_state import touch

        touch(s, sid, False)
        if self.active(sid) or waiting(s, sid) or s.get("paused_queue:" + sid):
            return self.busy(self.job(j), self.active(sid))
        return self.dispatch(j, sid)

    def busy(self, job, active):
        self.s.sql("update jobs set state='queued' where id=?", job["id"])
        self.react(job["mid"], "😴")
        self.queue_card(job["sid"], job["id"])

    def queue_card(self, sid, j):
        s = self.s
        job = self.job(j)
        if not job or job["state"] != "queued" or job["sid"] != sid:
            return self.say("Сообщение уже вышло из очереди.", menu=True)
        a = self.active(sid)
        pos = next(i for i, row in enumerate(waiting(s, sid), 1) if row["id"] == j)
        body = json.loads(job["body"])
        keys = []
        if job["turn"] == "local" and self.s.get("remote_marker:" + j):
            marker = self.s.get("remote_marker:" + j)
            if not body.get("files") and not body.get("note"):
                keys.append(("Уточнить сейчас", "queue_op", sid, "remote_steer", j, marker))
            keys.append(("Прервать и отправить", "queue_op", sid, "remote_interrupt", j, marker))
        if a and a["state"] == "running" and a["turn"] and a["id"] in self.live:
            if not any(body.get(k) for k in ("files", "note", "goal", "native")):
                keys.append(("Уточнить сейчас", "queue_op", sid, "steer", j, a["id"]))
            keys.append(("Прервать и отправить", "queue_op", sid, "replace", j, a["id"]))
        keys.append(
            [("Изменить", "queue_op", sid, "edit", j), ("Удалить", "queue_op", sid, "drop", j)]
        )
        if s.get("paused_queue:" + sid):
            keys.append(("Очередь на паузе", "queue_op", sid, "show"))
        self.say(
            label(s, self.session(sid))
            + f"{fragment(self.s, '\n🕓 В очереди · позиция ')}{pos}\n"
            + safe(body.get("text") or "Вложение")[:120],
            keys,
            job["mid"],
            {"sid": sid, "job": j, "ui": "queue:" + j},
            localize=False,
        )

    def pause_queue(self, sid):
        self.s.put("paused_queue:" + sid, True)
        self.s.sql("update jobs set state='queued' where sid=? and state='ready'", sid)

    def queue_op(self, sid, op, j=None, turn=None):
        s = self.s
        a = self.active(sid)
        state = channels.get(s, sid)
        if op == "stop":
            if j and (not a or a["id"] != j):
                return self.say("Ход сменился.", menu=True)
            if turn and not j and (a or turn != [state.get("version"), state.get("anchor")]):
                return self.say("Ход сменился.", menu=True)
            if not a and not state.get("busy"):
                return self.say("Нет активного хода.", menu=True)
            if not a:
                if self.session(sid)["h"] != "opencode":
                    return self.say("Останови локальный ход Codex на ПК.", menu=True)
                return self.more("stop_background", sid, state["version"], state["anchor"])
            self.pause_queue(sid)
            if a and a["state"] == "running":
                if self.stop(a["id"]):
                    s.put("stop_report:" + a["id"], True)
                    return self.finish_menu("Запрошена остановка")
                return self.say("Остановка не подтверждена.", menu=True)
        if op in ("remote_steer", "remote_interrupt"):
            row = self.job(j)
            if (
                not row
                or row["sid"] != sid
                or row["state"] != "queued"
                or row["turn"] != "local"
                or a
                or s.get("remote_marker:" + j) != turn
                or s.get("paused_queue:" + sid)
            ):
                return self.say("Проверь очередь заново.", menu=True)
            if self.session(sid)["mode"] != "base":
                return self.say("Сначала отзови повышение.", menu=True)
            close_queue(s, j)
            s.sql("update jobs set state='held',turn=null where id=?", j)
            return self.more("remote", j, op.removeprefix("remote_"), turn)
        if op in ("drop", "edit", "steer", "replace", "card"):
            job = self.job(j)
            if not job or job["sid"] != sid or job["state"] != "queued":
                return self.say("Сообщение уже вышло из очереди.", menu=True)
            if op == "card":
                return self.queue_card(sid, j)
            if op == "edit":
                return self.say(
                    "Ответь на эту карточку новым текстом. Вложения сохранятся.",
                    route={"ui": "edit:" + j, "edit_job": j, "job": j},
                )
            if op == "drop":
                s.sql("update jobs set state='cancelled' where id=?", j)
                close_queue(s, j)
                if not waiting(s, sid):
                    s.put("paused_queue:" + sid, False)
                release(self, sid)
                return self.finish_menu("Убрано из очереди")
            if not a or a["id"] != turn or a["state"] != "running":
                return self.say("Ход уже сменился. Сообщение осталось в очереди.")
            if op == "steer":
                if not self.control(turn, "steer", json.loads(job["body"])["text"]):
                    return self.say("Уточнение недоступно.")
            elif not self.stop(turn):
                return self.say("Остановка недоступна.")
            s.sql(
                "update jobs set state=?,turn=? where id=?",
                "steering" if op == "steer" else "replacement",
                turn,
                j,
            )
            close_queue(s, j)
            return self.finish_menu("Принято")
        rows = waiting(s, sid)
        if op == "resume":
            cards.close(s, "stop:" + sid)
            s.put("paused_queue:" + sid, False)
            release(self, sid)
            return self.finish_menu("Очередь продолжена")
        if op == "clear":
            if j != [r["id"] for r in rows]:
                return self.say(
                    "Убрать все сообщения из очереди?",
                    [
                        ("Да", "queue_op", sid, "clear", [r["id"] for r in rows]),
                        ("Назад", "queue_op", sid, "show"),
                    ],
                    menu=True,
                )
            cards.close(s, "stop:" + sid)
            for row in rows:
                close_queue(s, row["id"])
            s.sql("update jobs set state='cancelled' where sid=? and state='queued'", sid)
            s.put("paused_queue:" + sid, False)
            return self.finish_menu("Очередь очищена")
        lines = [label(s, self.session(sid)), f"{fragment(self.s, 'В очереди · ')}{len(rows)}"]
        keys = []
        if s.get("paused_queue:" + sid):
            keys.append(("Продолжить очередь", "queue_op", sid, "resume"))
        offset = turn if op == "show" and isinstance(turn, int) else 0
        for i, row in enumerate(rows[offset : offset + 10], offset + 1):
            lines.append(str(i) + ". " + safe(json.loads(row["body"])["text"])[:90])
            keys.append(
                (f"{fragment(self.s, 'Сообщение ')}{i}", "queue_op", sid, "card", row["id"])
            )
        nav = [
            (t, "queue_op", sid, "show", None, p)
            for t, p in (("←", offset - 10), ("→", offset + 10))
            if 0 <= p < len(rows)
        ]
        if nav:
            keys.append(nav)
        if rows:
            keys.append(("Очистить очередь", "queue_op", sid, "clear"))
        return self.say("\n".join(lines), keys + [("Закрыть", "close")], menu=True)

    def edit_queued(self, j, m):
        job = self.job(j)
        if (
            not job
            or job["state"] != "queued"
            or not self.allowed(job["sid"])
            or not m.get("text", "").strip()
        ):
            return self.say("Изменение не выполнено. Проверь очередь.")
        body = json.loads(job["body"])
        body["text"] = m["text"].strip()
        self.s.sql("update jobs set body=? where id=?", json.dumps(body), j)
        cards.close(self.s, "edit:" + j)
        return self.queue_card(job["sid"], j)

    def revoke_sessions(self, sid=None):
        s = self.s
        lines = ["🔒 Базовые права"]
        for r in list(s.sql("select * from sessions where (? is null or sid=?)", sid, sid)):
            key = r["sid"]
            s.put("prop_rev:" + key, uid())
            if r["mode"] == "base":
                continue
            a = self.active(key)
            if a:
                self.pause_queue(key)
                if a["state"] == "running":
                    s.put("stop_report:" + a["id"], True)
            self.setmode(key, "base", 0)
            desc = label(s, r) if visible(s, key, r["path"]) else "Скрытый диалог"
            if a and a["state"] == "running":
                desc += " · " + (
                    "остановка запрошена"
                    if self.job(a["id"])["state"] == "stopping"
                    else "остановка не подтверждена"
                )
            lines.append(desc)
        return self.say(
            "\n".join(lines) if len(lines) > 1 else "Повышенных прав нет.",
            [("Закрыть", "close")],
            menu=True,
        )

    def end_chat(self, sid, decision="clear", expected=None):
        s = self.s
        a = self.active(sid)
        channel = channels.get(s, sid)
        if expected is not None and not (a or channel.get("busy")):
            return self.say("Ход уже завершён. Открой /chats заново.", menu=True)
        if a or channel.get("busy"):
            token = [a["id"] if a else None, channel.get("version"), channel.get("anchor")]
            if expected != token:
                return self.say(
                    "Задание ещё выполняется.",
                    [
                        ("Продолжить на ПК", "ui_end", sid, "pc", token),
                        ("Остановить и очистить", "ui_end", sid, "stop_clear", token),
                        ("Отмена", "close"),
                    ],
                    menu=True,
                )
            if decision == "stop_clear":
                if a and a["state"] == "ready":
                    self.pause_queue(sid)
                    return self.close_chat(sid)
                if not a and self.session(sid)["h"] == "opencode":
                    return self.more(
                        "stop_background", sid, channel["version"], channel["anchor"], True
                    )
                result = self.queue_op(sid, "stop")
                if a and s.get("stop_report:" + a["id"]):
                    s.put("finish_after:" + a["id"], True)
                return result
            if a:
                if self.session(sid)["mode"] != "base":
                    return self.say(
                        "При завершении повышенного хода права отзываются. Остановить и очистить историю в Telegram?",
                        [
                            ("Остановить и очистить", "ui_end", sid, "stop_clear", token),
                            ("Отмена", "close"),
                        ],
                        menu=True,
                    )
                s.put("quiet_job:" + a["id"], True)
                if waiting(s, sid):
                    self.pause_queue(sid)
        return self.close_chat(sid, clear=decision == "clear")

    def close_chat(self, sid, *, clear=True):
        s = self.s
        channels.set_channel(s, sid, False, owner=self.owner)
        s.put("ended:" + sid, True)
        s.put("await_delivery:" + sid, False)
        s.put("prop_rev:" + sid, uid())
        if self.session(sid)["mode"] != "base":
            self.setmode(sid, "base", 0)
        for row in s.sql("select id from jobs where sid=?", sid):
            cards.end(s, row[0])
            close_queue(s, row[0])
        cards.close(s, "native:" + sid)
        if clear:
            cleanup.clear_closed(s, sid, self.owner)
        return self.finish_menu("Диалог закрыт в Telegram")

from harness_bridge.i18n import fragment
import json
from harness_bridge import retry_jobs
from harness_bridge.engine import Engine
from harness_bridge.routing import forwarded, attachments
from harness_bridge.catalog import safe
from harness_bridge.store import WriteBusy


WAIT_FOR_CARD = object()


class Recovery(Engine):
    def pause(self, on):
        s = self.s
        s.put("pause", on)
        s.put("next", None)
        s.expire_controls()
        if on:
            for j in list(self.live):
                self.stop(j)
            s.sql("update jobs set state='held' where state in ('queued','ready')")
            s.sql("update sessions set mode='base',until=0")
        s.event("pause" if on else "resume", source="bridge")

    def receive(self, updates):
        s = self.s
        now = s.now()
        initial = not s.get("initialized")
        last = s.get("last_poll", now)
        if now - last >= s.get("offline", 1800) and not initial:
            s.put("cutoff", now)
            s.put("next", None)
            s.expire_controls()
            s.event("reconnected", source="bridge", gap=now - last)
        s.accept(self.owner, updates, initial)
        if len(updates) < 100:
            s.put("initialized", True)
        s.put("last_poll", now)

    def process(self, row):
        s = self.s
        u = json.loads(row["body"])
        m = u.get("message", {})
        stale = (
            row["state"] == "historical"
            or s.get("pause")
            or row["state"] != "released"
            and m.get("date", s.now()) < s.get("cutoff", 0)
        )
        if stale:
            if not m:
                s.sql("update inbox set state='ignored' where id=?", row["id"])
                return
            text = m.get("text", m.get("caption", "")).strip()
            if not forwarded(m) and (text.startswith("/") or "reply_to_message" in m):
                s.sql("update inbox set state='old' where id=?", row["id"])
                if row["state"] != "historical" and not s.get("pause") and not s.get("prompted"):
                    s.put("ask_review", True)
            else:
                s.sql("update inbox set state='ignored' where id=?", row["id"])
                self.note(
                    m["message_id"],
                    dict(
                        text=text,
                        files=m.get("_files", attachments(m)),
                        date=m.get("date", s.now()),
                    ),
                    quiet=True,
                )
            return
        c = u.get("callback_query")
        if c and s.now() - row["at"] < 6 and self.awaiting_card(c):
            # Telegram may display a new keyboard before we commit its message ID.
            # Keep the original input in order and recheck all permissions on receipt.
            return WAIT_FOR_CARD
        return self.consume(row)

    def awaiting_card(self, callback):
        return self.s.one(
            """select 1 from buttons b join outbox o on json_extract(o.route,'$.group')=b.groupid
               where b.id=? and b.owner=? and b.mid is null and b.expires>?
                 and o.state='sending' and (o.method='sendMessage' or
                     (o.method='editMessageText' and json_extract(o.body,'$.message_id')=?))""",
            callback.get("data"), self.owner, self.s.now(), callback["message"]["message_id"],
        )

    def pending_decisions(self):
        from harness_bridge.catalog import visible

        for row in self.s.sql(
            """select * from jobs where state in ('interrupted','held','unknown')
               order by at desc,rowid desc"""
        ):
            sid = row["sid"]
            if not sid or ((ses := self.session(sid)) and visible(self.s, sid, ses["path"])):
                yield row

    def review(self, page=0):
        s = self.s
        count = s.one("select count(*) from inbox where state='old'")[0]
        top = s.one("select max(id) from inbox where state='old'")[0]
        keys = (
            [
                ("👀 Посмотреть", "review", top),
                ("📤 Всё актуально", "release", top),
                ("🗑️ Проехали", "discard", top),
            ]
            if count
            else []
        )
        jobs = list(self.pending_decisions())
        page = max(0, min(page, (len(jobs) - 1) // 10))
        start = page * 10
        lines = [f"{fragment(self.s, '📨 Требуется решение · ')}{len(jobs) + count}"]
        if count:
            lines.append(f"{fragment(self.s, 'Отложено после перерыва · ')}{count}")
        if not jobs and not count:
            lines.append(fragment(s, "Список пуст."))
        for n, row in enumerate(jobs[start : start + 10], start + 1):
            state = "ожидает" if row["state"] == "held" else "прервано"
            if row["state"] == "unknown":
                state = "связь потеряна"
            ref = f" · №{row['mid']}" if retry_jobs.option(s, row) else ""
            lines.append(
                f"{n}. {row['h']}{ref} · {fragment(s, state)}\n"
                + safe(json.loads(row["body"]).get("text") or "Вложение")[:100]
            )
            options = []
            retry_jobs.add_options(s, row, options, n)
            if row["state"] == "unknown":
                options.append(("🔍 " + fragment(s, "Проверить ") + str(n), "oc_check", row["id"]))
            if row["state"] == "held" and row["sid"]:
                options.append((f"{fragment(self.s, '📤 Отправить ')}{n}", "resume", row["id"]))
            if row["state"] != "unknown":
                options.append((f"{fragment(self.s, '🗑️ Снять ')}{n}", "dismiss", row["id"], page))
            keys.append(options)
        nav = []
        if page:
            nav.append(("‹ Назад", "recover_ui", page - 1))
        if start + 10 < len(jobs):
            nav.append(("Дальше ›", "recover_ui", page + 1))
        if nav:
            keys.append(nav)
        lines.append(
            fragment(self.s, "Не подтверждено отправок · ")
            + str(s.one("select count(*) from outbox where state='unknown'")[0])
        )
        keys.append([("‹ Статус", "diagnose"), ("Закрыть", "close")])
        self.say("\n".join(lines), keys, menu=True, localize=False)

    def more(self, op, *a):
        s = self.s
        if op in ("retry_input", "fetch_output", "drop_retry"):
            return retry_jobs.action(self, op, *a)
        if op == "dismiss":
            changed = s.sql(
                "update jobs set state='cancelled' where id=? and state in ('held','interrupted')",
                a[0],
            )
            if changed.rowcount:
                retry_jobs.clear(s, a[0])
            self.toast = "Запрос снят" if changed.rowcount else "Список изменился"
            return self.review(*a[1:])
        if op in ("review", "release", "discard"):
            if op == "review":
                lines = []
                for row in s.sql(
                    "select * from inbox where state='old' and id<=? order by id", a[0]
                ):
                    m = json.loads(row["body"])["message"]
                    lines.append(safe(m.get("text", m.get("caption", "файл")))[:140])
                for i in range(0, len(lines), 20):
                    self.say("\n".join(lines[i : i + 20]))
                return self.review()
            s.sql(
                "update inbox set state=? where state='old' and id<=?",
                "released" if op == "release" else "ignored",
                a[0],
            )
            s.put("prompted", False)
            self.toast = "Решение принято"
            return self.review()
        return super().more(op, *a)

    def command(self, cmd, rest, mid):
        if cmd == "/recovery":
            return self.review()
        if cmd in ("/start", "/help", "/menu"):
            return self.home()
        if cmd == "/commands":
            return self.say(
                "/codex или /opencode · выбор, добавь текст для задания\n"
                "/goal текст · новая цель, /pc · с компьютера\n"
                "/actions · действия диалога, /settings · Plan, /review /fork /compact\n"
                "/goal · управление целью Codex или OpenCode. Используй Reply для выбора диалога.\n"
                "Ответ через Reply вернётся в исходную сессию. Остальное — заметки.\n"
                "/cancel /find /status /queue /stop /access /revoke /voice /notes /stats /private /recovery\n"
                "/save ID заметки · /file codex путь · /file opencode путь\n"
                "/clear · очистка истории в Telegram для одной сессии"
            )
        return super().command(cmd, rest, mid)

    def pump(self):
        s = self.s
        for row in list(
            s.sql(
                "select * from inbox where state in ('new','historical','released') order by id limit 25"
            )
        ):
            try:
                if s.atomic(self.process, row) is WAIT_FOR_CARD:
                    break
            except WriteBusy:
                # The action did not run. Leave this update for the next cycle.
                return
            except Exception as e:
                s.sql("update inbox set state='failed' where id=?", row["id"])
                s.event("input_failed", source="bridge", error=type(e).__name__)
                if row["state"] != "historical":
                    self.say(
                        "Не удалось обработать запрос. Проверь доступность клиента и выбранную сессию."
                    )
        if (
            s.get("ask_review")
            and not s.get("pause")
            and not s.one("select id from inbox where state='new'")
        ):
            self.review()
            s.put("ask_review", False)
            s.put("prompted", True)
        self.tick()

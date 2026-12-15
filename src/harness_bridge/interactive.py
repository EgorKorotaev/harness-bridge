from harness_bridge.i18n import fragment
import json
from html import escape
from harness_bridge.catalog import Catalog, safe
from harness_bridge.store import uid


def fields(req):
    p = req["params"]
    if req["method"] == "form":
        return p["fields"]
    if req["method"].endswith("requestUserInput"):
        return [
            dict(key=q["id"], title=q["question"], type="string", options=q.get("options") or [])
            for q in p["questions"]
        ]
    return []


def permission(req, yes):
    m = req["method"]
    if m == "permission":
        return [m, req["id"], dict(decision="once" if yes else "reject")]
    if m == "item/permissions/requestApproval":
        result = dict(permissions=req["params"]["permissions"] if yes else {}, scope="turn")
    else:
        result = dict(decision="accept" if yes else "decline")
    return dict(id=req["id"], result=result)


def permission_card(ses, request, lang="ru"):
    scope = (
        "до конца хода" if request["method"] == "item/permissions/requestApproval" else "однократно"
    )
    details = {
        k: v
        for k, v in request["params"].items()
        if k not in ("threadId", "turnId", "itemId", "sessionID") and v is not None
    }
    reason = details.pop("reason", None) or details.pop("message", None)
    command = details.pop("command", None)
    can_accept = True
    if isinstance(command, str) and command:
        # Show the original shell input without JSON quoting or duplicated parsed actions.
        details.pop("commandActions", None)
        if request["method"] == "item/commandExecution/requestApproval":
            # The bridge sends "accept" only, never a persistent policy amendment.
            decisions = details.pop("availableDecisions", None)
            can_accept = decisions is None or "accept" in decisions
            details.pop("proposedExecpolicyAmendment", None)
            details.pop("startedAtMs", None)
    elif command is not None:
        details["command"] = command
        command = None
    blocks = [command] if command else []
    if details:
        blocks.append(json.dumps(details, ensure_ascii=False, indent=2))
    scope = fragment(lang, scope)
    heading = f"{ses['h']} · {ses['title']}\n" + fragment(lang, "Разрешение · ") + scope
    if reason:
        heading += "\n" + str(reason)
    path = str(ses["path"])
    raw = "\n".join([heading, path, *blocks])
    if not blocks or safe(raw) != raw or len(raw.encode("utf-16-le")) > 7600:
        return (
            fragment(
                lang,
                "<b>Разрешение</b>\nДействие нельзя показать целиком. Проверь в локальном клиенте.",
            ),
            None,
        )
    card = f"<b>{escape(heading, quote=False)}</b>\n<code>{escape(path, quote=False)}</code>"
    for block in blocks:
        card += "\n<pre>" + escape(block, quote=False) + "</pre>"
    return card, scope if can_accept else None


class Interactive(Catalog):
    def control(self, j, op, arg=None):
        t = self.live.get(j)
        if not t:
            return False
        t.commands.put((op, arg))
        return True

    def busy(self, job, active):
        j = job["id"]
        a = active["id"]
        keys = [("В очередь", "queue", j, a)]
        if active["state"] == "running" and active["turn"] and a in self.live:
            if not any(json.loads(job["body"]).get(k) for k in ("files", "note", "goal")):
                keys.append(("Форс · уточнить", "steer", j, a))
            keys.append(("Прервать и отправить", "replace", j, a))
        self.say(
            job["h"] + fragment(self.s, " · занят"), keys + [("Отмена", "cancel", j)], job["mid"]
        )

    def stop(self, j):
        if j in self.live and self.live[j].stopped:
            self.s.sql("update jobs set state='stopping' where id=? and state='running'", j)
            return True
        if self.control(j, "stop"):
            self.live[j].stopped = True
            self.s.sql("update jobs set state='stopping' where id=?", j)
            self.s.sql("update questions set state='expired' where job=? and state='waiting'", j)
            return True

    def more(self, op, *args):
        s = self.s
        if op == "retry_question":
            q = args[0]
            row = s.one("select * from questions where id=? and state='waiting'", q)
            old = s.one(
                "select * from outbox where id=? and state in ('unknown','failed')",
                s.get("undelivered:" + q),
            )
            if (
                not row
                or not old
                or (
                    self.job(row["job"])["state"] != "external"
                    and (row["job"] not in self.live or self.job(row["job"])["state"] != "running")
                )
            ):
                return self.say("Запрос уже закрыт.", menu=True)
            route = json.loads(old["route"])
            if route.get("question") != q or route.get("job") != row["job"]:
                return self.say("Запрос устарел.", menu=True)
            s.sql("delete from buttons where groupid=?", route["group"])
            s.sql("update questions set state='expired' where id=?", q)
            s.put("undelivered:" + q, None)
            request, answers = json.loads(row["body"])
            return self.ask(row["job"], request, answers)
        if op in ("queue", "replace", "steer"):
            j, a = args
            job = self.job(j)
            active = self.active(job["sid"])
            if job["state"] != "held" or not active or active["id"] != a:
                return self.say(
                    "Ход сменился. Отправить отдельным запросом?",
                    [("Отправить", "resume", j), ("Отмена", "cancel", j)],
                    menu=True,
                )
            if op == "steer":
                if active["state"] != "running" or not self.control(
                    a, "steer", json.loads(job["body"])["text"]
                ):
                    return self.say("Нет активного хода.")
                s.sql("update jobs set state='steering',turn=? where id=?", a, j)
            elif op == "replace":
                if not self.stop(a):
                    return self.say("Остановка недоступна.")
                s.sql("update jobs set state='replacement',turn=? where id=?", a, j)
            else:
                s.sql("update jobs set state='queued' where id=?", j)
                self.react(job["mid"], "😴")
            return self.say("Принято · /status", menu=True)
        if op == "resume":
            return self.dispatch(args[0], self.job(args[0])["sid"])
        if op == "drop":
            s.sql("update jobs set state='cancelled' where id=? and state='queued'", args[0])
            return self.say("Очередь обновлена.", menu=True)
        if op == "stop":
            return self.say("Останавливаю." if self.stop(args[0]) else "Ход завершён.", menu=True)
        if op == "answer":
            return self.answer(*args, True)
        if op == "approve":
            return self.answer(args[0], True, True, approval_mid=self.edit)
        return super().more(op, *args)

    def ask(self, j, request, answers=None):
        s = self.s
        q = uid()
        job = self.job(j)
        sid = job["sid"]
        ses = self.session(sid)
        fs = fields(request)
        answers = answers or {}
        title = f"{ses['h']} · {ses['title']}\n{ses['path']}\n"
        if fs:
            f = fs[len(answers)]
            title += (
                request["params"].get("title", "")
                + "\n"
                + f.get("title", f["key"])
                + "\n"
                + f.get("description", "")
            )
            title += fragment(self.s, "\nОтветь через Reply") + (
                fragment(s, " через запятую") if f["type"] == "multiselect" else ""
            )
            keys = [
                (o["label"], "answer", q, o.get("value", o["label"])) for o in f.get("options", [])
            ]
            if f["type"] == "boolean":
                keys = [
                    (fragment(s, "Да"), "answer", q, "true"),
                    (fragment(s, "Нет"), "answer", q, "false"),
                ]
        else:
            from harness_bridge.i18n import current

            title, scope = permission_card(ses, request, current(s))
            keys = [(fragment(s, "Отклонить"), "answer", q, False)]
            if scope:
                keys.insert(0, (fragment(self.s, "Разрешить · ") + scope, "approve", q))
            s.event("permission", sid)
        s.sql(
            "insert into questions values(?,?,?,?,'waiting')",
            q,
            j,
            sid,
            json.dumps([request, answers]),
        )
        self.say(
            title,
            keys,
            job["mid"],
            dict(self.s.get("external:" + j) or {}, sid=sid, job=j, question=q, owner=self.owner),
            ttl=3600,
            html=not fs,
        )
        self.react(job["mid"], "🤝")

    def approval_sent(self, j, q, mid):
        if self.s.one(
            """select 1 from routes r join questions q on q.id=r.question
               where r.mid=? and q.id=? and r.job=? and q.job=r.job and r.sid=q.sid
               and q.state='answered' and r.note is null""",
            mid,
            q,
            j,
        ):
            self.s.sql("update questions set state='confirmed' where id=?", q)
            self.s.send("deleteMessage", {"owner": self.owner}, message_id=mid)

    def answer(self, q, value, button, approval_mid=None):
        s = self.s
        row = s.one("select * from questions where id=? and state='waiting'", q)
        external = row and self.job(row["job"])["state"] == "external"
        if (
            not row
            or not external
            and (row["job"] not in self.live or self.job(row["job"])["state"] != "running")
        ):
            if button and self.edit:
                self.toast = "Запрос уже закрыт или ход сменился. Проверь /status."
                return
            return self.say("Этот запрос закрыт или ход сменился. Проверь /status.")
        req, answers = json.loads(row["body"])
        fs = fields(req)
        j = row["job"]
        if not fs:
            if not button or not isinstance(value, bool):
                return self.say("Для разрешения нужна кнопка конкретного запроса.")
            if approval_mid is not None and not s.one(
                "select 1 from routes where mid=? and question=? and job=? and sid=?",
                approval_mid,
                q,
                j,
                row["sid"],
            ):
                return self.say("Этот запрос закрыт или ход сменился. Проверь /status.")
            result = permission(req, value)
        else:
            f = fs[len(answers)]
            try:
                value = {
                    "multiselect": lambda: [x.strip() for x in value.split(",")],
                    "boolean": lambda: {"true": True, "false": False}[value.lower()],
                    "integer": lambda: int(value),
                    "number": lambda: float(value),
                }.get(f["type"], lambda: value)()
            except (KeyError, ValueError):
                return self.say("Проверь формат ответа.")
            answers[f["key"]] = value
            result = (
                ["form", req["id"], dict(answer=answers)]
                if req["method"] == "form"
                else dict(
                    id=req["id"],
                    result=dict(answers={k: dict(answers=[v]) for k, v in answers.items()}),
                )
            )
        s.sql("update questions set state='answered' where id=?", q)
        if len(answers) < len(fs):
            return self.ask(j, req, answers)
        if req["method"] == "async/requestUserInput":
            return self.control(
                j, "steer", "\n".join(f"{f['title']} {answers[f['key']]}" for f in fs)
            )
        if external:
            if req["method"] == "bridge/time/requestApproval":
                # This one-off UI check has no executable input from Telegram.
                if s.get("clock_probe") != j:
                    return self.say("Этот запрос закрыт или ход сменился. Проверь /status.")
                s.put("clock_probe", None)
                s.sql("update jobs set state='done' where id=?", j)
                if value and approval_mid is not None:
                    from datetime import datetime

                    stamp = datetime.now().strftime("%H:%M:%S")
                    s.event("clock_checked", row["sid"], source="bridge", clock=stamp)
                    self.approval_sent(j, q, approval_mid)
                return
            from harness_bridge.clients import oc
            from harness_bridge.catalog import visible

            sid = row["sid"]
            path = "session/" + sid + "/" + req["method"]
            gate = s.get("external:" + j)
            if gate:
                from harness_bridge.channels import valid

                if not valid(s, gate, self.owner) or gate["grant"] != s.get("epoch:" + sid, 0):
                    return self.say("Изменились права или адрес доставки. Проверь /status.")
            if (
                not s.get("notify:" + sid)
                or not visible(s, sid, self.session(sid)["path"])
                or not any(
                    x["id"] == req["id"] and (not gate or x == req["params"])
                    for x in oc(path)["data"]
                )
            ):
                return self.say("Этот запрос закрыт или ход сменился. Проверь /status.")
            oc(path + "/" + req["id"] + "/reply", result[2])
            if gate:
                s.put("answered:" + sid + ":" + req["id"], True)
            s.sql("update jobs set state='done' where id=?", j)
            if approval_mid is not None:
                self.approval_sent(j, q, approval_mid)
            elif gate:
                from harness_bridge.session_feed import retire_question

                retire_question(self, j)
        elif approval_mid is not None:
            self.control(j, "approve", (q, approval_mid, result))
        else:
            self.control(j, "answer", result)
        self.react(self.job(j)["mid"], "🤔")

    def command(self, cmd, rest, mid):
        if cmd == "/edit":
            j, _, text = rest.partition(" ")
            job = self.job(j)
            if job and job["state"] == "queued" and text:
                body = json.loads(job["body"])
                body["text"] = text
                self.s.sql("update jobs set body=? where id=?", json.dumps(body), j)
                return self.say("Обновлено.")
            return self.say("Укажи /edit ID новый текст")
        if cmd in ("/queue", "/stop"):
            keys = []
            lines = ["Очередь · /edit ID текст" if cmd == "/queue" else "Активные ходы"]
            if cmd == "/stop":
                from harness_bridge.session_feed import subscriptions
                from harness_bridge import channels

                for ses in subscriptions(self.s, "opencode"):
                    state = channels.get(self.s, ses["sid"])
                    if state.get("busy") and not self.active(ses["sid"]):
                        keys.append(
                            (
                                fragment(self.s, "Остановить · ") + ses["title"],
                                "stop_background",
                                ses["sid"],
                                state["version"],
                                state["anchor"],
                            )
                        )
            for row in self.s.sql("select * from jobs where state in ('queued','running')"):
                n = len(keys) + 1
                if row["state"] == "running" and cmd == "/stop":
                    lines.append(f"{n}. {row['h']} · " + self.session(row["sid"])["title"])
                    keys.append((f"{fragment(self.s, 'Остановить ')}{n}", "stop", row["id"]))
                if row["state"] == "queued" and cmd == "/queue":
                    lines.append(
                        f"{n}. " + safe(json.loads(row["body"])["text"])[:90] + "\nID " + row["id"]
                    )
                    keys.append((f"{fragment(self.s, 'Убрать ')}{n}", "drop", row["id"]))
            if not keys:
                lines.append("Сейчас пусто.")
            return self.say("\n\n".join(lines), keys + [("Закрыть", "close")])
        return super().command(cmd, rest, mid)

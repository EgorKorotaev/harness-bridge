from harness_bridge.i18n import fragment
import json
from harness_bridge.store import uid

ACTION_COMMANDS = {"/actions", "/settings", "/plan", "/goal", "/review", "/compact", "/fork"}
from harness_bridge.drivers import ADAPTERS

HARNESSES = tuple(ADAPTERS)
MENU_COMMANDS = {
    "/new",
    "/chats",
    "/more",
    "/actions",
    "/start",
    "/help",
    "/menu",
    "/commands",
    "/codex",
    "/goal",
    "/pc",
    "/opencode",
    "/status",
    "/cancel",
    "/stats",
    "/voice",
    "/access",
    "/notes",
    "/queue",
    "/stop",
    "/recovery",
    "/private",
    "/revoke",
    "/clear",
}


def forwarded(m):
    return any(k.startswith("forward_") or k in ("via_bot", "is_automatic_forward") for k in m)


def attachments(m):
    for k in (
        "document",
        "audio",
        "video",
        "voice",
        "photo",
        "animation",
        "video_note",
        "sticker",
    ):
        if k in m:
            a = m[k][-1] if k == "photo" else m[k]
            return [
                dict(
                    kind=k,
                    file=a["file_id"],
                    name=a.get("file_name"),
                    size=a.get("file_size"),
                )
            ]
    return []


class Router:
    def __init__(self, store, owner):
        self.s = store
        self.owner = owner
        self.edit = None
        self.live = {}
        self.temporary = False
        self.command_mid = None
        self.toast = None
        self.browsing = False

    def session(self, sid):
        return self.s.one("select * from sessions where sid=?", sid)

    def active(self, sid):
        return self.s.one(
            "select * from jobs where sid=? and state in ('running','stopping','ready','preparing') order by rowid",
            sid,
        )

    def job(self, j):
        return self.s.one("select * from jobs where id=?", j)

    def react(self, mid, emoji):
        if mid:
            self.s.send(
                "setMessageReaction",
                message_id=mid,
                reaction=[dict(type="emoji", emoji=emoji)],
            )

    def finish_menu(self, text=""):
        """Only for terminal actions on service cards, never for a conversation reply."""
        if self.edit is None:
            if self.command_mid:
                self.s.send("deleteMessage", {"owner": self.owner}, message_id=self.command_mid)
                self.command_mid = None
            return
        self.toast = text
        if not self.s.retire_card(self.owner, self.edit):
            self.s.send("deleteMessage", {"owner": self.owner}, message_id=self.edit)
        self.edit = None

    def say(
        self, text, buttons=(), mid=None, route=None, menu=False, ttl=900, html=False, localize=True
    ):
        s = self.s
        from harness_bridge import i18n

        lang = i18n.current(s)
        if (
            localize
            and not html
            and not (
                route and any(route.get(k) for k in ("release", "preview", "question", "note"))
            )
        ):
            text = i18n.ui_text(s, text)
        if self.browsing and self.edit and not route:
            menu = True
            buttons = list(buttons)
            if buttons and buttons[-1] == ("Закрыть", "close"):
                buttons.pop()
            buttons.append([("‹ Меню", "home"), ("Закрыть", "close")])
        if menu and self.edit and not buttons and not route:
            return self.finish_menu(text)
        body = {"text": text, "parse_mode": "HTML"} if html else {"text": text[:4000]}
        route = dict(route or {})
        if route.get("ui"):
            from harness_bridge.cards import open_view

            open_view(s, route, self.owner)
        if route.get("question") and route.get("sid"):
            from harness_bridge.dialog_state import badge

            body["text"] = badge(s, route["sid"], True) + " " + body["text"]
        if self.temporary and not route.get("question") and not route.get("job"):
            route.update(owner=self.owner, page=s.get(f"page:{self.owner}"))
            if self.command_mid is not None:
                route["command_mid"] = self.command_mid
                self.command_mid = None
                mid = None  # The menu must not quote the command we are about to remove.
        if buttons:
            group = route["group"] = uid()
            keys = []

            def button(label, *act):
                if act[0] not in ("answer", "download") and not (
                    act[0] == "sheet"
                    and len(act) > 2
                    and act[2] == "path"
                    and label not in ("📂 Выбери папку", "↑ На уровень выше", "⌂ Домой")
                ):
                    label = i18n.label(label, lang)
                key = uid()
                s.sql(
                    "insert into buttons values(?,?,?,?,?,null)",
                    key,
                    self.owner,
                    s.now() + ttl,
                    group,
                    json.dumps(act),
                )
                shown = label if len(label) <= 30 else label[:29].rstrip() + "…"
                return dict(text=shown, callback_data=key)

            for entry in buttons:
                line = entry if isinstance(entry, list) else [entry]
                keys.append([button(*item) for item in line])
            body["reply_markup"] = dict(inline_keyboard=keys)
        if menu and self.edit:
            s.send("editMessageText", route, message_id=self.edit, **body)
            self.edit = None
        else:
            if mid:
                body["reply_parameters"] = dict(message_id=mid, allow_sending_without_reply=True)
            s.send("sendMessage", route, **body)

    def callback(self, c):
        s = self.s
        from harness_bridge.i18n import ui_text

        mid = c["message"]["message_id"]
        b = s.one(
            "select * from buttons where id=? and owner=? and mid=?",
            c.get("data"),
            self.owner,
            mid,
        )
        ok = b and b["expires"] > s.now() and not s.get("pause")
        if ok:
            action = json.loads(b["action"])
            if action[0] in ("fulltext", "speak"):
                ok = False
        stale = "Устарело"
        if not ok and b and b["expires"] <= s.now():
            stale = "Срок кнопки истёк. Проверь /status."
        elif not ok and s.get("pause"):
            stale = "Мост на паузе."
        elif not ok and s.one("select 1 from routes where mid=? and question is not null", mid):
            stale = "Карточка закрыта. Проверь /status."
        ack = s.send(
            "answerCallbackQuery",
            callback_query_id=c["id"],
            text=ui_text(s, "Принято" if ok else stale),
        )
        if not ok:
            if b and not s.get("pause") and b["expires"] <= s.now():
                prior = json.loads(b["action"])
                if prior[0] in ("property", "sheet"):
                    from harness_bridge.properties import sheet

                    s.sql("delete from buttons where groupid=?", b["groupid"])
                    self.temporary = True
                    try:
                        return sheet(self, prior[1], notice="Проверь сохранённые настройки.")
                    finally:
                        self.temporary = False
            return
        s.put("model_picker", None)
        if s.get("cover:" + str(mid)) and action[0] in (
            "sheet",
            "native",
            "queue_op",
            "ui_end",
            "history_view",
        ):
            self.temporary = True
            try:
                if action[0] == "native":
                    action[1] = None
                self.action(*action)
                if self.toast:
                    s.sql(
                        "update outbox set body=? where id=?",
                        json.dumps(dict(callback_query_id=c["id"], text=self.toast)),
                        ack,
                    )
            finally:
                self.toast = None
                self.temporary = False
            return
        if action[0] == "download":
            from harness_bridge.artifacts import download

            self.edit = mid
            try:
                download(self, *action[1:])
                s.sql(
                    "update outbox set body=? where id=?",
                    json.dumps(dict(callback_query_id=c["id"], text=self.toast)),
                    ack,
                )
            finally:
                self.edit = None
                self.toast = None
            return
        s.sql("delete from buttons where groupid=?", b["groupid"])
        self.edit = mid
        self.temporary = mid in s.get(f"cards:{self.owner}", [])
        completed_menu = action[0] in (
            "select",
            "resume",
            "create",
            "remote",
            "steer",
            "replace",
        )
        try:
            self.action(*action)
            if self.toast is not None:
                # The sender sees this update only after the input transaction commits.
                body = {"callback_query_id": c["id"]}
                if self.toast:
                    body["text"] = ui_text(s, self.toast)[:180]
                s.sql("update outbox set body=? where id=?", json.dumps(body), ack)
            if self.edit and completed_menu and not self.temporary:
                # Only menu buttons bound to a bot receipt reach this branch.
                s.send("deleteMessage", {"owner": self.owner}, message_id=mid)
                self.edit = None
            if self.edit and not s.retire_card(self.owner, mid):
                s.send(
                    "editMessageReplyMarkup",
                    message_id=mid,
                    reply_markup=dict(inline_keyboard=[]),
                )
        finally:
            self.toast = None
            self.edit = None
            self.temporary = False

    def consume(self, row):
        s = self.s
        u = json.loads(row["body"])
        s.sql("update inbox set state='done' where id=?", row["id"])
        if "callback_query" in u:
            return self.callback(u["callback_query"])
        self.open_picker = None
        self.command_mid = None
        s.put("next", None)
        s.put("model_picker", None)
        m = u["message"]
        ref = m.get("reply_to_message", {}).get("message_id")
        if (
            ref
            and not forwarded(m)
            and not m.get("external_reply")
            and not m.get("text", m.get("caption", "")).strip().startswith("/")
        ):
            sid = s.get("preview:" + str(ref))
            if (
                sid
                and ref in s.get(f"cards:{self.owner}", [])
                and s.one("select 1 from routes where mid=? and sid=?", ref, sid)
            ):
                s.put(f"cards:{self.owner}", [x for x in s.get(f"cards:{self.owner}") if x != ref])
                s.put("cover:" + str(ref), sid)
                s.sql("delete from buttons where mid=?", ref)
                s.send(
                    "editMessageReplyMarkup", message_id=ref, reply_markup=dict(inline_keyboard=[])
                )
        s.next_message(self.owner)
        try:
            return self.message(m)
        finally:
            self.open_picker = None
            self.command_mid = None
            self.temporary = False

    def reply_route(self, m):
        s = self.s
        ref = m.get("reply_to_message", {}).get("message_id")
        r = s.one("select * from routes where mid=?", ref)
        inherited = False
        if ref and not r:
            # Each accepted input already has its own durable job, including pre-upgrade turns.
            parent = m["reply_to_message"]
            if (
                parent.get("from", {}).get("id") == self.owner
                and parent.get("chat", {}).get("id", self.owner) == self.owner
                and not forwarded(parent)
                and not m.get("external_reply")
            ):
                r = s.one(
                    """select sid,null as question,null as note from jobs
                       where mid=? and sid is not null and state in
                       ('ready','preparing','running','queued','steered','done','interrupted','failed','stopped','unknown')
                       and not exists(select 1 from notes where id=?)""",
                    ref,
                    ref,
                )
                inherited = r is not None
        return ref, r, inherited

    def message(self, m):
        s = self.s
        mid = m["message_id"]
        text = m.get("text", m.get("caption", "")).strip()
        body = dict(
            text=text,
            files=m.get("_files", attachments(m)),
            date=m.get("date", s.now()),
        )
        if forwarded(m):
            return self.note(mid, body)
        words = text.split(maxsplit=1)
        cmd = words[0] if words else ""
        rest = words[1] if len(words) > 1 else ""
        if (
            cmd.startswith("/")
            and "@" in cmd
            and not cmd.lower().endswith(("@" + s.get("bot_username", "").lower()))
        ):
            return self.note(mid, body)
        cmd = cmd.lower().split("@")[0]
        if (
            cmd in MENU_COMMANDS
            and text.lower() in (cmd, cmd + ("@" + s.get("bot_username", "").lower()))
            and "text" in m
            and not body["files"]
            and not m.get("reply_to_message")
            and not m.get("external_reply")
            and not m.get("media_group_id")
        ):
            self.command_mid = mid
        if cmd in ACTION_COMMANDS:
            from harness_bridge import actions

            self.command_mid = None
            return actions.route(self, m, cmd, rest.strip())
        if cmd.startswith("/") and cmd[1:] not in HARNESSES:
            self.temporary = True
            return self.command(cmd, rest.strip(), mid)
        h = cmd[1:] if cmd.startswith("/") else None
        if h:
            body["text"] = rest.strip()
        ref, r, inherited = self.reply_route(m)
        sid = r and r["sid"]
        if r and r["question"]:
            if h:
                return self.say("Уточни адресата. Ответ на вопрос отправь отдельно.", mid=mid)
            return self.answer(r["question"], body["text"], False)
        if ref and not r:
            if h or m["reply_to_message"].get("from", {}).get("is_bot"):
                return self.say("Не знаю исходную ветку. Выбери адресата явно без Reply.", mid=mid)
            return self.note(mid, body)
        if r and r["note"] and body.get("goal"):
            return self.say("Для цели выбери диалог Codex. Заметки не запускают задачи.", mid=mid)
        if r and r["note"] and not h:
            return self.note(mid, body)
        if r and r["note"] and h:
            body["note"] = r["note"]
        if not h and not sid:
            return self.note(mid, body)
        if sid and (not self.session(sid) or h and self.session(sid)["h"] != h):
            return self.say("Разные адресаты или недоступная ветка.", mid=mid)
        explicit = bool(sid)
        h = h or self.session(sid)["h"]
        sid = sid or s.get("selected:" + h)
        if not body["text"] and not body["files"]:
            self.temporary = True
            return self.choose(h, None, sid)
        if inherited:
            body["parent_mid"] = ref
        j = uid()
        s.sql(
            "insert into jobs values(?,?,?,?,?,'held',?,null,?,null)",
            j,
            s.now(),
            mid,
            sid,
            h,
            json.dumps(body),
            s.now(),
        )
        way = "self_reply" if inherited else "reply" if r else "command"
        s.event("route", sid, way=way, job=j)
        self.react(mid, "👀")
        ses = self.session(sid)
        if not ses:
            return self.choose(h, j)
        if not explicit and not self.active(sid) and s.now() - ses["last"] >= s.get("idle", 900):
            return self.say(
                f"{h} · {ses['title']}\n{ses['preview'] or '—'}\nКуда отправить?",
                [
                    ("Продолжить", "select", sid, j),
                    ("Новая", "new", h, ses["path"], j),
                    ("Другие", "choose", h, j),
                    ("Отмена", "cancel", j),
                ],
                mid,
            )
        if inherited and (
            self.active(sid) or s.one("select id from jobs where sid=? and state='queued'", sid)
        ):
            s.put("current_session", sid)
            s.sql("update jobs set state='queued' where id=?", j)
            self.react(mid, "😴")
            return
        self.dispatch(j, sid)

    def note(self, mid, body, quiet=False):
        s = self.s
        s.sql(
            "insert or ignore into notes values(?,?,?,'новая')",
            mid,
            body.get("date", s.now()),
            json.dumps(body),
        )
        s.sql("insert or replace into routes(mid,note) values(?,?)", mid, mid)
        s.event("note", key="note:" + str(mid))
        if not quiet:
            self.react(mid, "👀")

    def dispatch(self, j, sid):
        s = self.s
        job = self.job(j)
        ses = self.session(sid)
        if not job or job["state"] != "held" or not ses or ses["h"] != job["h"]:
            return self.say("Запрос устарел.")
        if s.get("archived:" + sid):
            return self.choose(job["h"], j)
        s.sql("update jobs set sid=? where id=?", sid, j)
        s.put("current_session", sid)
        active = self.active(sid)
        if active:
            return self.busy(job, active)
        s.sql("update jobs set state='ready' where id=?", j)
        s.sql("update sessions set last=? where sid=?", s.now(), sid)

    def context(self, ses):
        return ""

    def action(self, op, *args):
        s = self.s
        if op in ("native", "native_submit", "native_page"):
            from harness_bridge import actions

            return actions.callback(self, op, args)
        if op == "select":
            sid, j = args
            ses = self.session(sid)
            if not ses or j and self.job(j)["state"] != "held":
                return self.say("Выбор устарел.")
            h = ses["h"]
            s.put("selected:" + h, sid)
            s.put("current_session", sid)
            s.put("next", None)
            if j:
                return self.dispatch(j, sid)
            return self.say(
                f"{h} · {ses['title']}{fragment(self.s, '\nОтветь через Reply.')}",
                route=dict(sid=sid),
            )
        if op == "cancel":
            if args[0]:
                s.sql(
                    "update jobs set state='cancelled' where id=? and state='held'",
                    args[0],
                )
            else:
                s.put("next", None)
            return self.finish_menu()
        if op == "close":
            return self.finish_menu()
        if op == "home":
            return self.home()
        if op == "section":
            self.browsing = True
            try:
                return self.command(args[0], "", None)
            finally:
                self.browsing = False
        return self.more(op, *args)

    def home(self):
        return self.say(
            "Диалоги\nВыбери помощника или ответь на его сообщение.\n"
            "Обычное сообщение без адресата сохранится в заметках.",
            [
                [
                    ("Codex", "choose", "codex", None),
                    ("OpenCode", "choose", "opencode", None),
                ],
                [("Доступ", "section", "/access"), ("Голос", "section", "/voice")],
                [("Статус", "section", "/status"), ("Очередь", "section", "/queue")],
                [("Заметки", "section", "/notes"), ("Статистика", "section", "/stats")],
                [
                    ("Приватность", "section", "/private"),
                    ("Очистка", "section", "/clear"),
                ],
                [
                    ("Восстановить", "section", "/recovery"),
                    ("Команды", "section", "/commands"),
                ],
                ("С компьютера", "section", "/pc"),
                ("Закрыть", "close"),
            ],
            menu=True,
        )

    def command(self, cmd, rest, mid):
        if cmd == "/cancel":
            return self.action("cancel", None)
        self.say("Неизвестная команда. /help", mid=mid)

    def busy(self, job, active):
        self.say("Занято", mid=job["mid"])

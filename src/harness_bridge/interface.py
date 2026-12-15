"""Owner-facing Telegram routes and menus."""

from harness_bridge.i18n import fragment

import json

from harness_bridge import actions
from harness_bridge import channels
from harness_bridge import cleanup
from harness_bridge import dialogs
from harness_bridge import properties as props
from harness_bridge.catalog import safe, visible
from harness_bridge.dialog_state import badge, label, recent
from harness_bridge.menu_spec import GUIDE, MAIN
from harness_bridge.properties import CLOSE
from harness_bridge.routing import ACTION_COMMANDS, attachments, forwarded
from harness_bridge.work_queue import WorkQueue


class Interface(WorkQueue):
    def home(self):
        items = [(title, "open_ui", key) for key, title in MAIN]
        return self.say(
            "Harness Bridge · главное меню",
            [items[:2], items[2:4], items[4:6], items[6], CLOSE],
            menu=True,
        )

    def message(self, m):
        s = self.s
        mid = m["message_id"]
        text = m.get("text", m.get("caption", "")).strip()
        body = {
            "text": text,
            "files": m.get("_files", attachments(m)),
            "date": m.get("date", s.now()),
        }
        if forwarded(m):
            return self.note(mid, body)
        chunks = text.split(maxsplit=1)
        cmd = (chunks[0] if chunks else "").lower()
        rest = chunks[1].strip() if len(chunks) > 1 else ""
        if (
            cmd.startswith("/")
            and "@" in cmd
            and not cmd.endswith(("@" + s.get("bot_username", "").lower()))
        ):
            return self.note(mid, body)
        cmd = cmd.split("@")[0]
        ref, r, inherited = self.reply_route(m)
        sid = r and r["sid"]
        ui = ref and s.get("ui_input:" + str(ref))
        if ui and ui.get("folder"):
            self.temporary = True
            if ui["expires"] <= s.now() or body["files"]:
                return self.say("Открой выбор папки заново и отправь путь текстом.")
            return props.enter_path(self, *ui["folder"], text)
        if sid and not self.allowed(sid):
            return self.say("Диалог недоступен.", mid=mid)
        if cmd.startswith("/"):
            self.temporary = True
            if cmd in ACTION_COMMANDS and cmd != "/settings":
                return actions.route(self, m, cmd, rest)
            if (
                ref
                and not sid
                and cmd in ("/new", "/access", "/voice", "/settings", "/stop", "/revoke", "/clear")
            ):
                return self.say("Не удалось определить диалог. Выбери его в /chats.", mid=mid)
            if cmd == "/chats" and r and r["note"]:
                return dialogs.listing(self, intent=["Заметка", r["note"], mid, rest])
            if (
                not ref
                and not rest
                and "text" in m
                and not body["files"]
                and cmd
                in {"/" + k for k, _ in MAIN} | {"/help", "/menu", "/start", "/stats", "/pc"}
            ):
                self.command_mid = mid
            return self.open_ui(cmd[1:], sid, rest)
        if ui:
            self.temporary = True
            if ui["expires"] <= s.now():
                return self.say("Карточка устарела. Открой её снова.")
            if ui["job"]:
                return self.edit_queued(ui["job"], m)
            if ui["model"]:
                return props.sheet(self, ui["model"], "model", 0, text)
            return dialogs.listing(self, "find", text, intent=ui["search"] or None)
        if r and r["question"]:
            return self.answer(r["question"], text, False)
        if not sid:
            if ref and not r and m["reply_to_message"].get("from", {}).get("is_bot"):
                return self.say("Не знаю исходную ветку. Выбери диалог в /chats.", mid=mid)
            return self.note(mid, body)
        if inherited:
            body["parent_mid"] = ref
        return self.enqueue_request(mid, sid, body, "self_reply" if inherited else "reply")

    def allowed(self, sid):
        row = self.session(sid)
        return bool(row and visible(self.s, sid, row["path"]))

    def open_ui(self, key, sid=None, rest=""):
        if key in ("menu", "start"):
            return self.home()
        if key == "new":
            if sid:
                row = self.session(sid)
                return props.create(self, props.defaults(self.s, row["h"], row))
            return props.proposals(self)
        if key == "chats":
            if sid:
                return props.sheet(self, sid)
            return dialogs.listing(self)
        if key == "pc":
            return dialogs.listing(self, "pc")
        if key == "find":
            return dialogs.listing(self, "find", rest) if rest else self.action("search", None)
        if key == "help":
            return self.guide()
        if key == "more":
            return self.say(
                "Ещё",
                [
                    ("📈 Статистика", "open_ui", "stats"),
                    ("📖 Справка", "guide"),
                    ("⚙ Общие настройки", "open_ui", "general"),
                    ("‹ Меню", "home"),
                    CLOSE,
                ],
                menu=True,
            )
        if key == "general":
            return self.say(
                "Общие настройки",
                [
                    ("🌐 Язык интерфейса", "language", "show"),
                    ("Голос и дикторы", "open_ui", "voice"),
                    ("Автоочистка", "global_clean"),
                    ("‹ Ещё", "open_ui", "more"),
                    CLOSE,
                ],
                menu=True,
            )
        if key == "stats":
            from harness_bridge.stats import summary

            return self.say(summary(self.s, rest), [("‹ Ещё", "open_ui", "more"), CLOSE], menu=True)
        if key == "voice" and not sid:
            return props.global_voice(self)
        if key in ("access", "voice", "settings"):
            if sid:
                return props.sheet(self, sid, key if key != "settings" else "")
            return dialogs.listing(self, intent=[key])
        if key == "clear":
            return self.clean_page(sid)
        if key == "revoke":
            return self.revoke_sessions(sid)
        if key == "stop":
            if sid:
                return self.queue_op(sid, "stop")
            keys = []
            for row in recent(self.s):
                ident = row["sid"]
                a = self.active(ident)
                if a or channels.get(self.s, ident).get("busy"):
                    state = channels.get(self.s, ident)
                    keys.append(
                        (
                            label(self.s, row),
                            "queue_op",
                            ident,
                            "stop",
                            a["id"] if a else None,
                            [state.get("version"), state.get("anchor")],
                        )
                    )
            return self.say(
                "Остановить ход" if keys else "Нет активных ходов.", keys + [CLOSE], menu=True
            )
        if key == "status":
            return self.diagnostics()
        return self.say(
            "Команда недоступна. /menu · /help", [("Открыть меню", "home"), CLOSE], menu=True
        )

    def guide(self, page=None):
        if page is None:
            return self.say(
                "📖 Как пользоваться Harness Bridge",
                [(name, "guide", i) for i, (name, _) in enumerate(GUIDE)]
                + [("‹ Меню", "home"), CLOSE],
                menu=True,
            )
        from harness_bridge.i18n import tr

        title = tr(self.s, f"guide.{page}.title")
        body = tr(self.s, f"guide.{page}.body")
        nav = [
            (txt, "guide", i)
            for txt, i in (("←", page - 1), ("→", page + 1))
            if 0 <= i < len(GUIDE)
        ]
        return self.say(
            "📖 " + title + "\n\n" + body, [nav, ("Содержание", "guide"), CLOSE], menu=True
        )

    def action(self, op, *a):
        s = self.s
        if op == "language":
            from harness_bridge.i18n import tr

            choices = {"auto": tr(s, "ui.automatic"), "ru": "Русский", "en": "English"}
            if a[0] in choices:
                s.put("language", a[0])
                return self.open_ui("general")
            return self.say(
                "Язык интерфейса",
                [
                    (("✓ " if s.get("language", "auto") == k else "") + label, "language", k)
                    for k, label in choices.items()
                ]
                + [("⚙ Общие настройки", "open_ui", "general"), CLOSE],
                menu=True,
            )
        if op == "install_release":
            from harness_bridge.updates import choose

            return choose(self, *a)
        if op == "parked":
            q = s.one("select * from questions where id=? and state='parked'", a[0])
            if (
                not q
                or not self.allowed(q["sid"])
                or q["job"] not in self.live
                or self.job(q["job"])["state"] != "running"
            ):
                return self.say("Запрос уже закрыт.", menu=True)
            s.sql("update questions set state='expired' where id=?", a[0])
            from harness_bridge.interactive import Interactive

            return Interactive.ask(self, q["job"], *json.loads(q["body"]))
        if op in (
            "queue_op",
            "ui_connect",
            "ui_end",
            "history_view",
            "dialog_view",
            "note_send",
            "clean_ui",
        ) and not self.allowed(a[0]):
            return self.say("Диалог недоступен.", menu=True)
        if op == "stop":
            original = self.job(a[0])
            if not original or not self.allowed(original["sid"]):
                return self.say("Ход завершён.", menu=True)
            return self.queue_op(original["sid"], "stop", original["id"])
        if op == "resume":
            job = self.job(a[0])
            if not job or not self.allowed(job["sid"]):
                return self.say("Диалог недоступен.", menu=True)
            if s.get("paused_queue:" + job["sid"]):
                return self.queue_op(job["sid"], "show")
        if op == "native" and a[1] and not self.allowed(a[1]):
            return self.say("Диалог недоступен.", menu=True)
        if op == "ui_end" and self.s.get("ended:" + a[0]):
            return self.finish_menu("Диалог уже завершён")
        if op == "open_ui":
            return self.open_ui(*a)
        if op == "guide":
            return self.guide(*a)
        if op == "draft_restore":
            return props.sheet(self, a[0], notice="Проверь сохранённые настройки.")
        if op == "sheet":
            return props.sheet(self, *a)
        if op == "property":
            return props.change(self, *a)
        if op == "new_menu":
            return props.proposals(self)
        if op == "global_voice":
            h, v = a
            if v is None:
                return props.global_voice(self, h)
            s.put("speaker:" + h if h else "voice", v)
            return self.finish_menu("Голос изменён")
        if op == "note_send":
            sid, n, mid, text = a
            note = s.one("select body from notes where id=?", n)
            if not note or s.one("select 1 from jobs where mid=?", mid):
                return self.say("Заметка уже отправлена или недоступна.", menu=True)
            self.finish_menu("Отправляю")
            return self.enqueue_request(
                mid, sid, {"note": n, "text": text or "Посмотри эту заметку.", "files": []}, "note"
            )
        if op == "search":
            return self.say(
                "Ответь на это сообщение названием, проектом или ID. Также можно написать /find слова.",
                [CLOSE],
                menu=True,
                route={"search_input": a[0] or []},
            )
        if op == "dialogs":
            return dialogs.listing(self, *a)
        if op == "dialog_view":
            return dialogs.preview(self, *a)
        if op == "ui_connect":
            return dialogs.connect(self, *a)
        if op == "history_view":
            return dialogs.history(self, *a)
        if op == "queue_op":
            return self.queue_op(*a)
        if op == "ui_end":
            # Old cards used the same callback for switching to PC and finishing.
            if len(a) == 1 or a[1] not in ("clear", "pc", "stop_clear"):
                return self.say("Выбери действие заново в /chats.", menu=True)
            if (
                self.edit is None
                and not self.active(a[0])
                and not channels.get(s, a[0]).get("busy")
            ):
                self.toast = "Диалог закрыт в Telegram"
            return self.end_chat(*a)
        if op == "clean_ui":
            return self.clean_page(*a)
        if op == "global_clean":
            return self.clean_global(*a)
        if op == "diagnose":
            return self.diagnostics()
        if op == "pc_refresh":
            return dialogs.refresh_pc(self, *a)
        if op == "recover_ui":
            return self.review(*a)
        if op in ("select", "grant", "extend", "voice", "speak", "create", "choose", "section"):
            return self.say("Меню обновилось. Открой /menu.", menu=True)
        return super().action(op, *a)

    def clean_page(self, sid=None, mode=None, snapshot=None):
        s = self.s
        if not sid:
            return self.say(
                "🧹 Очистка Telegram\nЗаметки и локальная история сохраняются.",
                [
                    ("Выбрать диалог", "dialogs", "main", "", 0, ["Очистка"]),
                    [
                        ("Прошлые · Codex", "past_list", "codex"),
                        ("Прошлые · OpenCode", "past_list", "opencode"),
                    ],
                    ("Общая автоочистка", "global_clean"),
                    CLOSE,
                ],
                menu=True,
            )
        if mode is not None:
            ids = cleanup.candidates(s, sid, self.owner, mode)
            if snapshot is None or ids != snapshot:
                return self.say(
                    f"{fragment(self.s, 'Удалить из Telegram ')}{len(ids)}{fragment(self.s, ' сообщений вместе с запросами? Архив на ПК и заметки сохранятся.')}",
                    ([("Удалить", "clean_ui", sid, mode, ids)] if ids else [])
                    + [("Назад", "clean_ui", sid), CLOSE],
                    menu=True,
                    ttl=180,
                )
            cleanup.enqueue(s, sid, self.owner, ids)
            return self.finish_menu(fragment(self.s, "В очереди на удаление · ") + str(len(ids)))
        count = len(cleanup.candidates(s, sid, self.owner, 0))
        batch = s.get("cleanup_batch:" + sid)
        info = ""
        if batch:
            result = s.one(
                "select count(*),sum(state='sent') from outbox where method='deleteMessage' and json_extract(route,'$.batch')=?",
                batch,
            )
            info = f"{fragment(self.s, '\nПодтверждено удалений · ')}{result[1] or 0}{fragment(self.s, ' из ')}{result[0]}"
        return self.say(
            label(s, self.session(sid))
            + f"{fragment(self.s, '\nЗавершённые обмены · ')}{count}{fragment(self.s, ' сообщений')}"
            + info,
            [
                ("Удалить завершённые", "clean_ui", sid, 0),
                ("Оставить два обмена", "clean_ui", sid, 2),
                ("Автоочистка", "sheet", sid, "clean"),
                CLOSE,
            ],
            menu=True,
        )

    def clean_global(self, mode=None):
        s = self.s
        if mode is None:
            enabled = bool(s.get("global_clean"))
            return self.say(
                fragment(self.s, "Автоочистка · ")
                + fragment(s, "включена" if enabled else "выключена")
                + fragment(
                    self.s,
                    "\nПосле следующего ответа в каждом диалоге останутся два обмена. Индивидуальные настройки сохраняются.",
                ),
                [
                    (
                        "Выключить" if enabled else "Подтвердить включение",
                        "global_clean",
                        not enabled,
                    ),
                    CLOSE,
                ],
                menu=True,
            )
        s.put("global_clean", self.owner if mode else None)
        if not mode:
            s.sql(
                """update outbox set state='cancelled' where state='ready' and method='deleteMessage'
                and json_extract(route,'$.automatic')=1 and not exists
                (select 1 from kv where k='auto_clean:'||json_extract(route,'$.sid') and json_extract(v,'$')=?)""",
                self.owner,
            )
        return self.finish_menu("Настройки сохранены")

    def diagnostics(self):
        s = self.s
        rt = s.get("runtime") or {}
        stream = s.get("stream_status", {})
        lines = [
            "📊 Диагностика",
            rt.get("state", "Мост запущен"),
            "OpenCode · "
            + (
                "события"
                if stream.get("connected") and s.now() - stream.get("at", 0) < 20
                else "резервный опрос"
            ),
        ]
        from harness_bridge.i18n import current
        from harness_bridge.senders import warnings

        lines.extend(warnings(rt.get("senders", {}), current(s) == "en"))
        keys = []
        from harness_bridge.system_paths import executable

        for r in s.sql("select substr(k,11),v from kv where k like 'pin_error:%' and v!='null'"):
            if self.allowed(r[0]):
                lines.append(
                    badge(s, r[0]) + fragment(self.s, " · не удалось обновить закрепление цели")
                )
        if s.get("menu") == "conflict":
            lines.append("У бота другое меню. Команды сохранены без изменений.")
        last = s.one(
            "select kind from events where kind in ('voice','voice_failed') order by at desc,rowid desc limit 1"
        )
        if last and last[0] == "voice_failed":
            lines.append(
                "Голос недоступен. Проверь модель Silero и Agent Voice 0.2 на ПК. Затем подключи Voice заново через harness-bridge voice auto."
            )

        lines.append(
            "Codex · " + ("клиент установлен" if executable("codex") else "клиент не найден")
        )
        pending = s.one(
            "select count(*) from outbox where method in ('sendMessage','sendVoice','sendDocument') and state in ('ready','sending','held')"
        )[0]
        if pending:
            lines.append(f"{fragment(self.s, 'В доставке · ')}{pending}")
        for row in s.sql(
            """select h,count(*) from jobs where state in ('running','stopping') group by h"""
        ):
            lines.append(row[0] + fragment(self.s, " · активных ходов ") + str(row[1]))
        for row in s.sql("select * from questions where state='parked'"):
            if self.allowed(row["sid"]) and row["job"] in self.live:
                keys.append(
                    (
                        fragment(self.s, "Открыть вопрос ") + badge(s, row["sid"]),
                        "parked",
                        row["id"],
                    )
                )
        for row in s.sql("select * from questions where state='waiting'"):
            if s.get("undelivered:" + row["id"]) and self.allowed(row["sid"]):
                keys.append(
                    (
                        fragment(self.s, "Повторить вопрос ") + badge(s, row["sid"]),
                        "retry_question",
                        row["id"],
                    )
                )
        for row in self.missed_results():
            route = json.loads(row["route"])
            if self.allowed(route["sid"]):
                lines.append(
                    badge(s, route["sid"])
                    + fragment(self.s, " · нет подтверждения доставки · ")
                    + safe(row["title"])[:44]
                )
                keys.append(
                    [
                        (
                            fragment(self.s, "Повторить №") + str(row["id"]),
                            "repeat_result",
                            row["id"],
                        ),
                        ("Уже получил", "received", row["id"]),
                    ]
                )
        for r in s.sql(
            "select id,sid from jobs where state='done' and exists(select 1 from kv where k='recovered:'||jobs.id and v!='null')"
        ):
            if self.allowed(r["sid"]):
                keys.append(
                    (fragment(self.s, "Результат ") + badge(s, r["sid"]), "oc_result", r["id"])
                )
        for h in props.H:
            sid = s.get("selected:" + h)
            if sid and self.allowed(sid) and not channels.get(s, sid):
                keys.append((fragment(self.s, "Проверить продолжение · ") + h, "legacy", h, sid))
        n = (
            sum(1 for _ in self.pending_decisions())
            + s.one("select count(*) from inbox where state='old'")[0]
        )
        if n:
            keys.append((fragment(self.s, "📨 Требуется решение · ") + str(n), "recover_ui"))
        return self.say("\n".join(lines), keys + [[("Обновить", "diagnose"), CLOSE]], menu=True)

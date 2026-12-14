"""Lists and read-only previews. Only connect, create and work register a session."""

from i18n import fragment

import queue
import re
import subprocess
from html import escape

import catalog
import channels
from catalog import display_title, safe
from clients import Offline
from dialog_state import activity, badge, label, recent, touch
from output import header, pages, time_msk
from properties import CLOSE, RIGHTS
from voice import MODES


def menu_rows(s, mode, query):
    all_rows = list(recent(s))
    if mode == "find":
        words = query.casefold().split()
        return [
            ("Результаты", r)
            for r in all_rows
            if all(w in " ".join((r["sid"], r["title"], r["path"])).casefold() for w in words)
        ]
    active = []
    history = []
    computer = []
    pending = []
    for r in all_rows:
        sid = r["sid"]
        if not r["touched"]:
            if not sid.startswith("new-"):
                computer.append(("С компьютера", r))
            continue
        if activity(s, sid):
            active.append(("В работе", r))
        else:
            history.append(("Недавние", r))
        if not channels.get(s, sid).get("on") and not sid.startswith("new-"):
            pending.append(("С компьютера", r))

    def limited(rows):
        counts = {}
        result = []
        for title, r in rows:
            h = r["h"]
            counts[h] = counts.get(h, 0) + 1
            if counts[h] <= 3:
                result.append((title, r))
        return result

    common = active + limited(history)
    if mode != "pc":
        return common
    from pickup import candidates

    stamps = {r["sid"]: r["at"] for h in ("codex", "opencode") for r in candidates(s, h)}
    shown = {r["sid"] for _, r in common}
    local = [
        pair
        for pair in computer + pending
        if pair[1]["sid"] not in shown and (pair[1]["sid"] in stamps or pair[1]["touched"] is None)
    ]
    return limited(sorted(local, key=lambda p: -stamps.get(p[1]["sid"], p[1]["last"])))


def refresh_pc(app, intent=None):
    errors = []
    from drivers import ADAPTERS

    for h in ADAPTERS:
        try:
            for info in catalog.discover(h):
                sid, _, path, model, _, stamp = info
                if not catalog.visible(app.s, sid, path):
                    continue
                sid = catalog.register(app.s, info)
                if not app.s.get("override:" + sid) and not app.active(sid):
                    app.s.sql(
                        "update sessions set last=?,model=? where sid=? and path=? and last<?",
                        stamp,
                        model,
                        sid,
                        path,
                        stamp,
                    )
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            Offline,
            subprocess.TimeoutExpired,
            queue.Empty,
        ):
            errors.append(h)
    return listing(app, "pc", intent=intent, errors=errors)


def listing(app, mode="main", query="", page=0, intent=None, focus=None, errors=()):
    s = app.s
    rows = menu_rows(s, mode, query)
    page = max(0, min(page, max(0, (len(rows) - 1) // 6)))
    names = {"access": "Доступ", "settings": "Настройки", "voice": "Голос"}
    lines = [
        "💬 Диалоги"
        if not intent
        else fragment(app.s, "Выбери диалог · ") + fragment(s, names.get(intent[0], intent[0]))
    ]
    if intent and intent[0] == "Заметка":
        lines.append(safe(intent[-1])[:260] or "Передача вложения или заметки")
    if errors:
        lines.append(
            fragment(app.s, "Недоступен клиент · ")
            + ", ".join(errors)
            + fragment(app.s, " · показаны сохранённые названия")
        )
    if mode == "find":
        lines.append("🔍 " + safe(query)[:110])
    keys = []
    title = None
    for i, (section, r) in enumerate(rows[page * 6 : page * 6 + 6], 1):
        sid = r["sid"]
        if section != title:
            lines.append("\n" + section)
            title = section
        lines.append(
            f"{'› ' if sid == focus else ''}{i}. {label(s, r)}\n{safe(display_title(r))[:78]} · {activity(s, sid) or time_msk(r['touched'] or r['last'])}"
        )
        keys.append((str(i), "dialog_view", sid, mode, query, intent, 0))
    buttons = [keys] if keys else []
    if not keys:
        lines.append("Здесь пока пусто.")
    nav = [
        (text, "dialogs", mode, query, p, intent)
        for text, p in [("←", page - 1), ("→", page + 1)]
        if 0 <= p * 6 < len(rows)
    ]
    if nav:
        buttons.append(nav)
    if mode == "pc":
        buttons.append(("Обновить с ПК", "pc_refresh", intent))
    if mode != "main":
        buttons.append(("‹ Диалоги", "dialogs", "main", "", 0, intent))
    buttons.append(
        [("🖥 С компьютера", "dialogs", "pc", "", 0, intent), ("🔍 Поиск", "search", intent)]
    )
    return app.say("\n".join(lines), buttons + [CLOSE], menu=True)


def last_answer(app, sid):
    if sid.startswith("new-"):
        return "Ответь на это сообщение, чтобы начать работу."
    try:
        pair = catalog.latest_message(app.s, sid)
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        Offline,
        subprocess.TimeoutExpired,
        queue.Empty,
    ):
        from i18n import ui_text

        return ui_text(app.s, "История недоступна. Проверь клиент и повтори.")
    text = pair[1] if pair else "Пока нет сообщений."
    return safe(re.sub(r"<voice>.*?</voice>", "", text, flags=re.DOTALL).strip())


def content(app, sid):
    from i18n import current, label as translated

    s = app.s
    row = app.session(sid)
    head = header(row, {"badge": badge(s, sid), "lang": current(s)})
    head += (
        (" 🎯" if s.get("active_goal:" + sid) else "")
        + "\n"
        + escape(safe(display_title(row))[:120])
    )
    head += (
        "\n"
        + translated(RIGHTS[row["mode"]], current(s))
        + " · "
        + translated(MODES[s.get("voice:" + sid) or s.get("voice", "both")], current(s))
    )
    body = last_answer(app, sid)
    if sid.startswith("new-"):
        body = translated(body, current(s))
    return pages(body, head)


def controls(app, sid):
    keys = [
        [("⚙ Настройки", "sheet", sid), ("⚡ Действия", "native", None, sid, "actions", "", None)]
    ]
    if sid.startswith("new-"):
        keys = [[("⚙ Настройки", "sheet", sid)]]
    if app.active(sid) or channels.get(app.s, sid).get("busy"):
        a = app.active(sid)
        state = channels.get(app.s, sid)
        keys.append(
            (
                "Остановить",
                "queue_op",
                sid,
                "stop",
                a["id"] if a else None,
                [state.get("version"), state.get("anchor")],
            )
        )
    if app.s.one("select 1 from jobs where sid=? and state='queued'", sid):
        keys.append(("Очередь", "queue_op", sid, "show"))
    keys.append(
        [
            ("История", "history_view", sid, 0),
            ("Завершить и очистить", "ui_end", sid, "clear"),
        ]
    )
    return keys


def cover(app, sid):
    app.temporary = False
    parts = content(app, sid)
    from store import uid

    batch = uid()
    for i, part in enumerate(parts):
        app.say(
            part,
            controls(app, sid) if i == len(parts) - 1 else [],
            html=True,
            route={
                "sid": sid,
                "owner": app.owner,
                "cover": batch,
                "series": batch,
                "result": True,
                "snapshot": True,
            },
            ttl=86400,
        )


def preview(app, sid, mode, query, intent, part):
    s = app.s
    rows = menu_rows(s, mode, query)
    i = next((i for i, (_, r) in enumerate(rows) if r["sid"] == sid), None)
    if i is None:
        return listing(app, mode, query, 0, intent)
    if intent and intent[0] != "Заметка":
        kind = intent[0]
        if kind == "Остановка":
            return app.queue_op(sid, "stop")
        if kind == "Очистка":
            return app.clean_page(sid)
        from properties import sheet

        return sheet(app, sid, kind)
    parts = content(app, sid)
    part = min(max(part, 0), len(parts) - 1)
    keys = []
    nav = [
        (title, "dialog_view", sid, mode, query, intent, n)
        for title, n in (("‹ Страница", part - 1), ("Страница ›", part + 1))
        if 0 <= n < len(parts)
    ]
    if nav:
        keys.append(nav)
    nav = [
        (title, "dialog_view", rows[n][1]["sid"], mode, query, intent, 0)
        for title, n in (("← Предыдущий", i - 1), ("Следующий →", i + 1))
        if 0 <= n < len(rows)
    ]
    if nav:
        keys.append(nav)
    if intent:
        keys.append(("Отправить заметку сюда", "note_send", sid, *intent[1:]))
    elif channels.get(s, sid).get("on") or sid.startswith("new-") or activity(s, sid):
        keys += controls(app, sid)
        if not sid.startswith("new-") and not channels.get(s, sid).get("on"):
            keys.append(("Подключить", "ui_connect", sid))
    else:
        keys.append([("Подключить", "ui_connect", sid), ("Настройки", "sheet", sid)])
        keys.append(
            [
                ("⚡ Действия", "native", None, sid, "actions", "", None),
                ("История", "history_view", sid, 0),
            ]
        )
    keys.append(("‹ К результатам", "dialogs", mode, query, i // 6, intent, sid))
    return app.say(
        parts[part],
        keys + [CLOSE],
        menu=True,
        html=True,
        route={"sid": sid, "preview": True, "initiative": True},
    )


def history(app, sid, index, part=0, expected=None):
    import drivers

    try:
        window = drivers.read(app.s, sid, max(0, index - 1), 3 if index else 2)
        page = window[1:] if index else window
        if expected and (not page or page[0]["id"] != expected):
            return app.say(
                "История изменилась или сообщение удалено.",
                [("К последним сообщениям", "history_view", sid, 0), CLOSE],
                menu=True,
            )
        rows = [(r["role"], r["body"], r["at"]) for r in page]
    except (
        Offline,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.TimeoutExpired,
        queue.Empty,
    ):
        return app.say(
            "История недоступна. Проверь клиент.",
            [("Повторить", "history_view", sid, index, part, expected), CLOSE],
            menu=True,
        )
    keys = []
    if index and window:
        keys.append(("Новее", "history_view", sid, index - 1, 0, window[0]["id"]))
    if len(rows) > 1:
        keys.append(("Старше", "history_view", sid, index + 1, 0, page[1]["id"]))
    text = "Здесь пока нет сообщений."
    if rows:
        role, body, at = rows[0]
        parts = pages(
            safe(re.sub(r"<voice>.*?</voice>", "", body, flags=re.DOTALL)),
            escape(role + " · " + time_msk(at)),
        )
        part = max(0, min(part, len(parts) - 1))
        text = parts[part]
        nav = [
            (title, "history_view", sid, index, n, page[0]["id"])
            for title, n in (("‹ Страница", part - 1), ("Страница ›", part + 1))
            if 0 <= n < len(parts)
        ]
    else:
        nav = []
    return app.say(
        text,
        ([nav] if nav else []) + ([keys] if keys else []) + [CLOSE],
        menu=True,
        html=True,
        route={"sid": sid, "preview": True, "initiative": True},
    )


def connect(app, sid):
    s = app.s
    row = app.session(sid)
    if not channels.get(s, sid).get("on") and not sid.startswith("new-"):
        import pickup

        if app.active(sid):
            return app.say("Сессия занята, проверь диалоги.", menu=True)
        try:
            from drivers import external

            remote = external(s, sid)
            info, anchor, _, requests, _status = pickup.snapshot(row["h"], remote)
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            Offline,
            subprocess.TimeoutExpired,
            queue.Empty,
        ):
            return app.say("Не удалось сверить сессию. Проверь клиент.", menu=True)
        if info[0] != remote or info[2] != row["path"]:
            return app.say("Сессия изменилась.", menu=True)
        state = channels.set_channel(s, sid, True, owner=app.owner, anchor=anchor, origin="pickup")
        if requests:
            app.sync_external(row, state, requests, False, [])
    touch(s, sid, False)
    app.finish_menu("Подключено")
    return cover(app, sid)

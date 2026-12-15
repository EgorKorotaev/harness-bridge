"""One property sheet for drafts and existing sessions."""

from harness_bridge.i18n import fragment

import queue
import subprocess
from pathlib import Path

from harness_bridge import catalog
from harness_bridge import channels
from harness_bridge.catalog import register, safe, visible
from harness_bridge.system_paths import documents, HOME, WINDOWS
from harness_bridge.clients import Offline
from harness_bridge.dialog_state import label, recent, touch
from harness_bridge.store import uid
from harness_bridge.voice import MODES, VOICES

RIGHTS = {"base": "Базовый", "auto": "В пределах проекта", "full": "Полный"}
from harness_bridge.drivers import ADAPTERS, is_draft
from harness_bridge.i18n import current, label as translated, tr

H = {k: v.title for k, v in ADAPTERS.items()}
WARN = "⚠️ Полный доступ\nАгент сможет выполнять команды и изменять файлы за пределами проекта без отдельных подтверждений. Ты принимаешь ответственность за последствия?"
CLOSE = ("Закрыть", "close")


def defaults(s, h, row=None):
    if not row:
        row = next(
            (x for x in recent(s) if x["h"] == h and (x["touched"] or not is_draft(s, x["sid"]))),
            None,
        )
    path = Path(row["path"]) if row else documents() / "HarnessBridge"
    return {
        "h": h,
        "path": str(path),
        "suggested": not row and not path.exists(),
        "model": row["model"] if row else s.get("default_model:" + h, ""),
        "mode": "base",
        "voice": s.get("voice:" + row["sid"]) if row else None,
        "clean": s.get("auto_clean:" + row["sid"]) if row else None,
        "rev": uid(),
    }


def proposals(app):
    lines = ["＋ Новый диалог"]
    keys = []
    for h, title in H.items():
        if app.s.get("bot_id") and not ADAPTERS[h].installed():
            continue
        d = app.s.get("draft:" + h)
        option = d or defaults(app.s, h)
        info = (
            f"{Path(option['path']).name} · {option['model'] or translated('Выбери модель', current(app.s))}"
            if visible(app.s, "", option["path"]) or option.get("suggested")
            else "Выбери проект"
        )
        lines.append(f"{title} · {info}")
        keys.append((("✏️ Продолжить · " if d else "") + title, "sheet", h))
    return app.say("\n\n".join(lines), keys + [CLOSE], menu=True)


def options(h):
    try:
        return dict(catalog.models(h))
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        Offline,
        subprocess.TimeoutExpired,
        queue.Empty,
    ):
        return {}


def split(d):
    model, _, variant = d["model"].partition(" · ")
    return model, variant


def check(s, d):
    p = Path(d["path"])
    if not visible(s, "", p) and not (
        d.get("suggested") and not p.exists() and visible(s, "", p.parent)
    ):
        return "Выбери доступный проект."
    model, variant = split(d)
    choices = options(d["h"])
    if model not in choices or (variant and variant not in choices[model]):
        return "Проверь доступность модели и варианта."
    return ""


def create(app, d, target=None):
    from harness_bridge.dialogs import cover

    s = app.s
    problem = check(s, d)
    if problem:
        if target:
            return sheet(app, target, notice=problem)
        return app.say(problem, [("Новый диалог", "new_menu"), CLOSE], menu=True)
    if d.get("suggested") and not Path(d["path"]).exists():
        try:
            p = Path(d["path"])
            create_folder(s, p)
        except (OSError, ValueError):
            return sheet(app, target, notice="Не удалось создать папку. Выбери другую.")
    if not visible(s, "", d["path"]):
        return app.say("Папка недоступна.", menu=True)
    sid = "new-" + uid()
    register(s, (sid, d["h"], d["path"], d["model"], "Новый диалог", s.now()), draft=True)
    for key in ("voice", "auto_clean"):
        s.put(key + ":" + sid, d["voice" if key == "voice" else "clean"])
    if d["mode"] != "base":
        app.setmode(sid, d["mode"], 0)
    if target:
        s.put("draft:" + target, None)
    touch(s, sid, False)
    if app.edit:
        app.finish_menu("Диалог создан")
    return cover(app, sid)


def config(app, target):
    s = app.s
    if target in H:
        d = s.get("draft:" + target)
        if not d:
            d = defaults(s, target)
            s.put("draft:" + target, d)
        return d
    r = app.session(target)
    if not r or not visible(s, target, r["path"]):
        return None
    return dict(
        r,
        voice=s.get("voice:" + target),
        clean=s.get("auto_clean:" + target),
        rev=s.get("prop_rev:" + target, 0),
    )


def enter_path(app, target, rev, parent, text):
    """Only a reply to the current folder prompt can request creation."""
    d = config(app, target)
    if not d or rev != d["rev"] or target not in H:
        return app.say("Проверь сохранённые настройки.", menu=True)
    value = text.strip().strip('"')
    try:
        p = Path(value).expanduser()
        if not p.is_absolute() and parent and p.name == value and value not in (".", ".."):
            p = Path(parent) / p
        if p.is_absolute() and visible(app.s, "", p):
            return sheet(app, target, "path", 0, str(p))
        if (
            p.is_absolute()
            and ".." not in p.parts
            and not p.exists()
            and visible(app.s, "", p.parent)
            and valid_folder(p)
        ):
            return app.say(
                fragment(app.s, "Создать папку?\n") + str(p),
                [
                    ("Создать папку", "property", target, rev, "mkdir", str(p)),
                    ("Отмена", "sheet", target),
                ],
                menu=True,
                ttl=180,
            )
    except (OSError, ValueError, RuntimeError):
        pass
    return sheet(app, target, notice="Путь недоступен. Проверь папку.")


def valid_folder(p):
    return catalog.valid_part(p.name) and not catalog.forbidden(p)


def create_folder(s, p):
    if not valid_folder(p) or not visible(s, "", p.parent):
        raise ValueError("directory")
    p.mkdir(mode=0o700)


def sheet(app, target, field="", page=0, query="", notice=""):
    d = config(app, target)
    if not d:
        return app.say("Диалог недоступен.", menu=True)
    s = app.s
    draft = target in H
    h = d["h"]
    head = "＋ " + H[h] if draft else "⚙ " + label(s, d) + "\n" + safe(d["title"])[:110]
    rev = d["rev"]

    def pick(title, k, v):
        return (title, "property", target, rev, k, v)

    def tab(title, f):
        return (title, "sheet", target, f)

    back = tab("‹ Настройки", "")
    model, variant = split(d)
    lines = [head]
    if notice:
        lines.append(translated(notice, current(s)))
    keys = []
    route = None
    if field == "path" and draft:
        selected = Path(query or d["path"])
        if not query and d.get("suggested") and not selected.exists():
            selected = selected.parent
        root = selected if visible(s, "", selected) else None
        dirs = []
        if root:
            try:
                dirs = [
                    (p.name, "sheet", target, "path", 0, str(p))
                    for p in sorted(root.iterdir())
                    if not p.name.startswith(".") and visible(s, "", p)
                ]
            except OSError:
                root = None
        lines.append("📂 " + (str(root) if root else "Папка недоступна"))
        lines.append(translated("Ответь полным путём или именем новой подпапки.", current(s)))
        if root:
            keys.append(pick("Выбрать эту папку", "path", str(root)))
            if root.parent != root:
                keys.append(("↑ На уровень выше", "sheet", target, "path", 0, str(root.parent)))
        if root != HOME:
            keys.append(("⌂ Домой", "sheet", target, "path", 0, str(HOME)))
        if WINDOWS:
            import os

            keys.append(
                [(drive[:2], "sheet", target, "path", 0, drive) for drive in os.listdrives()][:8]
            )
        route = {"folder": [target, rev, str(root) if root else None]}
        keys += dirs[page * 6 : page * 6 + 6]
        nav = [
            (t, "sheet", target, "path", n, str(root))
            for t, n in (("←", page - 1), ("→", page + 1))
            if 0 <= n * 6 < len(dirs)
        ]
        if nav:
            keys.append(nav)
    elif field in ("model", "variant"):
        choices = options(h)
        if field == "model":
            names = list(choices)
            if h == "opencode":
                names = catalog.ranked_models(s, names)
            names = [n for n in names if all(t in n.casefold() for t in query.casefold().split())]
            lines.append(tr(s, "ui.model_count_reply_to_this_card_to_search", count=len(names)))
            for n, name in enumerate(names[page * 6 : page * 6 + 6], 1):
                lines.append(f"{n}. {safe(name)[:160]}")
            nums = [
                pick(str(i + 1), "model", name)
                for i, name in enumerate(names[page * 6 : page * 6 + 6])
            ]
            keys = [nums] if nums else []
            nav = [
                (t, "sheet", target, "model", n, query)
                for t, n in (("←", page - 1), ("→", page + 1))
                if 0 <= n * 6 < len(names)
            ]
            if nav:
                keys.append(nav)
            keys.append(tab("Обновить список", "model"))
        else:
            lines.append(model)
            keys = [pick(v or "По умолчанию", "variant", v) for v in ["", *choices.get(model, [])]]
    elif field == "voice":
        keys = [pick("Как в общих настройках", "voice", None)] + [
            pick(v, "voice", k) for k, v in MODES.items()
        ]
    elif field == "clean":
        keys = [
            pick("Как в общих настройках", "clean", None),
            pick("Оставлять два обмена", "clean", app.owner),
            pick("Не очищать", "clean", False),
        ]
    elif field == "access":
        lines.append(
            tr(s, "ui.current_mode", mode=translated(RIGHTS[d["mode"]], current(s)))
            + "\n"
            + translated(
                "Повышение до завершения диалога или отзыва. Ограничения клиента сохраняются.",
                current(s),
            )
        )
        keys = [pick(v, "mode", k) for k, v in RIGHTS.items()]
    else:
        if draft and not notice:
            problem = check(s, d)
            if problem:
                lines.append(translated(problem, current(s)))
        if not draft:
            lines.append("📂 " + safe(d["path"]))
        if not draft and app.active(target):
            lines.append(
                translated(
                    "Ход выполняется. Новая модель и вариант — со следующего запроса.", current(s)
                )
            )
        if draft:
            if visible(s, "", d["path"]) or d.get("suggested"):
                lines.append(
                    tr(s, "ui.create_folder_path", path=d["path"])
                    if d.get("suggested")
                    else "📂 " + d["path"]
                )
            keys.append(
                tab(
                    "📂 " + (Path(d["path"]).name if visible(s, "", d["path"]) else "Выбери папку"),
                    "path",
                )
            )
        lines.append(safe(d["model"]) or translated("Модель не выбрана", current(s)))
        voice = d["voice"] or s.get("voice", "both")
        clean = d["clean"] if d["clean"] is not None else s.get("global_clean")
        keys += [
            tab("🧠 " + (model.split("/")[-1] or "Модель"), "model"),
            tab("⚙ " + (variant or "По умолчанию"), "variant"),
            tab("🔑 " + RIGHTS[d["mode"]], "access"),
            tab("🎙 " + MODES[voice], "voice"),
            tab("🧹 " + ("Два обмена" if clean else "Без автоочистки"), "clean"),
        ]
        if draft:
            keys.extend(
                [
                    pick("＋ Создать", "create", None),
                    [("← Назад", "new_menu"), pick("Отмена", "discard", None)],
                ]
            )
        else:
            if not is_draft(app.s, target):
                keys.append(("Настройки · Plan", "native", None, target, "plan", "", None))
                keys.append(
                    ("📡 Продолжить на ПК", "ui_end", target, "pc")
                    if channels.get(s, target).get("on")
                    else ("📡 Подключить", "ui_connect", target)
                )
            keys.append(CLOSE)
        return app.say("\n".join(lines), keys, menu=True, localize=False)
    return app.say(
        "\n".join(lines),
        keys + [back, CLOSE],
        menu=True,
        localize=False,
        route={"input_model": target} if field == "model" else route,
    )


def change(app, target, rev, k, v, confirmed=False):
    d = config(app, target)
    if not d or rev != d["rev"]:
        return sheet(app, target, notice="Данные изменились, проверь выбор.")
    s = app.s
    draft = target in H
    if k == "discard" and draft:
        s.put("draft:" + target, None)
        return app.finish_menu("Черновик удалён")
    if (
        k in ("create", "mode")
        and not confirmed
        and ((draft and k == "create" and d["mode"] == "full") or (not draft and v == "full"))
    ):
        return app.say(
            WARN + "\n" + safe(Path(d["path"]).name) + " · " + H[d["h"]],
            [
                ("Да, предоставить", "property", target, rev, k, v, True),
                ("К настройкам доступа", "sheet", target, "access"),
            ],
            menu=True,
            ttl=180,
        )
    if k == "create" and draft:
        return create(app, d, target)
    if (
        k == "clean"
        and (v or (v is None and s.get("global_clean")))
        and not confirmed
        and not draft
    ):
        return app.say(
            "Включить автоочистку и удалять всё старше двух завершённых обменов?",
            [
                ("Включить", "property", target, rev, k, v, True),
                ("Назад", "sheet", target, "clean"),
            ],
            menu=True,
        )
    if k in ("variant", "model"):
        choices = options(d["h"])
        name = split(d)[0] if k == "variant" else v
        variant = v if k == "variant" else ""
        if name not in choices or (variant and variant not in choices[name]):
            return sheet(app, target, notice="Модель или вариант недоступны.")
        v = name + (" · " + variant if variant else "")
        k = "model"
    if k == "mkdir" and draft:
        p = Path(v)
        try:
            create_folder(s, p)
        except (OSError, ValueError):
            return sheet(app, target, notice="Не удалось создать папку.")
        k = "path"
    if k == "path" and (not draft or not visible(s, "", v)):
        return sheet(app, target, notice="Папка недоступна.")
    if draft:
        if k == "path":
            d["suggested"] = False
        d[k] = v
        d["rev"] = uid()
        s.put("draft:" + target, d)
    else:
        if k == "mode":
            if v != "base" and app.active(target):
                return sheet(app, target, notice="Для повышения дождись завершения хода.")
            if v == "base" and d["mode"] != "base":
                return app.revoke_sessions(target)
            if v != "base":
                app.setmode(target, v, 0)
        elif k == "model":
            s.sql("update sessions set model=? where sid=?", v, target)
            s.put("override:" + target, True)
        elif k in ("clean", "voice"):
            s.put(("auto_clean:" if k == "clean" else "voice:") + target, v)
            if k == "clean":
                from harness_bridge.cleanup import apply_auto

                apply_auto(s, target)
        s.put("prop_rev:" + target, uid())
    return sheet(app, target)


def global_voice(app, h=None):
    s = app.s
    if h:
        keys = [(v, "global_voice", h, v) for v in VOICES]
        text = H[h] + " · " + s.get("speaker:" + h, "aidar" if h == "codex" else "baya")
    else:
        text = tr(
            s, "ui.global_mode_mode", mode=translated(MODES[s.get("voice", "both")], current(s))
        ) + fragment(
            app.s,
            "\nОтражение повторяет формат ввода. Для одного диалога отправь /voice через Reply.",
        )
        keys = [(v, "global_voice", None, k) for k, v in MODES.items()]
        keys.append(
            [
                (tr(s, "ui.name_speaker", name=title), "global_voice", k, None)
                for k, title in H.items()
            ]
        )
    return app.say(text, keys + [CLOSE], menu=True)

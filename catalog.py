from pathlib import Path
from datetime import datetime
import json
import re
import time
from clients import ROOT, Codex, oc, Offline
from routing import Router
from store import uid
from system_paths import path_key, unsafe_entry


def forbidden(value):
    import os
    pattern = os.environ.get("HARNESS_BRIDGE_EXCLUDE", "")
    return bool(re.search(r"(?:^|[^a-z])(?:[\w.-]*secret[\w.-]*|private)\b", str(value), re.I)
                or (pattern and re.search(pattern, str(value), re.I)))


def valid_part(part):
    return bool(part and not part.startswith(".") and not part.endswith((" ", "."))
                and not any(c in part for c in (":", "\x00", "\n", "\r"))
                and part.lower() not in ("private", "secrets"))


def project(path, root=None):
    """Resolve existing workspace paths. An explicit root scopes one file operation."""
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts or forbidden(p) or p.drive.startswith("\\\\"):
        raise ValueError("path")
    if root is not None and not p.is_relative_to(root):
        raise ValueError("outside project")
    current = Path(p.anchor)
    for part in p.parts[1:]:
        if not valid_part(part):
            raise ValueError("path")
        current /= part
        if unsafe_entry(current):
            raise ValueError("hidden or link")
    if not p.is_dir() or p.resolve(strict=True) != p:
        raise ValueError("directory")
    return p


def visible(s, sid, path):
    try:
        p = project(path)
        return (
            not s.get("archived:" + sid)
            and not s.get("private:" + sid)
            and not any(
                s.get("private:" + path_key(d))
                for d in [p, *p.parents]
            )
        )
    except (OSError, ValueError):
        return False


def safe(text):
    if forbidden(text):
        return "скрыто"
    return re.sub(
        r"(?i)(?:\b\d{6,}:[\w-]{25,}|\b(?:sk-|ghp_)[\w-]{12,}|(?:password|token|api[_-]?key|пароль)\s*[:=]\s*\S+)",
        "[…] ",
        text,
    )


def models(h):
    if h == "codex":
        c = Codex()
        try:
            return [
                (m["id"], [v["reasoningEffort"] for v in m["supportedReasoningEfforts"]])
                for m in c.call("model/list")["data"]
                if not m["hidden"]
            ]
        finally:
            c.close()
    for delay in (0, 0.5, 1):
        if delay:
            time.sleep(delay)
        choices = [
            (m["providerID"] + "/" + m["id"], [v["id"] for v in m["variants"]])
            for m in oc("model")["data"]
            if m["enabled"] and m.get("type", "chat") == "chat"
        ]
        if choices:
            return choices
    return []


def ranked_models(store, choices):
    """Prefer recently used profiles. Keep provider order for ties."""
    recent = {}
    try:
        sessions = oc("session", limit=100, archived="false")["data"]
    except Exception:
        sessions = []
    for row in sessions:
        model = row.get("model") or {}
        stamp = row.get("time", {}).get("busy")
        if (
            not isinstance(stamp, (float, int))
            or row.get("parentID")
            or not model.get("providerID")
            or not model.get("id")
            or not row.get("location", {}).get("directory")
        ):
            continue
        if not visible(store, row["id"], row["location"]["directory"]):
            continue
        name = model["providerID"] + "/" + model["id"]
        recent[name] = max(recent.get(name, 0), stamp / 1000)
    for row in store.sql("""select e.at,e.sid,s.path,json_extract(e.metrics,'$.model') model
                 from events e join sessions s using(sid) join jobs j on j.id=json_extract(e.metrics,'$.job')
                 where e.kind='start' and s.h='opencode' and j.turn like 'msg_%'
                 order by e.at desc limit 100"""):
        if row["model"] and visible(store, row["sid"], row["path"]):
            name = row["model"].partition(" · ")[0]
            recent[name] = max(recent.get(name, 0), row["at"])

    def rank(name):
        return -recent.get(name, 0)

    return sorted(choices, key=rank)


def model_ref(model):
    name, _, variant = model.partition(" · ")
    provider, mid = name.split("/", 1)
    return dict(providerID=provider, id=mid, **({"variant": variant} if variant else {}))


def short_title(text):
    text = re.sub(r"<voice>.*?</voice>", "", text, flags=re.S)
    text = re.sub(r"^\s*(?:/goal\s+|[#>*\s]+)", "", text)
    text = " ".join(safe(text).split())
    return text if len(text) <= 48 else text[:47].rstrip() + "…"


def describe(h, r):
    if h == "codex":
        path, model, effort, at = r["cwd"], r.get("model"), r.get("reasoningEffort"), r["updatedAt"]
    else:
        m = r.get("model") or {}
        path = r["location"]["directory"]
        model = m.get("providerID", "") + "/" + m.get("id", "")
        effort, at = m.get("variant"), r["time"]["updated"] / 1000
    raw = r.get("name") or r.get("title") or r.get("preview") or ""
    if raw.startswith(r["id"]):
        raw = raw[len(r["id"]) :].lstrip(" ·:-")
    title = short_title(raw)
    if not title or title == r["id"]:
        title = f"{Path(path).name} · {datetime.fromtimestamp(at):%d.%m %H:%M}"
    return (
        r["id"],
        h,
        str(project(path)),
        (model or "—") + (" · " + effort if effort else ""),
        title,
        at,
    )


def discover(h):
    c = Codex() if h == "codex" else None
    cursor = None
    try:
        while True:
            if c:
                page = c.call("thread/list", limit=100, cursor=cursor)
                cursor = page.get("nextCursor")
            else:
                page = oc(
                    "session", limit=100, archived="false", **({"cursor": cursor} if cursor else {})
                )
                cursor = (page.get("cursor") or {}).get("next")
            for r in page["data"]:
                try:
                    if (
                        not r.get("parentID")
                        and not r.get("parentThreadId")
                        and not forbidden(r.get("title") or r.get("name"))
                    ):
                        yield describe(h, r)
                except (ValueError, OSError, KeyError, TypeError):
                    continue
            if not cursor:
                return
    finally:
        if c:
            c.close()


def register(s, row):
    s.sql(
        """insert into sessions values(?,?,?,?,?,?,null,'base',0)
          on conflict(sid) do update set title=excluded.title""",
        *row,
    )


def latest_message(h, sid):
    """Read only the newest conversation page without resuming or marking it read."""
    if h == "codex":
        c = Codex()
        try:
            page = c.call(
                "thread/turns/list",
                threadId=sid,
                limit=3,
                sortDirection="desc",
                itemsView="summary",
            )
        finally:
            c.close()
        for turn in page["data"]:
            for item in reversed(turn["items"]):
                if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                    if item.get("text", "").strip():
                        return "assistant", item["text"]
                if item["type"] == "userMessage":
                    text = "\n".join(p["text"] for p in item["content"] if p["type"] == "text")
                    return "user", text or "Вложение"
    else:
        rows = oc("session/" + sid + "/message", limit=20, order="desc")["data"]
        for item in rows:
            if item["type"] == "assistant":
                text = "\n".join(p["text"] for p in item["content"] if p["type"] == "text")
                if text.strip():
                    return "assistant", text
            if item["type"] == "user":
                return "user", item.get("text") or "Вложение"


def display_title(row):
    title = row["title"].strip()
    sid = row["sid"]
    for prefix in (sid, sid[-9:], sid[-5:]):
        if len(prefix) >= 5 and title.startswith(prefix):
            title = title[len(prefix) :].lstrip(" ·:-")
            break
    title = re.sub(
        r"^(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|ses_[\w-]+)[ ·:-]*", "", title, flags=re.I
    )
    return title or Path(row["path"]).name


class Catalog(Router):
    def context(self, ses):
        sid = ses["sid"]
        if sid.startswith("new-"):
            return "\n\nНовая сессия"
        if not visible(self.s, sid, ses["path"]):
            return ""
        source = "Последнее сообщение"
        try:
            pair = latest_message(ses["h"], sid)
        except Exception:
            pair = None
        if not pair:
            source = "Из архива"
            pair = self.s.one(
                "select role,body from history where sid=? order by at desc, rowid desc limit 1",
                sid,
            )
        if not pair and ses["preview"]:
            pair = ("assistant", ses["preview"])
        if not pair:
            return "\n\nНет доступных сообщений"
        role, text = pair
        text = safe(re.sub(r"<voice>.*?</voice>", "", text, flags=re.S)).strip()
        if not text or forbidden(text):
            return ""
        speaker = "Ты" if role == "user" else ("Codex" if ses["h"] == "codex" else "OpenCode")
        fragment = text if len(text) <= 600 else text[:599].rstrip() + "…"
        return f"\n\n{source} · {speaker}\n{fragment}"

    def session(self, sid):
        row = super().session(sid)
        if (
            row
            and row["h"] == "codex"
            and row["title"] == sid[-9:]
            and visible(self.s, sid, row["path"])
        ):
            first = self.s.one(
                "select body from history where sid=? and role='user' order by at limit 1", sid
            )
            if first:
                self.s.sql("update sessions set title=? where sid=?", short_title(first[0]), sid)
                return super().session(sid)
        return row

    def choose(self, h, j=None, sid=None):
        s = self.s
        ses = self.session(sid or s.get("selected:" + h))
        name = "Codex" if h == "codex" else "OpenCode"
        title = name + ("  ·  Куда отправить запрос?" if j else "  ·  Диалоги")
        keys = []
        if ses:
            title += f"\n\n{display_title(ses)}\n{Path(ses['path']).name} · {ses['model']}"
            keys.append(("Отправить сюда" if j else "Продолжить", "select", ses["sid"], j))
        keys.append(
            [("Диалоги", "list", h, None, j, 0, ""), ("Проекты", "browse", h, str(ROOT), j, 0)]
        )
        if ses:
            keys.append(
                [
                    ("Новый диалог", "new", h, ses["path"], j),
                    ("Модель", "models", h, ses["path"], j, ses["sid"], 0),
                ]
            )
            if not j and not ses["sid"].startswith("new-"):
                state = s.get("channel:" + ses["sid"], {})
                if state.get("on"):
                    title += "\nКанал · Telegram"
                    keys.append(("Продолжить на ПК", "channel_off", ses["sid"], state["version"]))
                keys.append(("⚡ Действия", "native", None, ses["sid"], "actions", "", None))
                keys.append(("Очистить в Telegram", "cleanup", ses["sid"]))
        else:
            keys.append(("Новый диалог", "new", h, str(ROOT), j))
        keys.append(("Отменить запрос" if j else "Закрыть", "cancel", j))
        self.say(title, keys, menu=True)

    def more(self, op, *a):
        s = self.s
        if op == "legacy":
            from pickup import review_previous

            return review_previous(self, *a)
        if op == "attach":
            from pickup import attach

            return attach(self, *a)
        if op == "channel_off":
            import channels

            sid, version = a
            state = channels.get(s, sid)
            if state.get("version") != version:
                return self.say("Состояние изменилось.", menu=True)
            channels.set_channel(s, sid, False, owner=self.owner)
            return self.finish_menu("Работа на ПК")
        if op in ("past_list", "past_preview", "past_confirm"):
            from cleanup import past

            return past(self, op, *a)
        if op in ("cleanup", "clean_preview", "clean_confirm", "clean_off"):
            from cleanup import menu

            return menu(self, op, *a)
        if op == "choose":
            return self.choose(*a)
        if op == "selectModel":
            h, path, j, sid, name = a
            variants = dict(models(h)).get(name)
            if variants is None:
                return self.more("models", h, path, j, sid, 0)
            return self.say(
                name,
                [("По умолчанию", "create", h, path, j, sid, name)]
                + [(v, "create", h, path, j, sid, name + " · " + v) for v in variants]
                + [[("К моделям", "models", h, path, j, sid, 0), ("Закрыть", "cancel", j)]],
                menu=True,
            )
        if op == "create":
            h, path, j, sid, model = a
            project(path)
            if sid:
                if self.active(sid):
                    return self.say("Сначала дождись завершения хода.")
                s.sql("update sessions set model=? where sid=?", model, sid)
                s.put("override:" + sid, True)
            else:
                sid = "new-" + uid()
                register(s, (sid, h, path, model, Path(path).name + " " + sid[-5:], s.now()))
            return self.action("select", sid, j)
        if op == "list":
            h, path, j, page, query = a
            if not page:
                for row in discover(h):
                    register(s, row)
            rows = s.sql("select * from sessions where h=? order by last desc", h)
            matches = (
                r
                for r in rows
                if (not path or path == r["path"])
                and query.lower() in (r["title"] + r["sid"]).lower()
                and visible(s, r["sid"], r["path"])
            )
            from output import time_msk

            keys = []
            for r in matches:
                label = display_title(r)
                project_name = Path(r["path"]).name
                label += f"\n    {project_name} · {time_msk(r['last'])}"
                keys.append((label, "select", r["sid"], j))
            heading = ("Codex" if h == "codex" else "OpenCode") + " · Диалоги"
            if path:
                heading += " в " + Path(path).name
            return self.page(heading, keys, page, op, a, 3, j, hint=f"Поиск · /find {h} слова")
        if op in ("new", "models"):
            h, path, j, *opts = a
            sid, page, *filters = opts or [None, 0]
            query = filters[0] if filters else ""
            names = [name for name, _ in models(h)]
            hint = ""
            if h == "opencode" and names:
                names = ranked_models(s, names)
                s.put(
                    "model_picker",
                    dict(owner=self.owner, expires=s.now() + 900, args=[h, path, j, sid]),
                )
                hint = "Поиск · /models 512k" if not query else "Все модели · /models"
            if not names:
                return self.say(
                    "Клиент пока не вернул модели.",
                    [
                        ("Обновить", "models", h, path, j, sid, 0, query),
                        ("К выбору", "choose", h, j),
                        ("Закрыть", "cancel", j),
                    ],
                    menu=True,
                )
            keys = [
                (name, "selectModel", h, path, j, sid, name)
                for name in names
                if all(word in name.casefold() for word in query.casefold().split())
            ]
            title = "Модель · " + Path(path).name
            if query:
                title += " · " + query
            return self.page(
                title, keys, page, "models", [h, path, j, sid, page, query], 4, j, hint=hint
            )
        if op in ("browse", "pin"):
            h, path, j, page = a
            p = project(path)
            pins = s.get("pins", [])
            if op == "pin":
                pins.remove(path) if path in pins else pins.append(path)
                s.put("pins", pins)
            actions = [
                [("Новый здесь", "new", h, path, j), ("Диалоги здесь", "list", h, path, j, 0, "")]
            ]
            actions.append(("Снять закрепление" if path in pins else "Закрепить папку", "pin", *a))
            if p != ROOT:
                actions.append(("↑ На уровень выше", "browse", h, str(p.parent), j, 0))
            recent = [
                x[0]
                for x in s.sql(
                    "select path from sessions group by path order by max(last) desc limit 6"
                )
            ]
            items = {}
            if p == ROOT:
                for dest in dict.fromkeys(pins + recent):
                    if dest != path and visible(s, "", dest):
                        badge = "★ " if dest in pins else "◷ "
                        items[dest] = (
                            badge + str(Path(dest)),
                            "browse",
                            h,
                            dest,
                            j,
                            0,
                        )
            for d in sorted(p.iterdir()):
                if visible(s, "", str(d)):
                    items.setdefault(str(d), (d.name, "browse", h, str(d), j, 0))
            title = "Проекты · " + str(p)
            return self.page(title, list(items.values()), page, "browse", a, 3, j, actions)
        return super().more(op, *a)

    def page(self, title, keys, page, op, args, index, j, actions=(), hint=""):
        size = 5
        pages = max(1, (len(keys) + size - 1) // size)
        page = min(page, pages - 1)
        lines = [f"{title}  ·  {page + 1}/{pages}"]
        numbers = []
        for i, (label, *action) in enumerate(keys[page * size : (page + 1) * size], 1):
            lines.append(f"{i}.  {label[:230]}")
            numbers.append((str(i), *action))
        rows = [numbers] if numbers else []
        if not numbers:
            lines.append("Здесь пока пусто.")
        if hint:
            lines.append(hint)
        nav = []
        for label, n in [("← Назад", page - 1), ("Дальше →", page + 1)]:
            if 0 <= n < pages:
                nav.append((label, op, *args[:index], n, *args[index + 1 :]))
        if nav:
            rows.append(nav)
        rows.extend(actions)
        if op == "past_list":
            rows.append([("‹ Очистка", "open_ui", "clear"), ("Закрыть", "close")])
            return self.say("\n".join(lines), rows, menu=True)
        rows.append(
            [("К выбору", "choose", args[0], j), ("Отменить" if j else "Закрыть", "cancel", j)]
        )
        self.say("\n\n".join(lines), rows, menu=True)

    def command(self, cmd, rest, mid):
        if cmd == "/pc":
            from pickup import show_recent

            return show_recent(self, mid)
        if cmd == "/models":
            picker = getattr(self, "open_picker", None)
            if not picker or picker["owner"] != self.owner or picker["expires"] <= self.s.now():
                return self.say("Сначала открой список моделей через /opencode.")
            h, path, j, sid = picker["args"]
            if j and (not self.job(j) or self.job(j)["state"] != "held"):
                return self.say("Задание уже закрыто. Открой /opencode.")
            return self.more("models", h, path, j, sid, 0, " ".join(rest.split())[:100])
        if cmd == "/clear":
            keys = []
            for h in ("codex", "opencode"):
                ses = self.session(self.s.get("selected:" + h))
                if ses and not ses["sid"].startswith("new-") and (not rest or rest == h):
                    keys.append((("Codex" if h == "codex" else "OpenCode"), "cleanup", ses["sid"]))
                if (not rest or rest == h) and self.s.one(
                    "select 1 from jobs where h=? and sid!=? and mid is not null",
                    h,
                    self.s.get("selected:" + h, "") or "",
                ):
                    keys.append(
                        (
                            "Прошлые сессии · " + ("Codex" if h == "codex" else "OpenCode"),
                            "past_list",
                            h,
                            0,
                        )
                    )
            return self.say(
                "Очистка в Telegram · выбери сессию" if keys else "Сначала выбери сессию.", keys
            )
        if cmd == "/find":
            h, _, query = rest.partition(" ")
            if h in ("codex", "opencode"):
                return self.more("list", h, None, None, 0, query)
        return super().command(cmd, rest, mid)

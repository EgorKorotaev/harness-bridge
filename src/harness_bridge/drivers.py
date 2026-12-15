"""Explicitly registered adapters. Importing the bridge never scans a project for code."""

from contextlib import closing
from itertools import islice
from pathlib import Path
import re

from harness_bridge.clients import Offline
from harness_bridge.system_paths import executable


class Adapter:
    capabilities = frozenset({"text"})

    def installed(self):
        return executable(self.id)

    def discover(self):
        return ()

    def models(self):
        return ()

    def messages(self, sid, path):
        raise Offline("History unavailable")

    def run(self, turn, text, files):
        raise Offline("Client unavailable")


class Builtin(Adapter):
    def discover(self):
        from harness_bridge.catalog import client_sessions

        return client_sessions(self.id)

    def models(self):
        from harness_bridge.catalog import client_models

        return client_models(self.id)


def verify(info, sid, directory, path):
    from harness_bridge.catalog import project

    if (
        info["id"] != sid
        or info.get("parentThreadId")
        or info.get("parentID")
        or info.get("archived")
        or (info.get("time") or {}).get("archived")
        or project(directory) != Path(path)
    ):
        raise Offline("Session or project changed")


def pages(fetch):
    cursor = None
    seen = set()
    while True:
        rows, cursor = fetch(cursor)
        yield from rows
        if not cursor:
            return
        if cursor in seen:
            raise Offline("Repeated page cursor")
        seen.add(cursor)


class CodexAdapter(Builtin):
    id, title = "codex", "Codex"
    capabilities = frozenset(
        {"text", "history", "files", "goal", "plan", "compact", "fork", "review", "queue"}
    )

    def run(self, turn, text, files):
        from harness_bridge.adapters import Codex

        with closing(Codex()) as client:
            turn.client = client
            return turn.codex(client, text, files)

    def messages(self, sid, path):
        from harness_bridge.catalog import Codex

        with closing(Codex()) as c:
            info = c.call("thread/read", threadId=sid, includeTurns=False)["thread"]
            verify(info, sid, info["cwd"], path)

            def fetch(cursor):
                page = c.call(
                    "thread/turns/list",
                    threadId=sid,
                    limit=12,
                    cursor=cursor,
                    itemsView="summary",
                    sortDirection="desc",
                )
                return page["data"], page.get("nextCursor")

            for turn in pages(fetch):
                for item in reversed(turn["items"]):
                    if (
                        item["type"] == "agentMessage"
                        and item.get("phase") != "commentary"
                        and not item.get("questions")
                    ):
                        yield (
                            turn["id"] + ":" + item["id"],
                            turn.get("completedAt") or turn.get("startedAt", 0),
                            "assistant",
                            item.get("text", ""),
                        )
                    if item["type"] == "userMessage":
                        body = "\n".join(p["text"] for p in item["content"] if p["type"] == "text")
                        yield (item["id"], turn.get("startedAt") or 0, "user", body or "Вложение")


class OpenCodeAdapter(Builtin):
    id, title = "opencode", "OpenCode"
    capabilities = frozenset(
        {"text", "history", "files", "commands", "plan", "compact", "fork", "queue"}
    )

    def run(self, turn, text, files):
        from harness_bridge.handoff import advance

        if turn.session.get("reconnect"):
            turn.turn = turn.session["reconnect"]
            result = turn.observe()
        else:
            result = turn.opencode(text, files)
        while result and advance(turn, result):
            result = turn.observe()
        return result

    def messages(self, sid, path):
        from harness_bridge.catalog import oc

        root = "session/" + sid
        info = oc(root)["data"]
        verify(info, sid, info["location"]["directory"], path)

        def fetch(cursor):
            page = oc(
                root + "/message", limit=25, **({"cursor": cursor} if cursor else {"order": "desc"})
            )
            return page["data"], (page.get("cursor") or {}).get("next")

        for item in pages(fetch):
            role = item["type"]
            if role not in ("assistant", "user"):
                continue
            body = item.get("text") or "\n".join(
                p["text"] for p in item.get("content", []) if p["type"] == "text"
            )
            if role == "user" or body:
                yield (item["id"], item["time"]["created"] / 1000, role, body or "Вложение")


ADAPTERS = {item.id: item for item in (CodexAdapter(), OpenCodeAdapter())}


def get(h):
    if h not in ADAPTERS:
        raise Offline("Неизвестный клиент. Подключи адаптер.")
    return ADAPTERS[h]


def title(h):
    return ADAPTERS[h].title if h in ADAPTERS else h


def external(s, sid):
    return s.get("external_id:" + sid, sid)


def _legacy_draft_id(sid):
    # Original drafts used "new-" plus uid(), a 10-byte hex token.
    return re.fullmatch("new-[0-9a-f]{20}", sid) is not None


def is_draft(s, sid):
    if not sid.startswith("new-") or s.one("select 1 from bindings where sid=?", sid):
        return False
    return bool(s.get("draft_sid:" + sid) or _legacy_draft_id(sid))


def bind(s, h, remote):
    """Keep historical links for the first binding. Never reuse another adapter's ID."""
    from harness_bridge.store import uid

    if not isinstance(remote, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", remote):
        raise Offline("Invalid session ID")
    existing = s.one("select sid from bindings where h=? and remote=?", h, remote)
    if existing:
        return existing[0]
    # A filtered session can reserve an ID before it has a sessions row.
    taken = s.one("select 1 from bindings where sid=?", remote)
    prior = s.one("select h from sessions where sid=?", remote)
    # Preserve private flags, old Reply routes and grants on legacy imports.
    legacy = prior and prior["h"] == h and not taken and not s.get("draft_sid:" + remote)
    if legacy and _legacy_draft_id(remote):
        # Indistinguishable from an old local draft. Do not expose a second copy.
        raise Offline("Ambiguous legacy session ID")
    if not legacy and (prior or taken or remote.startswith(("new-", "ref-"))):
        local = "ref-" + uid()
        s.put("external_id:" + local, remote)
    else:
        local = remote
    s.sql("insert into bindings values(?,?,?)", h, remote, local)
    return local


def read(s, sid, offset=0, count=10):
    from harness_bridge.catalog import visible, safe, forbidden

    ses = s.one("select * from sessions where sid=?", sid)
    if not ses or not visible(s, sid, ses["path"]):
        raise PermissionError()
    if is_draft(s, sid):
        return []

    def visible_rows():
        seen = set()
        records = get(ses["h"]).messages(external(s, sid), ses["path"])
        try:
            for mid, at, role, text in records:
                if mid in seen or forbidden(text):
                    continue
                seen.add(mid)
                clean = safe(re.sub(r"<voice>.*?</voice>", "", text, flags=re.S)).strip()
                if clean:
                    yield dict(id=mid, at=at, role=role, body=clean)
        finally:
            if hasattr(records, "close"):
                records.close()

    with closing(visible_rows()) as rows:
        result = list(islice(rows, offset, offset + count))
    if not visible(s, sid, ses["path"]):
        raise PermissionError()
    return result

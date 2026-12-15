"""Follow one OpenCode turn, including across page boundaries."""

from collections import deque
import hashlib
import json
from harness_bridge.clients import Offline


class Repetition:
    """Bounded, in-memory digests. Never persist prompts, reasoning or tool output."""

    def __init__(self):
        self.actions = deque(maxlen=18)
        self.blocks = deque(maxlen=3)
        self.last = None
        self.reason = None

    def observe(self, row):
        if self.reason or row["id"] == self.last or not row["time"].get("completed"):
            return
        self.last = row["id"]
        parts = row["content"]
        blocks = [x["text"] for x in parts if x["type"] == "reasoning"]
        if sum(map(len, blocks)) >= 2048:
            self.blocks.append(hashlib.sha256("".join(blocks).encode()).digest())
            if len(self.blocks) == 3 and len(set(self.blocks)) == 1:
                self.reason = "Три одинаковых длинных рассуждения подряд."
        else:
            self.blocks.clear()
        tools = [x for x in parts if x["type"] == "tool"]
        if not tools:
            self.actions.clear()
        for part in tools:
            state = part["state"]
            if state["status"] not in ("completed", "error"):
                self.actions.clear()
                continue
            fields = [
                part["name"],
                state["status"],
                state.get("input"),
                state.get("content", state.get("output")),
                state.get("error"),
            ]
            self.actions.append(
                hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).digest()
            )
            seq = list(self.actions)
            for width in range(1, len(seq) // 3 + 1):
                if seq[-width:] == seq[-2 * width : -width] == seq[-3 * width : -2 * width]:
                    self.reason = "Три повтора действий с одинаковыми результатами."
                    return


class History:
    def __init__(self, turn, steers=()):
        self.anchor = turn
        self.steers = set(steers)
        self.messages = set()
        self.tools = set()
        self.repeat = Repetition()
        self.delivered = set()
        self.answer = ""
        self.outcome = None
        self.failure = ""

    def changes(self, api, path):
        cursor = None
        cursors = set()
        rows = {}
        while True:
            page = api(
                path + "message", limit=100, **({"cursor": cursor} if cursor else {"order": "desc"})
            )
            for row in page["data"]:
                key = row["id"]
                if key == self.anchor:
                    # The latest assistant message can still be streaming.
                    if row["type"] == "assistant":
                        rows.setdefault(key, row)
                    return reversed(rows.values())
                rows.setdefault(key, row)
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor or cursor in cursors:
                raise Offline("Не удалось сверить границу истории OpenCode")
            cursors.add(cursor)

    def poll(self, api, path, turn):
        for row in self.changes(api, path):
            kind = row["type"]
            if kind == "user" and row["id"] not in self.steers:
                # OpenCode emits idle at the end of the whole native queue.
                # Only a confirmed successor can delimit an earlier submission.
                if getattr(turn, "durable", False) is True and hasattr(turn, "transfer_lock"):
                    with turn.transfer_lock:
                        if turn.followups and turn.followups[0][1] == row["id"]:
                            self.outcome = (
                                "succeeded" if self.answer and not self.failure else "failed"
                            )
                            break
                raise Offline("В сессии другой запрос. Проверь выбранный ход.")
            self.anchor = row["id"]
            if kind == "idle":
                self.outcome = row["outcome"]
                break
            if kind != "assistant":
                continue
            self.messages.add(row["id"])
            self.repeat.observe(row)
            text = "\n".join(x["text"] for x in row["content"] if x["type"] == "text")
            if (
                row.get("finish") == "stop"
                and text.strip()
                and row["time"].get("completed")
                and row["id"] not in self.delivered
                and getattr(turn, "durable", False) is True
                and not turn.session.get("reconnect")
            ):
                turn.emit("session_reply", mid=row["id"], text=text, metrics=dict(turn.metrics))
                self.delivered.add(row["id"])
            if text.strip():
                self.answer = text
            t = row["time"]
            if t.get("firstToken"):
                turn.metrics.setdefault("ttft", (t["firstToken"] - t["created"]) / 1000)
            turn.metrics["tokens"] = row.get("tokens")
            if row.get("error"):
                self.failure = failure_reason(row["error"])
            for part in row["content"]:
                if part["type"] != "tool" or part["id"] in self.tools:
                    continue
                status = part["state"]["status"]
                if status in ("completed", "error"):
                    self.tools.add(part["id"])
                    turn.emit(
                        "tool", name=part["name"], failed=status == "error", tool_id=part["id"]
                    )

    def result(self):
        if self.outcome == "succeeded":
            return dict(status=self.outcome, text=self.answer)
        return dict(status=self.outcome, reason=self.failure or self.outcome)


def failure_reason(error):
    # Never relay raw provider data (headers, URLs, request bodies).
    data = error.get("data") or {}
    code = data.get("statusCode")
    return {
        404: "Модель или маршрут недоступны.",
        409: "Конфликт запуска. Проверь занятость и закрепление профиля.",
        422: "Профиль несовместим с параметрами запроса.",
        503: "Движок не готов или истекло время запуска.",
    }.get(code, "Ошибка генерации OpenCode.")


def pending(api, path, history):
    requests = {}
    for kind in ("permission", "form"):
        for req in api(path + kind)["data"]:
            if req.get("sessionID") and path != "session/" + req["sessionID"] + "/":
                continue
            source = (req.get("source") or {}).get("messageID")
            if source and source not in history.messages:
                continue
            requests[kind, req["id"]] = dict(id=req["id"], method=kind, params=req)
    return requests

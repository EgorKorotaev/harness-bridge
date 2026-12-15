"""Native session operations. Never replay a command after an uncertain submission."""

import re
import time
from pathlib import Path

from harness_bridge.catalog import describe, project
from harness_bridge.clients import Offline, oc

BUILTINS = ("goal", "review", "fork", "compact")
CONTROL = ("pause", "resume", "clear")


def commands(path):
    location = project(path)
    query = {"location[directory]": str(location)}
    result = oc("command", **query)
    if not any(item["name"] not in BUILTINS + ("init", "automation") for item in result["data"]):
        # A cold project can expose only built-ins while the extensions load.
        time.sleep(0.35)
        result = oc("command", **query)
    if Path(result["location"]["directory"]) != location:
        raise Offline("Изменился каталог команд.")
    return {
        item["name"]: item.get("description") or ""
        for item in result["data"]
        if re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,62}", item["name"])
    }


def branch(turn, info):
    row = describe(turn.session["h"], info)
    if row[0] == turn.sid or Path(row[2]) != Path(turn.session["path"]):
        raise Offline("Не удалось проверить созданную ветку.")
    turn.emit("forked", row=row)


def boundary(api, path, ident):
    # OpenCode excludes 'before'. Select the first message after this answer.
    cursor = None
    newer = None
    seen = set()
    while True:
        page = api(
            path + "message",
            limit=100,
            order="desc",
            **({"cursor": cursor} if cursor else {}),
        )
        for row in page["data"]:
            if row["id"] == ident:
                if row["type"] != "assistant" or not row["time"].get("completed"):
                    raise Offline("Ответ ещё не завершён.")
                if not newer:
                    raise Offline(
                        "Ответ завершает историю. Для ветки с конца выбери /fork без Reply."
                    )
                return {"before": newer}
            newer = row["id"]
        cursor = (page.get("cursor") or {}).get("next")
        if not cursor or cursor in seen:
            raise Offline("Точка ветвления недоступна.")
        seen.add(cursor)


def opencode_action(turn, action):
    sid, ses = turn.sid, turn.session
    path = "session/" + sid + "/"
    name, arg = action["name"], action["arg"]
    info = oc(path[:-1])["data"]
    if (
        info["id"] != sid
        or info.get("parentID")
        or info["time"].get("archived")
        or project(info["location"]["directory"]) != Path(ses["path"])
    ):
        raise Offline("Сессия или проект изменились.")
    if name not in ("fork", "compact", "plan"):
        catalog = commands(ses["path"])
        if name not in catalog or action.get("description", catalog[name]) != catalog[name]:
            raise Offline("Команда изменилась. Открой /actions заново.")
    control = name == "goal" and arg in ("pause", "clear")
    payload = boundary(oc, path, action["point"]) if name == "fork" and action.get("point") else {}
    if not control and sid in oc("session/active")["data"]:
        raise Offline("OpenCode занят. Дождись завершения хода.")
    turn.guard()
    if name == "fork":
        branch(turn, oc(path + "fork", payload)["data"])
        return
    if name == "plan":
        if arg not in ("build", "plan"):
            raise Offline("Неизвестный агент.")
        oc(path + "agent", {"agent": arg})
        if oc(path[:-1])["data"]["agent"] != arg:
            raise Offline("Не удалось подтвердить переключение агента.")
        return {"status": "completed", "text": "OpenCode · " + arg.title()}
    last = oc(path + "message", limit=1, order="desc")["data"]
    anchor = last[0]["id"] if last else "empty"
    turn.guard()
    try:
        if name == "compact":
            oc(path + "compact", {})
        else:
            oc(path + "command", {"name": name, "text": arg})
    except Exception as exc:
        raise Offline(
            "Отправка /" + name + " не подтверждена. Проверь OpenCode перед повтором."
        ) from exc
    # Commands return 204 without a prompt ID. Follow the normal session feed.
    turn.emit(
        "native_sent",
        anchor=anchor,
        watch=not control and name != "compact",
        name=name,
        arg=arg if arg in CONTROL else "",
    )


def goal_change(client, sid, op):
    if op == "clear":
        client.call("thread/goal/clear", threadId=sid)
    elif op in ("pause", "resume"):
        client.call(
            "thread/goal/set",
            threadId=sid,
            status="paused" if op == "pause" else "active",
            origin="user",
        )
    else:
        raise Offline("Неизвестная операция с целью.")


def codex_fork(turn, client, action, options):
    args = dict(options, threadId=turn.sid)
    if action.get("point"):
        args["lastTurnId"] = action["point"]
    result = client.call("thread/fork", **args)
    branch(turn, result["thread"])

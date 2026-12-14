from clients import HOME
from pathlib import Path
import sys, json, tomllib, os, re

name = "harness-bridge"
here = Path(__file__).resolve().parent


def change(path, install):
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    codex = path.suffix == ".toml"
    command = [
        str(here / ".venv/Scripts/python.exe"),
        str(here / "mcp.py"),
        "codex" if codex else "opencode",
    ]
    if codex:
        servers = tomllib.loads(text)["mcp_servers"]
        expected = dict(command=command[0], args=command[1:])
        block = f"\n[mcp_servers.{name}]\ncommand = {json.dumps(command[0])}\nargs = {json.dumps(command[1:])}\n"
    else:
        servers = json.loads(text)["mcp"]["servers"]
        expected = dict(type="local", command=command)
        block = (
            json.dumps(name)
            + ": "
            + json.dumps(expected)
            + (",\n" if set(servers) - {name} else "\n")
        )
    if name in servers and servers[name] != expected:
        raise RuntimeError("Registration conflict")
    if install == (name in servers):
        return
    if install:
        if codex:
            text += block
        else:
            match = re.search(r'"mcp"\s*:\s*{[^{}]*?"servers"\s*:\s*{', text)
            if not match:
                raise RuntimeError("mcp.servers")
            text = text[: match.end()] + block + text[match.end() :]
        servers[name] = expected
    else:
        if block in text:
            text = text.replace(block, "", 1)
        elif not codex:
            obj = json.loads(text)
            del obj["mcp"]["servers"][name]
            text = json.dumps(obj, ensure_ascii=False, indent=2)
        else:
            raise RuntimeError("Edited MCP block")
        del servers[name]
    parsed = tomllib.loads(text)["mcp_servers"] if codex else json.loads(text)["mcp"]["servers"]
    assert parsed == servers
    temp = path.with_suffix(path.suffix + ".bridge.tmp")
    with temp.open("xb") as f:
        f.write(text.encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf8"))
    if path.read_bytes() != raw:
        temp.unlink()
        raise RuntimeError("Concurrent edit")
    os.replace(temp, path)


def shortcuts():
    from menu_spec import SHORTCUTS
    return [dict(command=k, description=title) for k, title in SHORTCUTS]


def check_menu(bot):
    bot.verify()
    scope = dict(type="chat", chat_id=bot.owner)
    if bot.call("getChatMenuButton", chat_id=bot.owner)["type"] not in ("commands", "default"):
        return False
    expected = shortcuts()
    for lang in ("", "ru", "en"):
        args = dict(scope=scope)
        if lang:
            args["language_code"] = lang
        items = bot.call("getMyCommands", **args)
        if items and items != expected:
            return False
    return True


def extend_menu(bot):
    if not check_menu(bot):
        raise RuntimeError("Unexpected menu, kept unchanged")
    scope = dict(type="chat", chat_id=bot.owner)
    commands = shortcuts()
    current = bot.call("getMyCommands", scope=scope)
    if not current:
        bot.call("setMyCommands", scope=scope, commands=commands)
    elif current != commands:
        raise RuntimeError("Menu changed")
    if bot.call("getMyCommands", scope=scope) != commands:
        raise RuntimeError("Menu not confirmed")
    return [x["command"] for x in commands]

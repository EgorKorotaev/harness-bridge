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


def check_menu(bot):
    from routing import MENU_COMMANDS

    bot.verify()
    scope = dict(type="chat", chat_id=bot.owner)
    menu = bot.call("getChatMenuButton", chat_id=bot.owner)["type"]
    base = bot.call("getMyCommands", scope=scope)
    if menu != "commands" or not base:
        return False
    for language in ("", "ru", "en"):
        commands = (
            bot.call("getMyCommands", scope=scope, language_code=language) if language else base
        )
        if commands and (
            commands[0]["command"] not in ("help", "new")
            or any("/" + x["command"] not in MENU_COMMANDS for x in commands)
        ):
            return False
    return True


def extend_menu(bot):
    if not check_menu(bot):
        raise RuntimeError("Unexpected menu, kept unchanged")
    scope = dict(type="chat", chat_id=bot.owner)
    before = bot.call("getMyCommands", scope=scope)
    from menu_spec import SHORTCUTS

    commands = [dict(command=k, description=title) for k, title in SHORTCUTS]
    if commands != before:
        if bot.call("getMyCommands", scope=scope) != before:
            raise RuntimeError("Menu changed")
        bot.call("setMyCommands", scope=scope, commands=commands)
    if bot.call("getMyCommands", scope=scope) != commands:
        raise RuntimeError("Menu not confirmed")
    return [x["command"] for x in commands]


if __name__ == "__main__":
    if "--extend-menu" in sys.argv:
        from clients import Bot

        print(extend_menu(Bot()))
        raise SystemExit(0)
    if "--check-menu" in sys.argv:
        from clients import Bot

        ok = check_menu(Bot())
        print("Telegram menu OK" if ok else "Telegram menu needs review")
        raise SystemExit(0 if ok else 1)

    for p in (HOME / ".config/opencode/opencode.json", HOME / ".codex/config.toml"):
        change(p, "--remove" not in sys.argv)
        print(p.name, "OK")

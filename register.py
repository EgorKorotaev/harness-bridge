from clients import HOME
from pathlib import Path
import sys, json, tomllib, os

name = "harness-bridge"
here = Path(__file__).resolve().parent


def settings(h):
    if h == "codex":
        return Path(os.getenv("CODEX_HOME") or HOME / ".codex") / "config.toml"
    if h == "opencode":
        return Path(os.getenv("XDG_CONFIG_HOME") or HOME / ".config") / "opencode/opencode.json"
    raise ValueError("Unsupported MCP client")


def change(path, install):
    """Only alter the chosen account's config, retaining exact originals for rollback."""
    import tempfile
    import hashlib
    from system_paths import unsafe_entry

    if path.is_symlink() or (path.exists() and (unsafe_entry(path) or not path.is_file())):
        raise ValueError("Unsafe configuration path")
    exists = path.exists()
    raw = path.read_bytes() if exists else b""
    text = raw.decode("utf-8-sig")
    codex = path.suffix == ".toml"
    label = "codex" if codex else "opencode"
    from updates import installation, version, PYTHON

    root = installation()
    python, entry = sys.executable, here / "mcp.py"
    if root:
        original = (root / "bootstrap").read_text("ascii").strip()
        version(original)
        python = str(root / "versions" / original / PYTHON)
        entry = root / "mcp_entry.py"
    command = [python, "-E", "-s", "-B", "-X", "utf8", str(entry), label]
    expected = (
        dict(command=command[0], args=command[1:]) if codex else dict(type="local", command=command)
    )

    def parse(data):
        if codex:
            return tomllib.loads(data).get("mcp_servers", {})
        return json.loads(data or "{}").get("mcp", {}).get("servers", {})

    servers = parse(text)
    if name in servers and servers[name] != expected:
        raise RuntimeError("Registration conflict")
    if install == (name in servers):
        return
    block = f"\n[mcp_servers.{name}]\ncommand = {json.dumps(command[0])}\nargs = {json.dumps(command[1:])}\n"
    if codex:
        if not install and block not in text:
            raise RuntimeError("Edited MCP block")
        updated = text + block if install else text.replace(block, "", 1)
    else:
        obj = json.loads(text or "{}")
        target = obj.setdefault("mcp", {}).setdefault("servers", {})
        if install:
            target[name] = expected
        else:
            del target[name]
        updated = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    data = updated.encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf8")
    if install:
        servers[name] = expected
    else:
        del servers[name]
    if parse(updated) != servers:
        raise RuntimeError("Unexpected settings change")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    suffix = ".hb-" + hashlib.sha256(data if install else raw).hexdigest()[:20]
    backup = path.with_name(path.name + suffix + ".bak")
    absent = path.with_name(path.name + suffix + ".new")
    if install:
        marker = backup if exists else absent
        if not marker.exists():
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
        elif marker.is_symlink() or marker.read_bytes() != raw:
            raise RuntimeError("Existing backup conflict")
    elif backup.is_file() and not backup.is_symlink():
        original = backup.read_bytes()
        if parse(original.decode("utf-8-sig")) != servers:
            raise RuntimeError("Backup mismatch")
        if not codex:
            before = json.loads(original.decode("utf-8-sig") or "{}")
            before.setdefault("mcp", {}).setdefault("servers", {})
            if before != obj:
                raise RuntimeError("Backup has unexpected settings")
        elif original != data:
            raise RuntimeError("Backup mismatch")
        data = original
    elif absent.is_file() and not absent.is_symlink() and not servers:
        if (
            codex and not updated.strip() or not codex and obj == {"mcp": {"servers": {}}}
        ) and path.read_bytes() == raw:
            path.unlink()
            return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
        tmp = Path(temp.name)
    try:
        if exists != path.exists() or path.is_symlink() or exists and path.read_bytes() != raw:
            raise RuntimeError("Concurrent edit")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return backup if backup.exists() else None


def shortcuts(lang="ru"):
    from menu_spec import SHORTCUTS
    from i18n import catalog

    return [dict(command=k, description=catalog(lang)["shortcut." + k]) for k, _ in SHORTCUTS]


def check_menu(bot):
    bot.verify()
    scope = dict(type="chat", chat_id=bot.owner)
    if bot.call("getChatMenuButton", chat_id=bot.owner)["type"] not in ("commands", "default"):
        return False
    expected = [shortcuts("ru"), shortcuts("en")]
    for lang in ("", "ru", "en"):
        args = dict(scope=scope)
        if lang:
            args["language_code"] = lang
        items = bot.call("getMyCommands", **args)
        if items and items not in expected:
            return False
    return True


def extend_menu(bot, lang="ru"):
    if not check_menu(bot):
        raise RuntimeError("Unexpected menu, kept unchanged")
    scope = dict(type="chat", chat_id=bot.owner)
    commands = shortcuts(lang)
    current = bot.call("getMyCommands", scope=scope)
    if not current or current != commands and current in [shortcuts("en"), shortcuts("ru")]:
        bot.call("setMyCommands", scope=scope, commands=commands)
    elif current != commands:
        raise RuntimeError("Menu changed")
    if bot.call("getMyCommands", scope=scope) != commands:
        raise RuntimeError("Menu not confirmed")
    return [x["command"] for x in commands]

"""Version-bound updates. The previous version stays usable until a new receiver starts."""

from pathlib import Path, PurePosixPath
import ntpath
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
from urllib.request import Request, urlopen
import zipfile

from harness_bridge.background import HERE, alive, spawn, wait_for
from harness_bridge.cli import VERSION
from harness_bridge.i18n import ui_text
from harness_bridge.store import Store, uid
from harness_bridge.system_paths import HIDDEN, WINDOWS

REPO = "EgorKorotaev/harness-bridge"
BASE = "https://github.com/" + REPO + "/releases"
PLATFORM = "windows-x64.zip" if WINDOWS else "linux-x86_64.tar.gz"
PYTHON = "runtime/python.exe" if WINDOWS else "runtime/bin/python3.13"
DAY = 86400
MAX_ARCHIVE = 256 * 1024 * 1024


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", value):
        raise ValueError("version")
    return tuple(map(int, value.split(".")))


def installation(here=HERE):
    if any((p / ".git").exists() for p in (here, *here.parents)):
        return None
    root = here.parent.parent.parent
    if here != root / "versions" / VERSION / "app" or not (here.parent / "release.json").is_file():
        return None
    try:
        if (root / "current").read_text("ascii").strip() == VERSION:
            return root
    except OSError:
        pass
    return None


def latest():
    query = Request(
        "https://api.github.com/repos/" + REPO + "/releases/latest",
        headers={"User-Agent": "Harness-Bridge/" + VERSION},
    )
    with urlopen(query, timeout=12) as res:
        data = json.loads(res.read(1048576))
    if data.get("draft") or data.get("prerelease"):
        return
    tag = data["tag_name"]
    number = tag.removeprefix("v")
    if version(number) <= version(VERSION) or tag != "v" + number:
        return
    name = "Harness-Bridge-" + number + "-" + PLATFORM
    asset = next((x for x in data.get("assets", []) if x["name"] == name), {})
    digest = asset.get("digest") or ""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        digest = ""
    return dict(number=number, notes=(data.get("body") or "")[:1200], digest=digest)


def offer(s, item):
    from harness_bridge.stats import App

    if not item or not s.get("owner"):
        return
    new = item["number"]
    old = s.get("release_offer") or {}
    if (
        version(new) <= version(s.get("skip_release", "0.0.0"))
        or version(new) <= version(VERSION)
        or old.get("number") == new
        and old.get("state") in ("offered", "installing", "download", "staged")
    ):
        return
    app = App(s, s.get("owner"))
    token = uid()
    buttons = []
    if item["digest"] and installation():
        buttons = [
            ("Обновить", "install_release", new, token, "install"),
            ("Напомнить позже", "install_release", new, token, "later"),
            ("Пропустить версию", "install_release", new, token, "skip"),
        ]
    text = f"Harness Bridge {VERSION} → {new}\n\n" + item["notes"] + "\n\n" + BASE + "/tag/v" + new
    app.edit = old.get("mid")
    s.put("release_offer", dict(item, state="offered", owner=app.owner, token=token, mid=app.edit))
    app.say(text, buttons, menu=True, ttl=30 * DAY, route=dict(owner=app.owner, release=token))


def choose(app, number, token, action):
    s = app.s
    item = s.get("release_offer") or {}
    if (
        app.owner != item.get("owner")
        or app.owner != s.get("owner")
        or item.get("token") != token
        or item["state"] != "offered"
        or item["number"] != number
        or version(number) <= version(VERSION)
        or action not in ("later", "skip", "install")
    ):
        app.toast = "Карточка устарела."
        return
    if action == "install" and (not installation() or not item["digest"]):
        app.toast = "Обновление доступно по ссылке."
        return
    if action == "skip":
        s.put("skip_release", number)
    if action == "later":
        s.put("check_release", s.now() + DAY)
    state = {"skip": "skipped", "later": "later", "install": "download"}[action]
    s.put("release_offer", dict(item, state=state, mid=app.edit if action == "install" else None))
    text = {
        "later": "Напомню через сутки.",
        "skip": "Версия пропущена.",
        "install": "Проверяю архив.",
    }[action]
    app.say(
        f"Harness Bridge {number}\n" + ui_text(s, text),
        [("Закрыть", "close")] if action != "install" else (),
        route=dict(owner=app.owner, release=token if action == "install" else None),
        menu=True,
    )


def download(item, path):
    number = item["number"]
    version(number)
    url = f"{BASE}/download/v{number}/Harness-Bridge-{number}-{PLATFORM}"
    digest = hashlib.sha256()
    with (
        urlopen(Request(url, headers={"User-Agent": "Harness-Bridge"}), timeout=45) as src,
        path.open("xb") as out,
    ):
        while part := src.read(1024 * 1024):
            if out.tell() + len(part) > MAX_ARCHIVE:
                raise ValueError("size")
            digest.update(part)
            out.write(part)
    if "sha256:" + digest.hexdigest() != item["digest"]:
        raise ValueError("digest")


def unpack(path, dest, number):
    version(number)
    size = 0
    count = 0

    def write(name, n, source):
        nonlocal size, count
        size += n
        count += 1
        parts = PurePosixPath(name).parts
        if (
            size > MAX_ARCHIVE * 5
            or count > 30000
            or "\\" in name
            or not parts
            or any(
                p in (".", "..") or ":" in p or p.endswith((" ", ".")) or ntpath.isreserved(p)
                for p in parts
            )
            or PurePosixPath(name).is_absolute()
        ):
            raise ValueError("archive path")
        if parts[:2] != ("versions", number):
            return
        target = dest.joinpath(*parts[2:])
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            shutil.copyfileobj(source, out)
        if target == dest / PYTHON:
            target.chmod(0o755)

    if WINDOWS:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError("link")
                if not info.is_dir():
                    with archive.open(info) as f:
                        write(info.filename, info.file_size, f)
    else:
        with tarfile.open(path, "r:gz") as archive:
            for info in archive:
                if not info.isfile():
                    raise ValueError("file type")
                with archive.extractfile(info) as f:
                    write(info.name, info.size, f)
    manifest = json.loads((dest / "release.json").read_text("utf-8"))
    if (
        manifest["version"] != number
        or manifest["platform"] != PLATFORM
        or manifest.get("schema") != 1
    ):
        raise ValueError("manifest")


def stage(item, root):
    number = item["number"]
    version(number)
    with tempfile.TemporaryDirectory(dir=root / "versions", prefix="candidate-") as tmp:
        folder = Path(tmp)
        path = folder / "archive"
        download(item, path)
        dest = folder / "build"
        unpack(path, dest, number)
        env = dict(os.environ, HARNESS_BRIDGE_HOME=str(folder / "profile"))
        p = subprocess.run(
            [dest / PYTHON, "-E", "-s", "-B", "-c", "import receiver, cli;print(cli.VERSION)"],
            cwd=dest / "app",
            env=env,
            capture_output=True,
            timeout=18,
            creationflags=HIDDEN,
        )
        if p.returncode or p.stdout.strip() != number.encode():
            raise ValueError("startup check")
        final = root / "versions" / number
        if final.exists():
            raise ValueError("version directory exists")
        dest.rename(final)


def report(s, state, detail):
    detail = ui_text(s, detail)
    item = s.get("release_offer")
    s.put("release_offer", dict(item, state=state))
    s.put("update_status", detail)
    if item["owner"] == s.get("owner") and item.get("mid"):
        s.send("editMessageText", dict(owner=item["owner"]), message_id=item["mid"], text=detail)


def busy(s):
    return s.one("""select 1 from jobs where state in
         ('ready','preparing','transferring','running','stopping','steering','queued','accepted','replacement')""")


def step(s):
    item = s.get("release_offer") or {}
    root = installation()
    if item.get("state") == "installing":
        if s.now() - item.get("attempt", 0) > 80:
            s.atomic(
                report,
                s,
                "failed",
                ui_text(s, "Проверка обновления прервана.") + f" Harness Bridge {VERSION}.",
            )
        return
    if root and item.get("state") == "download" and item["owner"] == s.get("owner"):
        if item.get("attempt") and s.now() - item["attempt"] < 60:
            return
        s.put("release_offer", dict(item, attempt=s.now()))
        try:
            stage(item, root)
        except Exception as exc:
            s.event("update_failed", source="bridge", error=type(exc).__name__)
            s.atomic(
                report,
                s,
                "failed",
                ui_text(s, "Архив не установлен.")
                + " "
                + ui_text(s, "Работает Harness Bridge")
                + f" {VERSION}.",
            )
            return
        s.atomic(report, s, "staged", "Архив проверен. Жду завершения активных задач.")
    elif root and item.get("state") == "staged" and item["owner"] == s.get("owner") and not busy(s):
        if s.one("pragma user_version")[0] != 1:
            return s.atomic(report, s, "failed", "Несовместимая версия данных.")
        s.put("release_offer", dict(item, state="installing", attempt=s.now()))
        try:
            proc = spawn("harness_bridge.updates", "apply", item["token"])
        except OSError:
            return s.atomic(report, s, "failed", "Не удалось запустить обновление.")
        threading.Thread(target=proc.wait, daemon=True).start()
    elif s.now() >= s.get("check_release", 0) and item.get("state") not in (
        "installing",
        "download",
        "staged",
    ):
        s.put("check_release", s.now() + DAY)
        s.atomic(offer, s, latest())


def monitor(stop):
    s = Store()
    try:
        while not stop.wait(4):
            try:
                step(s)
            except Exception as exc:
                s.event("update_check_failed", source="bridge", error=type(exc).__name__)
    finally:
        s.db.close()


def switch(root, number, start):
    """Write only the version pointer. The previous code and data remain in place."""
    old = (root / "current").read_text("ascii").strip()
    version(old)
    version(number)

    def select(v):
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as tmp:
            tmp.write((v + "\n").encode())
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, root / "current")

    select(number)
    try:
        if start(number):
            return number
    except Exception:
        pass
    select(old)
    if not start(old):
        raise RuntimeError("Rollback start failed")
    return old


def apply(token):
    root = installation()
    s = Store()
    try:
        item = s.get("release_offer") or {}
        if (
            not root
            or item.get("token") != token
            or item["state"] != "installing"
            or item["owner"] != s.get("owner")
            or not alive(s.get("runtime"))
        ):
            return
        old = s.get("runtime")
        s.put("control", "upgrade")
        if not wait_for(
            lambda: (
                not alive(old)
                or s.get("control") is None
                and (s.get("release_offer") or {}).get("state") != "installing"
            ),
            25,
        ):
            return
        if alive(old) or s.get("release_offer")["state"] != "installing":
            return

        def start(v):
            rel = root / "versions" / v
            proc = subprocess.Popen(
                [rel / PYTHON, "-E", "-s", "-B", rel / "app/receiver.py"],
                cwd=rel / "app",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=HIDDEN,
                start_new_session=not WINDOWS,
            )
            wait_for(lambda: proc.poll() is not None or alive(s.get("runtime")), 18)
            state = s.get("runtime") or {}
            if (
                alive(state)
                and state.get("version") == v
                and wait_for(
                    lambda: (
                        proc.poll() is not None
                        or (s.get("runtime") or {}).get("at", 0) > state["at"]
                    ),
                    6,
                )
                and proc.poll() is None
                and alive(s.get("runtime"))
            ):
                return True
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            return False

        actual = switch(root, item["number"], start)
        state = "updated" if actual == item["number"] else "rolled_back"
        detail = (
            "Обновление установлено." if state == "updated" else "Предыдущая версия восстановлена."
        )
        s.atomic(report, s, state, "Harness Bridge · " + actual + " · " + ui_text(s, detail))
    finally:
        s.db.close()


if __name__ == "__main__" and sys.argv[1:2] == ["apply"]:
    apply(sys.argv[2])

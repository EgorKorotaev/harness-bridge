"""Build single-platform archives with a relocatable CPython from uv."""

import hashlib
from importlib.metadata import distribution
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

from cli import VERSION
from system_paths import WINDOWS

ROOT = Path(__file__).absolute().parent
BASE = Path(sys.base_prefix)
SUFFIX = "windows-x64.zip" if WINDOWS else "linux-x86_64.tar.gz"
LAUNCHER = "harness-bridge.cmd" if WINDOWS else "harness-bridge"
PYTHON = "python.exe" if WINDOWS else "bin/python3.13"
LIB = "Lib" if WINDOWS else "lib/python3.13"


def copy(path, dest, mode=0o644):
    if not path.is_file() or path.suffix == ".pyc":
        raise RuntimeError(f"Unknown distribution file {path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, dest)
    dest.chmod(mode)


def runtime(dest):
    if sys.version_info[:2] != (3, 13) or platform.machine().lower() not in ("amd64", "x86_64"):
        raise RuntimeError("Run with a standalone CPython 3.13 on x64")
    copy(BASE / PYTHON, dest / PYTHON, 0o755)
    if WINDOWS:
        for lib in (
            "python313.dll",
            "python3.dll",
            "vcruntime140.dll",
            "vcruntime140_1.dll",
            "LICENSE.txt",
        ):
            copy(BASE / lib, dest / lib)
        for lib in (BASE / "DLLs").iterdir():
            if (
                lib.is_file()
                and lib.suffix.lower() in (".dll", ".pyd")
                and not lib.name.startswith(("_test", "_tkinter", "tcl", "tk8"))
            ):
                copy(lib, dest / "DLLs" / lib.name)
    else:
        copy(BASE / "lib/libpython3.13.so.1.0", dest / "lib/libpython3.13.so.1.0", 0o755)
    excluded = {
        "__pycache__",
        "site-packages",
        "idlelib",
        "tkinter",
        "ensurepip",
        "turtledemo",
        "test",
        "tests",
        "venv",
    }
    for path in (BASE / LIB).rglob("*"):
        rel = path.relative_to(BASE / LIB)
        if (
            not path.is_file()
            or excluded.intersection(rel.parts)
            or path.suffix in (".pyc", ".pyo")
        ):
            continue
        if path.name.startswith(("_test", "_tkinter")):
            continue
        copy(path, dest / LIB / rel)
        if not WINDOWS and path.name.startswith("_sysconfigdata") and path.suffix == ".py":
            # uv expands the installation path at setup. Resolve it at launch instead.
            body = path.read_text("utf-8").replace(str(BASE), "$HB_PREFIX")
            body += '\nimport sys\nbuild_time_vars = {k: v.replace("$HB_PREFIX", sys.base_prefix) if isinstance(v,str) else v for k,v in build_time_vars.items()}\n'
            (dest / LIB / rel).write_text(body, encoding="utf-8")
    packages = ["mistune", "psutil"] + (["pywin32"] if WINDOWS else [])
    installed = {}
    for name in packages:
        pkg = distribution(name)
        installed[name] = pkg.version
        for rel in pkg.files:
            if (
                ".." in rel.parts
                or rel.is_absolute()
                or "__pycache__" in rel.parts
                or rel.name
                in ("direct_url.json", "RECORD", "INSTALLER", "REQUESTED", "uv_cache.json")
                or rel.suffix in (".pyc", ".pyo")
            ):
                continue
            if name == "pywin32" and rel.parts[0] in (
                "pythonwin",
                "isapi",
                "adodbapi",
                "win32comext",
            ):
                if not str(rel).replace("\\", "/").startswith("win32comext/shell/"):
                    continue
            if (pkg.locate_file(rel)).is_file():
                copy(pkg.locate_file(rel), dest / LIB / "site-packages" / rel)
    return installed


def normalized(path, base):
    rel = path.relative_to(base).as_posix()
    if any(part in (".git", ".scratch", ".venv", "__pycache__") for part in Path(rel).parts):
        raise ValueError(rel)
    return rel


def pack(root, out):
    profile = str(Path.home()).lower().encode()
    for path in root.rglob("*"):
        if path.is_file() and (
            profile in path.read_bytes().lower()
            or path.suffix in (".sqlite", ".pt", ".ogg", ".pyc")
        ):
            raise RuntimeError(
                "Private content or nonportable file: " + str(path.relative_to(root))
            )
    if WINDOWS:
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    z.write(path, normalized(path, root))
    else:
        with tarfile.open(out, "w:gz", compresslevel=5) as z:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    info = z.gettarinfo(str(path), normalized(path, root))
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    with path.open("rb") as f:
                        z.addfile(info, f)


def build(stage, version=VERSION):
    release = stage / "versions" / version
    app = release / "app"
    package = runtime(release / "runtime")
    for path in ROOT.glob("*.py"):
        if not path.name.startswith(("test_", "build_", ".")):
            copy(path, app / path.name)
    for path in (ROOT / "locales").glob("*.json"):
        copy(path, app / "locales" / path.name)
    for file in ("LICENSE", "README.md", "README.ru.md", "HARNESS-GUIDE.md", "NOTICES.md"):
        if (ROOT / file).is_file():
            copy(ROOT / file, stage / file)
            copy(ROOT / file, release / file)
    for doc in (ROOT / "licenses").iterdir():
        copy(doc, release / "licenses" / doc.name)
    for name in (
        "*.py",
        "requirements.txt",
        "Cargo.toml",
        "Cargo.lock",
        "tray.rs",
        "examples/*.py",
        "qa/qa.txt",
        "locales/*.json",
        "licenses/*",
        "*.md",
        "LICENSE",
        "harness-bridge",
        "harness-bridge.cmd",
    ):
        for path in ROOT.glob(name):
            if path.name.startswith("."):
                continue
            copy(
                path,
                release / "source" / path.relative_to(ROOT),
                0o755 if path.name == "harness-bridge" else 0o644,
            )
    for sub in ("examples/echo.py", "drivers.py", "locales/ru.json", "locales/en.json"):
        guide = stage / "HARNESS-GUIDE.md"
        if guide.exists():
            guide.write_text(
                guide.read_text("utf-8").replace(
                    "](" + sub + ")", "](versions/" + version + "/source/" + sub + ")"
                ),
                encoding="utf-8",
            )
            inside = release / "HARNESS-GUIDE.md"
            inside.write_text(
                inside.read_text("utf-8").replace("](" + sub + ")", "](source/" + sub + ")"),
                encoding="utf-8",
            )
    if WINDOWS:
        cargo = shutil.which("cargo") or Path.home() / ".cargo/bin/cargo.exe"
        subprocess.run([cargo, "build", "--locked", "--release"], cwd=ROOT, check=True)
        copy(ROOT / "target/release/bridge-tray.exe", app / "bridge-tray.exe", 0o755)
    copy(ROOT / LAUNCHER, stage / LAUNCHER, 0o755)
    copy(ROOT / "mcp_entry.py", stage / "mcp_entry.py")
    (stage / "bootstrap").write_text(version + "\n", encoding="ascii")
    (stage / "current").write_text(version + "\n", encoding="ascii")
    manifest = dict(
        version=version,
        platform=SUFFIX,
        python=platform.python_version(),
        packages=package,
        schema=1,
    )
    (release / "release.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return release


def check(release, home):
    py = release / "runtime" / PYTHON
    app = release / "app"
    env = dict(
        os.environ, HARNESS_BRIDGE_HOME=str(home), PATH=str(home), HARNESS_BRIDGE_VOICE="off"
    )
    script = (
        "import psutil,mistune,sqlite3,ssl,receiver,worker;"
        "from system_paths import documents;from drivers import ADAPTERS;"
        "assert set(ADAPTERS)=={'codex','opencode'};assert documents().is_absolute()"
    )
    subprocess.run([py, "-E", "-s", "-B", "-X", "utf8", "-c", script], env=env, cwd=app, check=True)
    subprocess.run(
        [py, "-E", "-s", "-B", "-X", "utf8", app / "cli.py", "status"],
        env=env,
        cwd=home.parent,
        check=True,
    )


def main():
    out = ROOT / "dist" / f"Harness-Bridge-{VERSION}-{SUFFIX}"
    out.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="Релиз QA ") as tmp:
        stage = Path(tmp) / "Harness Bridge"
        release = build(stage)
        check(release, Path(tmp) / "profile")
        pack(stage, out)
    with out.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    out.with_name(out.name + ".sha256").write_text(
        digest + "  " + out.name + "\n", encoding="ascii"
    )
    print(out.name, out.stat().st_size, digest)


if __name__ == "__main__":
    main()

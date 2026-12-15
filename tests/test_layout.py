"""Compatibility with the 0.1.0 updater and source MCP registration."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
import venv

from harness_bridge import register
from harness_bridge.cli import VERSION
from tests.test_store import Case

ROOT = Path(__file__).resolve().parents[1]


class Layout(Case):
    def test_archive_mcp_path_with_spaces(self):
        root = self.folder / "Папка с пробелами"
        release = root / "versions" / VERSION
        runtime = release / "runtime"
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(runtime)
        if os.name == "nt":
            shutil.copyfile(runtime / "Scripts/python.exe", runtime / "python.exe")
        (root / "current").write_text(VERSION, "ascii")
        launcher = root / "mcp_entry.py"
        shutil.copyfile(ROOT / "scripts/mcp_entry.py", launcher)
        (release / "app").mkdir()
        (release / "app/mcp.py").write_text(
            "import sys; print(sys.argv[1], sys.stdin.readline().strip()); sys.exit(7)", "ascii"
        )
        for client in ("codex", "opencode"):
            result = subprocess.run(
                [sys.executable, "-B", launcher, client], cwd=self.folder, text=True,
                input="ping\n", capture_output=True, timeout=15,
            )
            self.assertEqual(result.stdout.strip(), client + " ping", result.stderr)
            self.assertEqual(result.returncode, 7)

    def test_updater_probe(self):
        run = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "-c", "import receiver, cli;print(cli.VERSION)"],
            cwd=ROOT / "src", check=True, capture_output=True, timeout=15,
        )
        self.assertEqual(run.stdout.strip().decode(), VERSION)
        for manifest in ("pyproject.toml", "src/tray/Cargo.toml"):
            metadata = tomllib.loads((ROOT / manifest).read_text("utf-8"))
            self.assertEqual((metadata.get("project") or metadata["package"])["version"], VERSION)

    def test_source_registration_starts_outside_checkout(self):
        path = self.folder / "config.toml"
        (self.folder / "harness_bridge.py").write_text("raise RuntimeError('wrong package')")
        register.change(path, True)
        server = tomllib.loads(path.read_text("utf8"))["mcp_servers"]["harness-bridge"]
        request = dict(id=1, method="initialize", params={"protocolVersion": "2025-03-26"})
        run = subprocess.run(
            [server["command"], *server["args"]], cwd=self.folder, text=True,
            input=json.dumps(request) + "\n", check=True, capture_output=True, timeout=15,
        )
        self.assertEqual(json.loads(run.stdout)["result"]["serverInfo"]["version"], VERSION)

    def test_old_source_registration_can_be_removed(self):
        for client, filename in (("codex", "config.toml"), ("opencode", "opencode.json")):
            path = self.folder / filename
            args = ["-E", "-s", "-B", "-X", "utf8", str(ROOT / "mcp.py"), client]
            if client == "codex":
                content = (f'\n[mcp_servers.harness-bridge]\ncommand = {json.dumps(sys.executable)}'
                           f'\nargs = {json.dumps(args)}\n')
            else:
                server = dict(type="local", command=[sys.executable, *args])
                content = json.dumps({"mcp": {"servers": {"harness-bridge": server}}})
            path.write_bytes(content.encode())
            with self.assertRaises(RuntimeError):
                register.change(path, True)
            self.assertEqual(path.read_bytes(), content.encode())
            register.change(path, False)
            self.assertNotIn("harness-bridge", path.read_text("utf8"))

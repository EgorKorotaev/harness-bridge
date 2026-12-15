"""Stable MCP entry in an archive. Follow the same version pointer as the launcher."""

import os
from pathlib import Path
import re
import subprocess
import sys


def main():
    root = Path(__file__).absolute().parent
    version = (root / "current").read_text("ascii").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or sys.argv[1:] not in (["codex"], ["opencode"]):
        raise SystemExit(2)
    release = root / "versions" / version
    python = release / ("runtime/python.exe" if os.name == "nt" else "runtime/bin/python3.13")
    args = [str(python), "-E", "-s", "-B", "-X", "utf8", str(release / "app/mcp.py"), sys.argv[1]]
    if os.name == "nt":
        # Windows execv joins arguments without quoting paths containing spaces.
        # Inherit MCP stdio and keep the launcher alive for the lifetime of the server.
        raise SystemExit(subprocess.call(args))
    os.execv(python, args)


if __name__ == "__main__":
    main()

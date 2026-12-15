"""CLI path retained for installed launchers and the updater probe."""

from harness_bridge.cli import VERSION, main

__all__ = ["VERSION", "main"]

if __name__ == "__main__":
    raise SystemExit(main())

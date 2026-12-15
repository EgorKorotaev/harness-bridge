"""Stable target of the MCP launcher installed with earlier versions."""

if __name__ == "__main__":
    from runpy import run_module

    run_module("harness_bridge.mcp", run_name="__main__")

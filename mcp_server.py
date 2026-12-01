"""Stable stdio MCP entry point for installed Bluebell configurations."""

import sys

from adapters.cli import main


if __name__ == "__main__":
    raise SystemExit(main(["mcp", *sys.argv[1:]]))

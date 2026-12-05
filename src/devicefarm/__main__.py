"""Command line entry: `python -m devicefarm mcp --config farm.toml`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

import structlog

from devicefarm.contracts.errors import ConfigInvalid, DeviceFarmError
from devicefarm.farm import load_farm_settings, run_mcp

if TYPE_CHECKING:
    from collections.abc import Sequence


def configure_logging(stream: TextIO) -> None:
    """Send every log line to `stream`.

    The MCP stdio transport owns stdout, so one stray log line there corrupts the protocol.
    `structlog` writes to stdout unless told otherwise.
    """
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=stream))
    logging.basicConfig(stream=stream, level=logging.INFO, force=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="devicefarm")
    commands = parser.add_subparsers(dest="command", required=True)
    mcp = commands.add_parser("mcp", help="serve the MCP tools over stdio")
    mcp.add_argument("--config", type=Path, required=True, help="operator file (TOML)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command; return the process exit status."""
    arguments = _parser().parse_args(argv)
    configure_logging(sys.stderr)
    try:
        settings = load_farm_settings(arguments.config)
        adb = shutil.which("adb")
        if adb is None:
            raise ConfigInvalid("adb is not on PATH; install platform-tools", {"tool": "adb"})
        asyncio.run(run_mcp(settings, os.environ, Path(adb)))
    except DeviceFarmError as err:
        sys.stderr.write(f"devicefarm: {err}\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

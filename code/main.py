"""IQ Portal Excel Batch Loss-Run Download Automation — Entry Point.

Running `python code/main.py` with no arguments executes the `iq_acord` Excel
batch loss-run download flow (reading prospect names from the workbook in
BATCH_INPUT_DIR / bots/iq_acord/bot.json).

You can also pass any CLI subcommand (`batch`, `list`, `validate`, `build`,
`run`, `resume`) directly to `code/main.py` or `code/bot_cli.py`.
"""

from __future__ import annotations

import sys

from bot_cli import main as cli_main
from engine.download import (
    build_safe_download_path,
    sanitize_windows_component,
    validate_saved_file,
)

__all__ = [
    "build_safe_download_path",
    "sanitize_windows_component",
    "validate_saved_file",
    "main",
]

CLI_SUBCOMMANDS = {"list", "validate", "build", "run", "resume", "batch", "-h", "--help"}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in CLI_SUBCOMMANDS:
        return cli_main(args)

    # Default entry point runs iq_acord in Excel batch Loss-Run mode
    return cli_main(["batch", "iq_acord", *args])


if __name__ == "__main__":
    sys.exit(main())

"""IQ Portal ACORD Download Automation — Phase 1 Compatibility Entry Point.

Running `python code/main.py` with no arguments preserves the Phase 1 behavior:
it loads local `.env` overrides (PROSPECT_SEARCH, EXPECTED_PROSPECT_NAME,
DOCUMENT_KEYWORD, DOWNLOAD_ROOT) and executes the migrated `iq_acord` bot
through the Phase 2 shared engine.

You can also pass Phase 2 CLI subcommands (`list`, `validate`, `build`, `run`,
`resume`) directly to `code/main.py` or `code/bot_cli.py`.
"""

from __future__ import annotations

import os
import sys

from bot_cli import main as cli_main
from engine.download import (
    build_safe_download_path,
    sanitize_windows_component,
    validate_saved_file,
)
from engine.profiles import load_local_env
from engine.runner import run_bot
from engine.schemas import RunStatus

__all__ = [
    "build_safe_download_path",
    "sanitize_windows_component",
    "validate_saved_file",
    "main",
]

CLI_SUBCOMMANDS = {"list", "validate", "build", "run", "resume", "-h", "--help"}


def _collect_phase1_env_overrides() -> dict[str, str]:
    """Read Phase 1 .env input variables if configured so existing .env files keep working."""
    load_local_env()
    mapping = {
        "PROSPECT_SEARCH": "prospect_search",
        "EXPECTED_PROSPECT_NAME": "expected_prospect_name",
        "DOCUMENT_KEYWORD": "document_keyword",
        "DOWNLOAD_ROOT": "download_root",
    }
    overrides: dict[str, str] = {}
    for env_key, input_key in mapping.items():
        val = (os.getenv(env_key) or "").strip()
        if val:
            overrides[input_key] = val
    return overrides


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in CLI_SUBCOMMANDS:
        return cli_main(args)

    try:
        overrides = _collect_phase1_env_overrides()
        record = run_bot("iq_acord", input_overrides=overrides)

        if record.status == RunStatus.COMPLETED:
            print("\nDownload completed successfully:")
            print(f"  Prospect Name    : {record.inputs.get('expected_prospect_name', '')}")
            print(f"  Files Downloaded : {len(record.output_paths)}")
            if len(record.output_paths) == 1:
                print(f"  Original Filename: {record.artifacts.get('original_filename', '')}")
                print(f"  Saved Path       : {record.output_paths[0]}")
            else:
                print("  Saved Paths      :")
                for saved in record.output_paths:
                    print(f"    - {saved}")
            return 0

        if record.status == RunStatus.NEEDS_INPUT:
            print(f"\nNEEDS INPUT: {record.needs_input_message}", file=sys.stderr)
            return 2

        print(f"\nERROR: {record.error or 'Run did not complete.'}", file=sys.stderr)
        return 1

    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

"""Command-line interface for managing, validating, drafting, running, and resuming bots."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from engine.adp_batch_runner import run_adp_batch
from engine.adp_excel_batch import (
    DEFAULT_ADP_EXCEL_DIR,
    DEFAULT_ADP_OUTPUT_ROOT,
    DEFAULT_ADP_REPORT_DIR,
)
from engine.batch_runner import run_iq_batch
from engine.builder import BuilderError, build_workflow_draft
from engine.inspector import inspect_bot_interactive
from engine.excel_batch import (
    DEFAULT_BATCH_DOWNLOAD_ROOT,
    DEFAULT_BATCH_INPUT_DIR,
    DEFAULT_BATCH_REPORT_DIR,
    DEFAULT_PROSPECT_COLUMN,
)
from engine.profiles import load_local_env, load_profiles
from engine.runner import resume_run, run_bot
from engine.schemas import RunRecord, RunStatus
from engine.validator import list_bots, load_bot, load_workflow, validate_workflow


def _parse_input_overrides(pairs: list[str] | None) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"Invalid --input '{item}'. Expected key=value format.")
        key, val = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Invalid --input '{item}': key cannot be empty.")
        overrides[key] = val
    return overrides


def _print_run_summary(record: RunRecord) -> int:
    print(f"\nRun Summary ({record.run_id}):")
    print(f"  Bot              : {record.bot_id} (workflow v{record.workflow_version})")
    print(f"  Account Profile  : {record.account_profile}")
    print(f"  Status           : {record.status.value}")
    if record.artifacts.get("employee_search_identifier"):
        print(f"  Employee Search  : {record.artifacts['employee_search_identifier']}")
    if record.artifacts.get("selected_employee_name"):
        print(f"  Selected Employee: {record.artifacts['selected_employee_name']}")
    if record.artifacts.get("selected_position_id"):
        print(f"  Position ID      : {record.artifacts['selected_position_id']}")
    if "notes_discovered" in record.artifacts:
        print(f"  Notes Discovered : {record.artifacts['notes_discovered']}")
    if "completed_pairs" in record.artifacts:
        print(f"  Completed Pairs  : {record.artifacts['completed_pairs']}")
    if "failed_or_incomplete_notes" in record.artifacts:
        print(f"  Incomplete/Failed: {record.artifacts['failed_or_incomplete_notes']}")
    if record.artifacts.get("output_folder"):
        print(f"  Output Folder    : {record.artifacts['output_folder']}")
    if record.artifacts.get("manifest_path"):
        print(f"  Run Manifest     : {record.artifacts['manifest_path']}")
    if record.artifacts.get("original_filename"):
        print(f"  Original Filename: {record.artifacts['original_filename']}")
    if record.output_paths:
        print("  Saved Paths      :")
        for p in record.output_paths:
            print(f"    - {p}")
    if record.needs_input_message:
        print(f"  Needs Input      : {record.needs_input_message}")
    if record.error:
        print(f"  Error            : {record.error}", file=sys.stderr)

    if record.status in {RunStatus.COMPLETED, RunStatus.NO_NOTES}:
        return 0
    if record.status in {RunStatus.NEEDS_INPUT, RunStatus.NOT_FOUND}:
        return 2
    return 1


def _cmd_list(_args: argparse.Namespace) -> int:
    bots = list_bots()
    if not bots:
        print("No bots registered under bots/.")
        return 0

    print("Registered Bots:")
    for bot in bots:
        demo_tag = " [DEMO]" if bot.is_demo else ""
        print(
            f"  - {bot.bot_id}{demo_tag}: {bot.name}\n"
            f"      Website : {bot.website} (allowed: {', '.join(bot.allowed_domains)})\n"
            f"      Workflow: {bot.workflow_file} | Default Profile: {bot.account_profile}"
        )

    profiles = load_profiles()
    if profiles:
        print("\nConfigured Account Profiles (non-secret mappings):")
        for pid, spec in sorted(profiles.items()):
            print(
                f"  - {pid}: username={spec.username_env}, password={spec.password_env} "
                f"({spec.description})"
            )
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    bot = load_bot(args.bot_id)
    workflow, wf_path = load_workflow(bot, args.workflow)
    overrides = _parse_input_overrides(args.input)

    result = validate_workflow(
        bot,
        workflow,
        resolved_inputs=overrides,
        portal_url=bot.website,
        require_ready=not args.allow_draft,
    )

    print(f"Validated {bot.bot_id} ({wf_path.name}, v{workflow.version}, status={workflow.status.value}):")
    if result.valid:
        print("  Result: VALID")
        return 0

    print("  Result: INVALID")
    for err in result.errors:
        print(f"  - {err}")
    return 1


def _cmd_build(args: argparse.Namespace) -> int:
    try:
        res = build_workflow_draft(
            args.bot_id,
            model=args.model,
            instructions_path=Path(args.instructions) if args.instructions else None,
            existing_workflow_path=Path(args.existing_workflow) if args.existing_workflow else None,
            observations_path=Path(args.observations) if args.observations else None,
            images_dir=Path(args.images_dir) if args.images_dir else None,
            max_attempts=args.max_attempts,
        )
    except BuilderError as exc:
        print(f"ERROR (Builder): {exc}", file=sys.stderr)
        return 1

    print(f"Builder Outcome ({res.model}): {res.outcome}")
    print(f"Summary: {res.summary}")
    if res.draft_path:
        print(f"Draft Saved To: {res.draft_path}")
    if res.unresolved_items:
        print("Unresolved Items:")
        for item in res.unresolved_items:
            print(f"  - {item}")
    if res.needs_micro_adapter:
        print("Suggested Micro-Adapters (Rule of Two):")
        for item in res.needs_micro_adapter:
            print(f"  - {item}")
    if res.questions:
        print("Questions:")
        for q in res.questions:
            print(f"  - {q}")
    if res.validation_errors:
        print("Draft Validation Notes (must be resolved before marking ready):")
        for err in res.validation_errors:
            print(f"  - {err}")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    saved = inspect_bot_interactive(args.bot_id)
    print(f"\nCaptured {len(saved)} observation bundle(s) for '{args.bot_id}'.")
    for p in saved:
        print(f"  - {p}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    overrides = _parse_input_overrides(args.input)
    headless_override: bool | None = None
    if args.headless:
        headless_override = True
    elif args.headed:
        headless_override = False

    record = run_bot(
        args.bot_id,
        profile_id=args.profile,
        input_overrides=overrides,
        workflow_file=args.workflow,
        allow_draft=args.allow_draft,
        headless_override=headless_override,
    )
    return _print_run_summary(record)


def _cmd_resume(args: argparse.Namespace) -> int:
    headless_override: bool | None = None
    if args.headless:
        headless_override = True
    elif args.headed:
        headless_override = False

    record = resume_run(
        args.run_id,
        bot_id=args.bot,
        profile_id=args.profile,
        allow_draft=args.allow_draft,
        headless_override=headless_override,
    )
    return _print_run_summary(record)


def _cmd_batch(args: argparse.Namespace) -> int:
    headless_override: bool | None = None
    if args.headless:
        headless_override = True
    elif args.headed:
        headless_override = False

    if args.bot_id == "adp_employee_notes_single":
        bot = load_bot(args.bot_id)
        bot_batch = bot.batch

        wb_raw = args.workbook or (os.getenv("ADP_BATCH_WORKBOOK") or "").strip() or None
        dir_raw = (
            args.input_dir
            or (os.getenv("ADP_BATCH_INPUT_DIR") or "").strip()
            or (bot_batch.input_dir if bot_batch else None)
        )
        sheet_raw = args.sheet or (os.getenv("ADP_BATCH_SHEET") or "").strip() or None
        out_raw = (
            args.output_root
            or args.download_root
            or (os.getenv("ADP_BATCH_OUTPUT_ROOT") or "").strip()
            or (bot_batch.output_root if bot_batch and bot_batch.output_root else None)
            or bot.default_inputs.get("output_root")
        )
        rep_raw = (
            args.report_dir
            or (os.getenv("ADP_BATCH_REPORT_DIR") or "").strip()
            or (bot_batch.report_dir if bot_batch else None)
        )

        summary = run_adp_batch(
            workbook_path=Path(wb_raw) if wb_raw else None,
            input_dir=Path(dir_raw) if dir_raw else DEFAULT_ADP_EXCEL_DIR,
            sheet_name=sheet_raw,
            output_root=Path(out_raw) if out_raw else DEFAULT_ADP_OUTPUT_ROOT,
            report_dir=Path(rep_raw) if rep_raw else DEFAULT_ADP_REPORT_DIR,
            profile_id=args.profile,
            resume_run_id=args.resume_run_id,
            headless_override=headless_override,
        )

        print(f"\nADP Excel Batch Summary ({summary.run_id}):")
        print(f"  Bot              : {summary.bot_id} (profile '{summary.account_profile}')")
        print(f"  Source Workbook  : {summary.workbook_path} [{summary.worksheet}]")
        if summary.backup_path:
            print(f"  Workbook Backup  : {summary.backup_path}")
        print(f"  Output Root      : {summary.output_root}")
        print(f"  Results Report   : {summary.report_path}")
        print(f"  Checkpoint       : {summary.checkpoint_path}")
        print(f"  Employee Rows    : {len(summary.results)}/{summary.total_rows} processed")

        counts: dict[str, int] = {}
        for res in summary.results:
            counts[res.status_code] = counts.get(res.status_code, 0) + 1
        for status_name, cnt in sorted(counts.items()):
            print(f"    - {status_name}: {cnt}")

        if summary.pending_source_update_rows:
            print(
                "  WARNING: Source workbook was locked/unavailable; updates are still pending for row(s): "
                f"{summary.pending_source_update_rows}. Close Excel and resume with --resume-run-id {summary.run_id}.",
                file=sys.stderr,
            )
        if summary.stopped_early_reason:
            print(f"  Stopped Early    : {summary.stopped_early_reason}", file=sys.stderr)
            return 1
        return 0

    if args.bot_id != "iq_acord":
        raise ValueError(
            f"Excel batch mode is supported for 'iq_acord' and 'adp_employee_notes_single', not '{args.bot_id}'."
        )

    bot = load_bot(args.bot_id)
    bot_batch = bot.batch

    wb_raw = args.workbook or (os.getenv("BATCH_WORKBOOK") or "").strip() or None
    dir_raw = (
        args.input_dir
        or (os.getenv("BATCH_INPUT_DIR") or "").strip()
        or (bot_batch.input_dir if bot_batch else None)
    )
    sheet_raw = args.sheet or (os.getenv("BATCH_SHEET") or "").strip() or None
    col_raw = (
        args.prospect_column
        or (os.getenv("BATCH_PROSPECT_COLUMN") or "").strip()
        or (bot_batch.prospect_column if bot_batch else DEFAULT_PROSPECT_COLUMN)
    )
    dl_raw = (
        args.download_root
        or (os.getenv("BATCH_DOWNLOAD_ROOT") or "").strip()
        or (bot_batch.download_root if bot_batch else None)
    )
    rep_raw = (
        args.report_dir
        or (os.getenv("BATCH_REPORT_DIR") or "").strip()
        or (bot_batch.report_dir if bot_batch else None)
    )

    summary = run_iq_batch(
        workbook_path=Path(wb_raw) if wb_raw else None,
        input_dir=Path(dir_raw) if dir_raw else DEFAULT_BATCH_INPUT_DIR,
        sheet_name=sheet_raw,
        prospect_column=col_raw,
        download_root=Path(dl_raw) if dl_raw else DEFAULT_BATCH_DOWNLOAD_ROOT,
        report_dir=Path(rep_raw) if rep_raw else DEFAULT_BATCH_REPORT_DIR,
        profile_id=args.profile,
        resume_run_id=args.resume_run_id,
        headless_override=headless_override,
    )

    print(f"\nExcel Batch Summary ({summary.run_id}):")
    print(f"  Bot              : {summary.bot_id} (profile '{summary.account_profile}')")
    print(f"  Source Workbook  : {summary.workbook_path} [{summary.worksheet}]")
    if summary.backup_path:
        print(f"  Workbook Backup  : {summary.backup_path}")
    print(f"  Download Root    : {summary.download_root}")
    print(f"  Results Report   : {summary.report_path}")
    print(f"  Checkpoint       : {summary.checkpoint_path}")
    print(f"  Prospect Rows    : {len(summary.results)}/{summary.total_rows} processed")

    counts: dict[str, int] = {}
    for res in summary.results:
        counts[res.status] = counts.get(res.status, 0) + 1
    for status_name, cnt in sorted(counts.items()):
        print(f"    - {status_name}: {cnt}")

    if summary.pending_source_update_rows:
        print(
            "  WARNING: Source workbook was locked/unavailable; updates are still pending for row(s): "
            f"{summary.pending_source_update_rows}. Close Excel and resume with --resume-run-id {summary.run_id}.",
            file=sys.stderr,
        )
    if summary.stopped_early_reason:
        print(f"  Stopped Early    : {summary.stopped_early_reason}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bot_cli",
        description="Phase 2 Multi-Website Automation Bot CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List registered bots and account profiles.")
    p_list.set_defaults(func=_cmd_list)

    p_val = sub.add_parser("validate", help="Validate a bot workflow before execution.")
    p_val.add_argument("bot_id", help="Registered bot ID (e.g., iq_acord).")
    p_val.add_argument("--workflow", default=None, help="Optional workflow filename or path.")
    p_val.add_argument("--allow-draft", action="store_true", help="Allow status=draft during validation.")
    p_val.add_argument("--input", action="append", help="Input override in key=value format.")
    p_val.set_defaults(func=_cmd_validate)

    p_build = sub.add_parser("build", help="Draft or update a workflow using OpenAI Responses API.")
    p_build.add_argument("bot_id", help="Registered bot ID.")
    p_build.add_argument("--model", default=None, help="OpenAI model name (default: OPENAI_MODEL or gpt-6.1-terra).")
    p_build.add_argument("--instructions", default=None, help="Optional path to instructions markdown.")
    p_build.add_argument("--existing-workflow", default=None, help="Optional existing workflow JSON path.")
    p_build.add_argument("--observations", default=None, help="Optional live-page/DOM observations file.")
    p_build.add_argument("--images-dir", default=None, help="Optional directory containing reference screenshots.")
    p_build.add_argument("--max-attempts", type=int, default=2, help="Max bounded generation attempts (default: 2).")
    p_build.set_defaults(func=_cmd_build)

    p_inspect = sub.add_parser(
        "inspect",
        help="Interactively capture non-secret live DOM, iframe, and Shadow DOM observations for a bot.",
    )
    p_inspect.add_argument("bot_id", help="Registered bot ID to inspect.")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_run = sub.add_parser("run", help="Run a validated bot workflow.")
    p_run.add_argument("bot_id", help="Registered bot ID (e.g., iq_acord).")
    p_run.add_argument("--profile", default=None, help="Account profile ID override.")
    p_run.add_argument("--workflow", default=None, help="Optional workflow filename or path.")
    p_run.add_argument("--allow-draft", action="store_true", help="Permit running a draft workflow for controlled testing.")
    p_run.add_argument("--input", action="append", help="Input override in key=value format.")
    mode = p_run.add_mutually_exclusive_group()
    mode.add_argument("--headless", action="store_true", help="Run Chromium headless.")
    mode.add_argument("--headed", action="store_true", help="Run Chromium visible (headed).")
    p_run.set_defaults(func=_cmd_run)

    p_res = sub.add_parser("resume", help="Resume a recorded run by run_id.")
    p_res.add_argument("run_id", help="Previously recorded run_id.")
    p_res.add_argument("--bot", default=None, help="Optional bot_id check.")
    p_res.add_argument("--profile", default=None, help="Optional profile_id check (must match original).")
    p_res.add_argument("--allow-draft", action="store_true", help="Allow resuming a draft workflow test run.")
    rmode = p_res.add_mutually_exclusive_group()
    rmode.add_argument("--headless", action="store_true", help="Run Chromium headless.")
    rmode.add_argument("--headed", action="store_true", help="Run Chromium visible (headed).")
    p_res.set_defaults(func=_cmd_resume)

    p_batch = sub.add_parser(
        "batch",
        help="Run or resume Excel batch execution (iq_acord or adp_employee_notes_single).",
    )
    p_batch.add_argument(
        "bot_id",
        nargs="?",
        default="iq_acord",
        help="Bot ID (iq_acord or adp_employee_notes_single; default: iq_acord).",
    )
    p_batch.add_argument("--workbook", default=None, help="Exact path to input .xlsx workbook.")
    p_batch.add_argument(
        "--input-dir",
        default=None,
        help="Input directory to discover a single .xlsx workbook (defaults to bot.json batch.input_dir).",
    )
    p_batch.add_argument("--sheet", default=None, help="Optional worksheet name.")
    p_batch.add_argument(
        "--prospect-column",
        default=None,
        help=f"Prospect column header name for iq_acord (default: '{DEFAULT_PROSPECT_COLUMN}').",
    )
    p_batch.add_argument(
        "--download-root",
        default=None,
        help=f"Root folder for iq_acord downloads (default: {DEFAULT_BATCH_DOWNLOAD_ROOT}).",
    )
    p_batch.add_argument(
        "--output-root",
        default=None,
        help=f"Root folder for ADP Employee Notes folders (default: {DEFAULT_ADP_OUTPUT_ROOT}).",
    )
    p_batch.add_argument(
        "--report-dir",
        default=None,
        help=f"Directory for separate Excel run reports (default: {DEFAULT_BATCH_REPORT_DIR}).",
    )
    p_batch.add_argument("--profile", default=None, help="Account profile ID override (default: iq_default).")
    p_batch.add_argument("--resume-run-id", default=None, help="Resume an existing batch run by run_id.")
    bmode = p_batch.add_mutually_exclusive_group()
    bmode.add_argument("--headless", action="store_true", help="Run Chromium headless.")
    bmode.add_argument("--headed", action="store_true", help="Run Chromium visible (headed).")
    p_batch.set_defaults(func=_cmd_batch)

    return parser


def main(argv: list[str] | None = None) -> int:
    load_local_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

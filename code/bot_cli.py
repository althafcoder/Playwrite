"""Command-line interface for managing, validating, drafting, running, and resuming bots."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from engine.builder import BuilderError, build_workflow_draft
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

    if record.status == RunStatus.COMPLETED:
        return 0
    if record.status == RunStatus.NEEDS_INPUT:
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
    if res.questions:
        print("Questions:")
        for q in res.questions:
            print(f"  - {q}")
    if res.validation_errors:
        print("Draft Validation Notes (must be resolved before marking ready):")
        for err in res.validation_errors:
            print(f"  - {err}")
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

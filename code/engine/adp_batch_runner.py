"""ADP Workforce Now — Excel Batch Sequential Employee Notes Export Orchestrator.

Logs into ADP once (reusing persistent Chrome profile & manual MFA/OTP), navigates once to
People -> Employee Notes ('all employees'), and loops sequentially over every employee row
in C:\\Users\\c1755\\Documents\\ADP_excel:
  click 'Search for people' -> By Position -> type Ass ID -> match Status (+ Position ID tie-breaker)
  -> verify Employee Name -> export all notes (clipped PDF + verbatim UTF-8 TXT) into
  <output_root>\\<Ass ID>_<Employee Name>[_<Position ID>] -> write back Columns B/D/G-L in Excel
  -> checkpoint -> next employee.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Page

from .actions import ActionContext, atomic_replace_file, wait_for_loaders_to_clear
from .adp_excel_batch import (
    ADP_BATCH_NOTE_AMBIGUOUS,
    ADP_BATCH_NOTE_COMPLETED,
    ADP_BATCH_NOTE_FAILED,
    ADP_BATCH_NOTE_NAME_MISMATCH,
    ADP_BATCH_NOTE_NO_NOTES,
    ADP_BATCH_NOTE_NOT_FOUND,
    ADP_BATCH_NOTE_PARTIAL,
    ADP_BATCH_NOTE_STATUS_MISMATCH,
    DEFAULT_ADP_EXCEL_DIR,
    DEFAULT_ADP_OUTPUT_ROOT,
    DEFAULT_ADP_REPORT_DIR,
    AdpEmployeeBatchResult,
    AdpEmployeeInputRow,
    AdpExcelBatchConfigError,
    AdpSourceWorkbookLockedError,
    AdpSourceWorkbookUpdater,
    build_adp_batch_folder_name,
    build_adp_report_path,
    compute_adp_input_fingerprint,
    load_adp_employee_rows,
    select_adp_workbook,
    write_adp_batch_report,
)
from .adp_notes import (
    SessionExpiredError,
    _is_authenticated_adp,
    _is_login_screen_visible,
    _wait_for_adp_busy_indicator,
    adp_export_employee_notes,
    adp_open_employee_notes,
    adp_search_match_and_select_employee,
    adp_select_all_employees_filter,
    adp_submit_credentials,
    build_adp_employee_folder,
)
from .browser import BrowserManager
from .paths import BROWSER_PROFILES_DIR, RUNS_DIR, ensure_runtime_dirs
from .profiles import resolve_account_profile, sanitize_error_text
from .schemas import ActionType, ExpectedResult, RunStatus, WorkflowStep
from .validator import load_bot

TERMINAL_SKIP_ON_RESUME_STATUSES = {
    "completed",
    "no_notes",
    "name_mismatch",
    "not_found",
    "status_mismatch",
    "ambiguous",
}


@dataclass
class AdpBatchRunSummary:
    run_id: str
    bot_id: str
    account_profile: str
    workbook_path: Path
    worksheet: str
    backup_path: Path | None
    output_root: Path
    report_path: Path
    checkpoint_path: Path
    total_rows: int
    results: list[AdpEmployeeBatchResult] = field(default_factory=list)
    pending_source_update_rows: list[int] = field(default_factory=list)
    stopped_early_reason: str | None = None


def _fmt_local_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _checkpoint_path(run_id: str, runs_dir: Path | None = None) -> Path:
    base = (runs_dir or RUNS_DIR) / "adp_employee_notes_single" / run_id
    base.mkdir(parents=True, exist_ok=True)
    return base / "adp_batch_checkpoint.json"


def _save_batch_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    atomic_replace_file(tmp, path)


def _load_batch_checkpoint(run_id: str, runs_dir: Path | None = None) -> tuple[Path, dict[str, Any]]:
    path = (runs_dir or RUNS_DIR) / "adp_employee_notes_single" / run_id / "adp_batch_checkpoint.json"
    if not path.exists():
        raise FileNotFoundError(f"ADP batch checkpoint not found for run_id '{run_id}': {path}")
    return path, json.loads(path.read_text(encoding="utf-8"))


def _dummy_step(step_id: str, name: str, action: ActionType, params: dict[str, Any] | None = None) -> WorkflowStep:
    return WorkflowStep(
        id=step_id,
        name=name,
        action=action,
        params=params or {},
        expected_result=ExpectedResult(description=name, wait_for_loaders=False),
    )


def _wait_for_adp_auth(
    page: Page,
    timeout_ms: int,
    *,
    log: Callable[[str], None],
    on_otp_wait: Callable[[Page], None] | None = None,
) -> None:
    if _is_authenticated_adp(page):
        return

    log(
        "[waiting_for_otp] If ADP requests MFA/OTP or manual verification, complete it in the open "
        f"browser window. Waiting up to {timeout_ms // 1000} seconds..."
    )
    if on_otp_wait is not None:
        on_otp_wait(page)

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        if _is_authenticated_adp(page):
            wait_for_loaders_to_clear(page, min(timeout_ms, 30_000))
            return
        page.wait_for_timeout(300)

    raise TimeoutError(
        f"Timed out after {timeout_ms // 1000}s waiting for ADP authenticated main navigation ('People')."
    )


def run_adp_batch(
    *,
    workbook_path: Path | None = None,
    input_dir: Path | None = None,
    sheet_name: str | None = None,
    output_root: Path | None = None,
    report_dir: Path | None = None,
    profile_id: str | None = None,
    resume_run_id: str | None = None,
    headless_override: bool | None = None,
    bots_dir: Path | None = None,
    profiles_dir: Path | None = None,
    env_path: Path | None = None,
    env_override: dict[str, str] | None = None,
    runs_dir: Path | None = None,
    log: Callable[[str], None] = print,
    on_otp_wait: Callable[[Page], None] | None = None,
    on_after_employee: Callable[[int, AdpEmployeeBatchResult], None] | None = None,
) -> AdpBatchRunSummary:
    """Execute or resume an Excel-driven sequential multi-employee ADP Employee Notes export."""
    bot = load_bot("adp_employee_notes_single", bots_dir=bots_dir)

    prior_ckpt: dict[str, Any] | None = None
    if resume_run_id:
        ckpt_path, prior_ckpt = _load_batch_checkpoint(resume_run_id, runs_dir=runs_dir)
        selected_profile = profile_id or prior_ckpt["account_profile"]
        if selected_profile != prior_ckpt["account_profile"]:
            raise AdpExcelBatchConfigError(
                f"Run '{resume_run_id}' is bound to profile '{prior_ckpt['account_profile']}', "
                f"not '{selected_profile}'. Refusing to mix credentials."
            )
        resolved_workbook = Path(prior_ckpt["workbook_path"]).resolve()
        selected_sheet = prior_ckpt["worksheet"]
        resolved_output_root = Path(prior_ckpt["output_root"]).resolve()
        report_path = Path(prior_ckpt["report_path"]).resolve()
        run_id = resume_run_id
    else:
        selected_profile = profile_id or bot.account_profile
        resolved_workbook = select_adp_workbook(
            workbook_path=workbook_path,
            input_dir=input_dir or DEFAULT_ADP_EXCEL_DIR,
        )
        resolved_output_root = (
            output_root
            or (Path(bot.default_inputs["output_root"]) if bot.default_inputs.get("output_root") else DEFAULT_ADP_OUTPUT_ROOT)
        ).expanduser().resolve()
        resolved_report_dir = (report_dir or DEFAULT_ADP_REPORT_DIR).expanduser().resolve()
        run_id = f"adp_batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        report_path = build_adp_report_path(resolved_report_dir, run_id)
        ckpt_path = _checkpoint_path(run_id, runs_dir=runs_dir)
        selected_sheet = sheet_name

    resolved_output_root.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    actual_sheet, header_row, employee_rows = load_adp_employee_rows(
        resolved_workbook,
        sheet_name=selected_sheet,
    )
    if not employee_rows:
        raise AdpExcelBatchConfigError(
            f"Worksheet '{actual_sheet}' in {resolved_workbook.name} contains no nonblank Ass ID rows."
        )

    fingerprint = compute_adp_input_fingerprint(employee_rows)
    if prior_ckpt and prior_ckpt.get("input_fingerprint") != fingerprint:
        log(
            "[warning] Source workbook rows changed since initial run; continuing using row-number checkpoint mapping."
        )

    credentials = resolve_account_profile(
        selected_profile,
        bot_id=bot.bot_id,
        profiles_dir=profiles_dir,
        env_path=env_path,
        env_override=env_override,
    )

    updater = AdpSourceWorkbookUpdater(resolved_workbook, actual_sheet, header_row)
    if prior_ckpt and prior_ckpt.get("backup_path"):
        bp = Path(prior_ckpt["backup_path"])
        if bp.exists():
            updater.backup_path = bp

    results_by_row: dict[int, AdpEmployeeBatchResult] = {}
    pending_update_rows: set[int] = set()
    if prior_ckpt:
        for item in prior_ckpt.get("results", []):
            res_obj = AdpEmployeeBatchResult.from_dict(item)
            results_by_row[res_obj.source_row] = res_obj
        for rnum in prior_ckpt.get("pending_source_update_rows", []):
            pending_update_rows.add(int(rnum))

    def _ordered_results() -> list[AdpEmployeeBatchResult]:
        return [results_by_row[r] for r in sorted(results_by_row)]

    def _persist_durable(stopped_reason: str | None = None) -> None:
        ordered = _ordered_results()
        # Flush pending + newly completed rows into source Excel workbook
        to_write = [results_by_row[r] for r in sorted(pending_update_rows) if r in results_by_row]
        if to_write:
            try:
                updater.apply_results(to_write)
                pending_update_rows.clear()
            except AdpSourceWorkbookLockedError as lock_exc:
                log(f"[warning] {lock_exc} (queued for retry on next row / resume)")

        write_adp_batch_report(
            report_path,
            ordered,
            run_id=run_id,
            source_workbook=resolved_workbook,
            worksheet=actual_sheet,
            output_root=resolved_output_root,
        )

        payload = {
            "run_id": run_id,
            "bot_id": bot.bot_id,
            "account_profile": credentials.profile_id,
            "workbook_path": str(resolved_workbook),
            "worksheet": actual_sheet,
            "backup_path": str(updater.backup_path) if updater.backup_path else None,
            "output_root": str(resolved_output_root),
            "report_path": str(report_path),
            "input_fingerprint": fingerprint,
            "total_rows": len(employee_rows),
            "results": [r.to_dict() for r in ordered],
            "pending_source_update_rows": sorted(pending_update_rows),
            "stopped_early_reason": stopped_reason,
            "updated_at": datetime.now().astimezone().isoformat(),
        }
        _save_batch_checkpoint(ckpt_path, payload)

    # Create backup & initial checkpoint before launching browser
    updater.create_backup_once()
    ensure_runtime_dirs(bot.bot_id, run_id)
    run_dir = ckpt_path.parent
    _persist_durable()

    # Determine which rows still need processing
    rows_to_run: list[AdpEmployeeInputRow] = []
    for emp_row in employee_rows:
        prior_res = results_by_row.get(emp_row.row_number)
        if prior_res is not None and prior_res.status_code in TERMINAL_SKIP_ON_RESUME_STATUSES:
            log(
                f"[resume] Skipping Row {emp_row.row_number} ({emp_row.ass_id} / {emp_row.employee_name}): "
                f"already finished ({prior_res.notes})."
            )
            continue
        rows_to_run.append(emp_row)

    if not rows_to_run:
        log(f"[completed] All {len(employee_rows)} employee row(s) are already completed.")
        _persist_durable()
        return AdpBatchRunSummary(
            run_id=run_id,
            bot_id=bot.bot_id,
            account_profile=credentials.profile_id,
            workbook_path=resolved_workbook,
            worksheet=actual_sheet,
            backup_path=updater.backup_path,
            output_root=resolved_output_root,
            report_path=report_path,
            checkpoint_path=ckpt_path,
            total_rows=len(employee_rows),
            results=_ordered_results(),
            pending_source_update_rows=sorted(pending_update_rows),
        )

    headless = bot.headless if headless_override is None else headless_override
    user_data_dir: Path | None = None
    if bot.persist_session:
        base_profiles = (runs_dir.parent / "browser_profiles") if runs_dir else BROWSER_PROFILES_DIR
        user_data_dir = base_profiles / credentials.profile_id

    browser_manager = BrowserManager(
        headless=headless,
        element_timeout_ms=bot.timeouts.element_timeout_ms,
        navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
        allowed_domains=bot.allowed_domains,
        user_data_dir=user_data_dir,
    )

    people_filter = bot.default_inputs.get("people_filter", "all employees")
    display_results = bot.default_inputs.get("display_results", "By Position")
    portal_url = credentials.portal_url or bot.website
    stopped_early_reason: str | None = None

    try:
        page = browser_manager.start()
        ctx = ActionContext(
            page=page,
            browser_manager=browser_manager,
            inputs={
                "people_filter": people_filter,
                "display_results": display_results,
                "output_root": str(resolved_output_root),
            },
            credentials=credentials,
            default_portal_url=portal_url,
            element_timeout_ms=bot.timeouts.element_timeout_ms,
            navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
            otp_timeout_ms=bot.timeouts.otp_timeout_ms,
            run_id=run_id,
            run_dir=run_dir,
        )

        # 1. Authenticate ONCE
        log(f"[running] Opening ADP Workforce Now ({portal_url})...")
        browser_manager.assert_url_allowed(portal_url)
        page.goto(portal_url, wait_until="domcontentloaded", timeout=bot.timeouts.navigation_timeout_ms)
        wait_for_loaders_to_clear(page, bot.timeouts.navigation_timeout_ms)
        browser_manager.assert_url_allowed(page.url)

        adp_submit_credentials(
            _dummy_step("submit_adp_credentials", "Submit ADP Credentials", ActionType.CLICK, {"remember_user_id": "true"}),
            ctx,
        )
        _wait_for_adp_auth(page, bot.timeouts.otp_timeout_ms, log=log, on_otp_wait=on_otp_wait)

        # 2. Navigate ONCE to People -> Employee Notes and set 'all employees' filter
        log("[running] Opening People -> Employee Notes...")
        adp_open_employee_notes(
            _dummy_step("open_employee_notes", "Open People -> Employee Notes", ActionType.CLICK),
            ctx,
        )
        log(f"[running] Selecting people filter '{people_filter}'...")
        adp_select_all_employees_filter(
            _dummy_step(
                "select_all_employees_filter",
                "Select People Filter",
                ActionType.CLICK,
                {"people_filter": people_filter},
            ),
            ctx,
        )

        # 3. Process every pending employee sequentially via 'Search for people'
        total_batch = len(employee_rows)
        for idx, emp_row in enumerate(rows_to_run, start=1):
            if _is_login_screen_visible(page) and not _is_authenticated_adp(page):
                stopped_early_reason = (
                    f"ADP session expired before Row {emp_row.row_number} ({emp_row.ass_id}). "
                    f"Resume with --resume-run-id {run_id}."
                )
                log(f"[stopped] {stopped_early_reason}")
                break

            start_dt = datetime.now()
            t0 = time.monotonic()
            log(
                f"[running] [{idx}/{len(rows_to_run)} pending | Row {emp_row.row_number}/{total_batch}] "
                f"Processing Ass ID='{emp_row.ass_id}', Name='{emp_row.employee_name}', Status='{emp_row.status}'..."
            )

            res = AdpEmployeeBatchResult(
                source_workbook=str(resolved_workbook),
                worksheet=actual_sheet,
                source_row=emp_row.row_number,
                ass_id=emp_row.ass_id,
                employee_name=emp_row.employee_name,
                expected_status=emp_row.status,
                start_time=_fmt_local_ts(start_dt),
            )

            try:
                search_out = adp_search_match_and_select_employee(
                    ctx,
                    emp_search_id=emp_row.ass_id,
                    expected_name=emp_row.employee_name,
                    expected_status=emp_row.status,
                    expected_position_id=emp_row.position_id_hint,
                    display_results=display_results,
                )
                res.web_id = search_out.web_id
                res.web_name = search_out.web_name
                res.web_status = search_out.web_status

                if search_out.status == "not_found":
                    res.status_code = "not_found"
                    res.portal_count = 0
                    res.folder_count = 0
                    res.notes = ADP_BATCH_NOTE_NOT_FOUND
                    log(f"[not_found] Row {emp_row.row_number} ({emp_row.ass_id}): {search_out.message}")

                elif search_out.status == "status_mismatch":
                    res.status_code = "status_mismatch"
                    res.portal_count = 0
                    res.folder_count = 0
                    res.notes = ADP_BATCH_NOTE_STATUS_MISMATCH
                    log(f"[status_mismatch] Row {emp_row.row_number} ({emp_row.ass_id}): {search_out.message}")

                elif search_out.status == "name_mismatch":
                    res.status_code = "name_mismatch"
                    res.portal_count = None
                    res.folder_count = 0
                    res.notes = ADP_BATCH_NOTE_NAME_MISMATCH
                    log(f"[name_mismatch] Row {emp_row.row_number} ({emp_row.ass_id}): {search_out.message}")

                elif search_out.status == "ambiguous":
                    res.status_code = "ambiguous"
                    res.notes = ADP_BATCH_NOTE_AMBIGUOUS
                    res.error = search_out.message
                    log(f"[ambiguous] Row {emp_row.row_number} ({emp_row.ass_id}): {search_out.message}")

                elif search_out.status == "matched":
                    # Build folder name: <Ass ID>_<Employee Name>[_<Position ID on duplicate Ass ID>]
                    folder_name = build_adp_batch_folder_name(
                        emp_row.ass_id,
                        emp_row.employee_name or search_out.web_name,
                        position_id=search_out.web_id or emp_row.position_id_hint,
                        include_position_id=emp_row.is_duplicate_ass_id,
                    )
                    emp_folder = build_adp_employee_folder(
                        resolved_output_root,
                        emp_row.ass_id,
                        folder_name=folder_name,
                    )
                    emp_manifest = run_dir / f"employee_row_{emp_row.row_number}_manifest.json"

                    ctx.inputs["employee_search_identifier"] = emp_row.ass_id
                    ctx.inputs["employee_folder_name"] = folder_name
                    ctx.inputs["output_root"] = str(resolved_output_root)
                    ctx.runtime_cache["adp_manifest_path"] = emp_manifest

                    export_out = adp_export_employee_notes(
                        _dummy_step(
                            "export_employee_notes",
                            "Export Employee Notes",
                            ActionType.VERIFY,
                            {
                                "employee_search_identifier": emp_row.ass_id,
                                "output_root": str(resolved_output_root),
                                "employee_folder_name": folder_name,
                            },
                        ),
                        ctx,
                    )
                    art = export_out.artifacts
                    discovered = int(art.get("notes_discovered", "0") or "0")
                    completed_pairs = int(art.get("completed_pairs", "0") or "0")
                    failed_notes = int(art.get("failed_or_incomplete_notes", "0") or "0")
                    res.manifest_path = str(emp_manifest)

                    if export_out.run_status_override == RunStatus.NO_NOTES.value or discovered == 0:
                        res.status_code = "no_notes"
                        res.portal_count = 0
                        res.folder_count = 0
                        res.notes = ADP_BATCH_NOTE_NO_NOTES
                        log(f"[no_notes] Row {emp_row.row_number} ({emp_row.ass_id}): Notes not available.")
                    elif failed_notes == 0 and export_out.run_status_override != RunStatus.PARTIAL.value:
                        res.status_code = "completed"
                        res.portal_count = discovered
                        res.folder_count = completed_pairs
                        res.folder_path = str(emp_folder)
                        res.notes = ADP_BATCH_NOTE_COMPLETED
                        log(
                            f"[completed] Row {emp_row.row_number} ({emp_row.ass_id}): "
                            f"{completed_pairs}/{discovered} note pair(s) exported -> {emp_folder}"
                        )
                    else:
                        res.status_code = "partial"
                        res.portal_count = discovered
                        res.folder_count = completed_pairs
                        res.folder_path = str(emp_folder)
                        res.notes = f"{ADP_BATCH_NOTE_PARTIAL} ({completed_pairs}/{discovered})"
                        log(
                            f"[partial] Row {emp_row.row_number} ({emp_row.ass_id}): "
                            f"{completed_pairs}/{discovered} note pair(s) exported ({failed_notes} failed)."
                        )

            except SessionExpiredError as exc:
                clean_err = sanitize_error_text(str(exc), credentials)
                res.status_code = "failed"
                res.notes = f"{ADP_BATCH_NOTE_FAILED}: Session expired"
                res.error = clean_err
                end_dt = datetime.now()
                res.end_time = _fmt_local_ts(end_dt)
                res.tot_secs = round(time.monotonic() - t0, 1)
                results_by_row[emp_row.row_number] = res
                pending_update_rows.add(emp_row.row_number)
                stopped_early_reason = f"ADP session expired on Row {emp_row.row_number} ({emp_row.ass_id}): {clean_err}"
                _persist_durable(stopped_reason=stopped_early_reason)
                log(f"[stopped] {stopped_early_reason}")
                break

            except Exception as exc:
                clean_err = sanitize_error_text(str(exc), credentials)
                res.status_code = "failed"
                res.notes = f"{ADP_BATCH_NOTE_FAILED}: {clean_err[:120]}"
                res.error = clean_err
                log(f"[failed] Row {emp_row.row_number} ({emp_row.ass_id}): {clean_err}")
                # Best-effort recovery back to Employee Notes before next employee
                try:
                    _wait_for_adp_busy_indicator(page, timeout_ms=15_000, allow_reload_recovery=False)
                except Exception:
                    pass

            end_dt = datetime.now()
            res.end_time = _fmt_local_ts(end_dt)
            res.tot_secs = round(time.monotonic() - t0, 1)

            results_by_row[emp_row.row_number] = res
            pending_update_rows.add(emp_row.row_number)
            _persist_durable()

            if on_after_employee is not None:
                on_after_employee(emp_row.row_number, res)

    finally:
        browser_manager.close()

    _persist_durable(stopped_reason=stopped_early_reason)

    return AdpBatchRunSummary(
        run_id=run_id,
        bot_id=bot.bot_id,
        account_profile=credentials.profile_id,
        workbook_path=resolved_workbook,
        worksheet=actual_sheet,
        backup_path=updater.backup_path,
        output_root=resolved_output_root,
        report_path=report_path,
        checkpoint_path=ckpt_path,
        total_rows=len(employee_rows),
        results=_ordered_results(),
        pending_source_update_rows=sorted(pending_update_rows),
        stopped_early_reason=stopped_early_reason,
    )

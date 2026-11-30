"""IQ ACORD Excel Batch Loss-Run Download Orchestrator.

Reuses the Phase 2 BrowserManager, account profiles, IQ login/OTP helpers,
download validation, and durable checkpointing to process prospect rows
sequentially from an Excel workbook.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Download, Locator, Page

from .actions import (
    ActionContext,
    ActionExecutionError,
    find_column_index,
    find_first_visible,
    normalize_text,
    wait_for_loaders_to_clear,
)
from .adapters import (
    DOWNLOAD_ICON_SELECTORS,
    EDIT_ICON_SELECTORS,
    FILE_ATTACHMENTS_TEXT_RE,
    GLOBAL_SEARCH_SELECTORS,
    LOGIN_BUTTON_NAME_RE,
    PASSWORD_INPUT_SELECTORS,
    PROSPECTS_TAB_TEXT_RE,
    QUOTE_MANAGEMENT_TEXT_RE,
    SIDEBAR_CONTAINERS,
    SUBMISSION_LISTS_TEXT_RE,
    UPLOAD_FILES_STEP_RE,
    USERNAME_INPUT_SELECTORS,
    _extract_row_filename_info,
)
from .browser import BrowserManager
from .download import (
    build_batch_attachment_path,
    build_prospect_folder_path,
    finalize_verified_download,
    sanitize_windows_component,
    validate_saved_file,
)
from .excel_batch import (
    AttachmentRecord,
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_FAILED,
    BATCH_STATUS_NEEDS_REVIEW,
    BATCH_STATUS_NO_LOSS_RUNS,
    BATCH_STATUS_NOT_FOUND,
    BATCH_STATUS_PARTIAL,
    DEFAULT_BATCH_DOWNLOAD_ROOT,
    DEFAULT_BATCH_INPUT_DIR,
    DEFAULT_BATCH_REPORT_DIR,
    DEFAULT_PROSPECT_COLUMN,
    ExcelBatchConfigError,
    ProspectBatchResult,
    ProspectInputRow,
    SourceWorkbookUpdater,
    build_report_path,
    compute_input_fingerprint,
    load_prospect_rows,
    select_input_workbook,
    validate_output_directories,
    write_results_report,
)
from .paths import RUNS_DIR, ensure_runtime_dirs
from .profiles import ResolvedCredentials, resolve_account_profile, sanitize_error_text
from .validator import load_bot

# Pagination controls commonly used in Angular / PrimeNG / Bootstrap / custom tables
NEXT_PAGE_SELECTORS = [
    "button[aria-label*='Next' i]:not([disabled])",
    "a[aria-label*='Next' i]:not(.disabled)",
    ".p-paginator-next:not(.p-disabled):not([disabled])",
    "li.next:not(.disabled) a",
    "li.page-item:not(.disabled) a[aria-label*='Next' i]",
    "button.next-page:not([disabled])",
    "a[rel='next']:not(.disabled)",
]

FIRST_PAGE_SELECTORS = [
    "button[aria-label*='First' i]:not([disabled])",
    ".p-paginator-first:not(.p-disabled):not([disabled])",
    "button.first-page:not([disabled])",
]

KNOWN_NON_LOSS_RUN_TYPES = {
    "acord",
    "supplemental",
    "wage by class code",
    "others",
    "other",
    "application",
    "proposal",
    "quote",
    "policy",
    "binder",
    "endorsement",
    "invoice",
    "certificate",
    "questionnaire",
}


def _local_now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _normalize_business_name(value: str) -> str:
    """Normalize business name for exact comparison: collapse whitespace, lowercase,
    and ignore trailing period punctuation (e.g. 'Inc.' vs 'Inc') without removing
    any words or legal suffixes.
    """
    return normalize_text(value).rstrip(".")


def classify_attachment(file_type: str, filename_info: str) -> str:
    """Classify an attachment row as 'loss_run', 'excluded', or 'unclear'.

    Prefers portal File Type / Category. Normalizes ordinary variations like
    'Loss Run', 'Loss Runs', and 'LossRun'. Never silently classifies unclear rows.
    """
    type_norm = normalize_text(file_type)
    type_compact = re.sub(r"[\s_\-]+", "", type_norm)

    if type_compact:
        if "lossrun" in type_compact:
            return "loss_run"
        if type_norm in KNOWN_NON_LOSS_RUN_TYPES or any(
            k in type_norm for k in ("acord", "supplemental", "application", "proposal", "wage")
        ):
            return "excluded"
        # Explicit non-loss-run category present in portal
        return "excluded"

    # File Type unavailable: only use documented filename rule if clearly loss-run
    name_norm = normalize_text(filename_info)
    name_compact = re.sub(r"[\s_\-]+", "", name_norm)
    if "lossrun" in name_compact:
        return "loss_run"
    if any(k in name_norm for k in ("acord", "supplemental", "application", "proposal", "questionnaire")):
        return "excluded"
    return "unclear"


@dataclass
class _DiscoveredAttachment:
    attachment_id: str
    original_filename: str
    file_type: str
    page_number: int
    row_index_on_page: int
    classification: str  # "loss_run" | "unclear"


@dataclass
class BatchRunSummary:
    run_id: str
    bot_id: str
    account_profile: str
    workbook_path: str
    worksheet: str
    download_root: str
    report_path: str
    checkpoint_path: str
    backup_path: str | None
    total_rows: int
    results: list[ProspectBatchResult]
    pending_source_update_rows: list[int]
    stopped_early_reason: str | None = None


def _checkpoint_file(run_id: str, runs_dir: Path | None = None) -> Path:
    base = runs_dir or RUNS_DIR
    return base / "iq_acord" / run_id / "batch_checkpoint.json"


def _save_batch_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_batch_checkpoint(run_id: str, runs_dir: Path | None = None) -> tuple[Path, dict[str, Any]]:
    path = _checkpoint_file(run_id, runs_dir=runs_dir)
    if not path.exists():
        raise FileNotFoundError(f"Batch checkpoint not found for run_id '{run_id}': {path}")
    return path, json.loads(path.read_text(encoding="utf-8"))


def _is_authenticated(page: Page) -> bool:
    try:
        qm = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
        return qm.count() > 0 and qm.is_visible()
    except Exception:
        return False


def _ensure_authenticated_session(
    page: Page,
    browser_manager: BrowserManager,
    credentials: ResolvedCredentials,
    portal_url: str,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
    otp_timeout_ms: int,
    log: Callable[[str], None],
    on_otp_wait: Callable[[Page], None] | None = None,
) -> None:
    """Ensure the live browser is authenticated on IQ, handling manual OTP if needed."""
    if _is_authenticated(page):
        return

    browser_manager.assert_url_allowed(portal_url)
    log(f"[running] Opening IQ portal for authentication: {portal_url}")
    page.goto(portal_url, wait_until="domcontentloaded", timeout=navigation_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    if _is_authenticated(page):
        log("[running] Existing authenticated IQ session detected.")
        return

    username_input = find_first_visible(
        page, USERNAME_INPUT_SELECTORS, element_timeout_ms, "login username/email input"
    )
    password_input = find_first_visible(
        page, PASSWORD_INPUT_SELECTORS, element_timeout_ms, "login password input"
    )
    username_input.fill(credentials.username, timeout=element_timeout_ms)
    password_input.fill(credentials.password, timeout=element_timeout_ms)

    login_btn = page.get_by_role("button", name=LOGIN_BUTTON_NAME_RE).first
    if login_btn.count() == 0:
        login_btn = page.locator("button[type='submit'], input[type='submit']").first
    login_btn.wait_for(state="visible", timeout=element_timeout_ms)
    login_btn.click(timeout=element_timeout_ms)

    if _is_authenticated(page):
        log("[running] Authenticated IQ dashboard detected.")
        return

    log(
        "[waiting_for_otp] Credentials submitted. Please check Outlook for your OTP and complete "
        f"verification manually in the open browser window. Waiting up to {otp_timeout_ms // 1000} seconds..."
    )
    if on_otp_wait is not None:
        on_otp_wait(page)

    auth_indicator = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
    auth_indicator.wait_for(state="visible", timeout=otp_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)
    log("[running] Authenticated IQ dashboard detected.")


def _ensure_quote_management_ready(
    page: Page,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
) -> None:
    """Navigate to Quote Management -> Prospects tab and verify Global Search is ready."""
    sidebar = page.locator(SIDEBAR_CONTAINERS)
    if sidebar.count() > 0:
        qm_item = sidebar.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
        if qm_item.count() == 0:
            qm_item = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
    else:
        qm_item = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first

    qm_item.wait_for(state="visible", timeout=element_timeout_ms)
    qm_item.click(timeout=element_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    page.get_by_text(SUBMISSION_LISTS_TEXT_RE).first.wait_for(
        state="visible", timeout=navigation_timeout_ms
    )

    prospects_tab = page.get_by_role("tab", name=PROSPECTS_TAB_TEXT_RE).first
    if prospects_tab.count() == 0:
        prospects_tab = page.get_by_text(PROSPECTS_TAB_TEXT_RE).first
    prospects_tab.wait_for(state="visible", timeout=element_timeout_ms)

    if prospects_tab.get_attribute("aria-selected") != "true":
        prospects_tab.click(timeout=element_timeout_ms)
        wait_for_loaders_to_clear(page, navigation_timeout_ms)

    find_first_visible(
        page, GLOBAL_SEARCH_SELECTORS, navigation_timeout_ms, "table Global Search input"
    )


def _search_prospect_rows(
    page: Page,
    row_input: ProspectInputRow,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
) -> tuple[str, Locator | None, Locator | None, str, str]:
    """Clear Global Search, search prospect, and classify match.

    Returns (outcome, table_locator, matched_row_locator, matched_portal_name, detail_or_id).
    outcome is one of: 'matched', 'not_found', 'needs_review'.
    """
    search_input = find_first_visible(
        page, GLOBAL_SEARCH_SELECTORS, element_timeout_ms, "table Global Search input"
    )
    search_input.click(timeout=element_timeout_ms)
    search_input.fill("", timeout=element_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    search_input.fill(row_input.prospect_name, timeout=element_timeout_ms)
    # Give debounced client/server table filters a moment to start and settle
    page.wait_for_timeout(400)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    table = page.locator("table").first
    table.wait_for(state="visible", timeout=navigation_timeout_ms)

    expected_norm = _normalize_business_name(row_input.prospect_name)
    business_col_idx = find_column_index(table, ["name of business", "business name", "prospect name"])
    id_col_idx = find_column_index(table, ["prospect id", "quote id", "submission id", "id"])

    # Brief condition-based wait for at least one matching row if portal filters asynchronously
    matching_text_re = re.compile(
        r"\s+".join(re.escape(part) for part in row_input.prospect_name.split()),
        re.I,
    )
    try:
        table.locator("tbody tr").filter(has_text=matching_text_re).first.wait_for(
            state="visible", timeout=min(5_000, navigation_timeout_ms)
        )
    except Exception:
        pass
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    # Scan table rows with bounded retry if the table is still mid-filter (shrinking/re-rendering)
    exact_matches: list[tuple[Locator, str, str, str]] = []
    partial_matches: list[str] = []

    for scan_attempt in range(3):
        exact_matches = []
        partial_matches = []
        rows = table.locator("tbody tr")
        row_count = rows.count()
        stale_mid_scan = False

        for idx in range(row_count):
            if idx >= rows.count():
                stale_mid_scan = True
                break
            tr = rows.nth(idx)
            try:
                if not tr.is_visible():
                    continue
                cell_texts = [t.strip() for t in tr.locator("td").all_inner_texts()]
            except Exception:
                stale_mid_scan = True
                break

            if not cell_texts:
                continue

            row_id_val = ""
            if id_col_idx is not None and len(cell_texts) > id_col_idx:
                row_id_val = cell_texts[id_col_idx]
            if not row_id_val:
                for attr in ("data-prospect-id", "data-quote-id", "data-id"):
                    try:
                        val = tr.get_attribute(attr, timeout=1_000)
                    except Exception:
                        val = None
                    if val and val.strip():
                        row_id_val = val.strip()
                        break

            summary = " | ".join(c for c in cell_texts if c)

            if business_col_idx is not None and len(cell_texts) > business_col_idx:
                cell_text = cell_texts[business_col_idx]
                cell_norm = _normalize_business_name(cell_text)
                if cell_norm == expected_norm:
                    exact_matches.append((tr, cell_text, row_id_val, summary))
                elif expected_norm in cell_norm or (cell_norm and cell_norm in expected_norm):
                    partial_matches.append(cell_text)
            else:
                for cell_text in cell_texts:
                    if _normalize_business_name(cell_text) == expected_norm:
                        exact_matches.append((tr, cell_text, row_id_val, summary))
                        break

        if not stale_mid_scan:
            break
        page.wait_for_timeout(300)
        wait_for_loaders_to_clear(page, navigation_timeout_ms)

    # Apply explicit Prospect ID / Quote ID disambiguation if supplied in Excel
    wanted_id = row_input.quote_id or row_input.prospect_id
    if len(exact_matches) > 1 and wanted_id:
        wanted_norm = normalize_text(wanted_id)
        id_filtered = [
            m
            for m in exact_matches
            if normalize_text(m[2]) == wanted_norm or wanted_norm in normalize_text(m[3])
        ]
        if len(id_filtered) == 1:
            tr, portal_name, portal_id, _ = id_filtered[0]
            return "matched", table, tr, portal_name, portal_id or wanted_id

    if len(exact_matches) == 1:
        tr, portal_name, portal_id, _ = exact_matches[0]
        return "matched", table, tr, portal_name, portal_id

    if len(exact_matches) > 1:
        reasons = "; ".join(m[3] for m in exact_matches[:5])
        return (
            "needs_review",
            None,
            None,
            "",
            f"Multiple portal records matched '{row_input.prospect_name}': {reasons}",
        )

    if partial_matches:
        return (
            "needs_review",
            None,
            None,
            "",
            f"No exact match for '{row_input.prospect_name}'; similar portal name(s) found: "
            f"{', '.join(partial_matches[:5])}",
        )

    return "not_found", None, None, "", f"No portal record found for '{row_input.prospect_name}'."


def _open_prospect_and_upload_files(
    page: Page,
    table: Locator,
    prospect_row: Locator,
    expected_name: str,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
) -> None:
    """Click row-scoped Edit icon, verify Prospect Name heading, and open step 3 Upload Files."""
    edit_col_idx = find_column_index(table, ["edit"])
    scope: Locator = prospect_row
    selectors = list(EDIT_ICON_SELECTORS)
    if edit_col_idx is not None:
        cells = prospect_row.locator("td")
        if cells.count() > edit_col_idx:
            scope = cells.nth(edit_col_idx)
            selectors.extend(
                [
                    "button:has(svg)",
                    "a:has(svg)",
                    "button:has(mat-icon)",
                    "a:has(mat-icon)",
                    "img[src*='edit' i]",
                    "img[alt*='edit' i]",
                    "button",
                    "a",
                    "[role='button']",
                    "mat-icon",
                    "svg",
                    "img",
                    "i",
                ]
            )

    edit_control = find_first_visible(
        scope, selectors, element_timeout_ms, "row-scoped Edit (pencil) icon"
    )
    edit_control.click(timeout=element_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    heading_re = re.compile(
        r"Prospect\s+Name\s*:\s*"
        + r"\s+".join(re.escape(part) for part in expected_name.split()),
        re.I,
    )
    page.get_by_text(heading_re).first.wait_for(state="visible", timeout=navigation_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    upload_step = page.get_by_text(UPLOAD_FILES_STEP_RE).first
    upload_step.wait_for(state="visible", timeout=element_timeout_ms)
    upload_step.click(timeout=element_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)

    attachments_heading = page.get_by_text(FILE_ATTACHMENTS_TEXT_RE).first
    attachments_heading.wait_for(state="visible", timeout=navigation_timeout_ms)
    attachments_heading.scroll_into_view_if_needed(timeout=element_timeout_ms)
    wait_for_loaders_to_clear(page, navigation_timeout_ms)


def _find_attachments_table(page: Page, element_timeout_ms: int) -> Locator:
    tables = page.locator("table")
    table_count = tables.count()
    for idx in range(table_count):
        candidate = tables.nth(idx)
        if not candidate.is_visible():
            continue
        thead = candidate.locator("thead")
        header_text = normalize_text(thead.inner_text()) if thead.count() > 0 else ""
        if "file type" in header_text or "file name" in header_text:
            return candidate
    fallback = page.locator("table").last
    fallback.wait_for(state="visible", timeout=element_timeout_ms)
    return fallback


def _extract_row_identity(
    row: Locator,
    cells: Locator,
    file_type: str,
    filename_info: str,
    download_col_idx: int | None,
    created_date_idx: int | None,
    desc_idx: int | None,
    page_num: int,
    row_idx: int,
) -> str:
    """Build a stable attachment identity independent of just the filename."""
    for attr in ("data-attachment-id", "data-file-id", "data-document-id", "data-id"):
        val = row.get_attribute(attr)
        if val and val.strip():
            return val.strip()

    if download_col_idx is not None and cells.count() > download_col_idx:
        dl_cell = cells.nth(download_col_idx)
        link = dl_cell.locator("a[href]").first
        if link.count() > 0:
            href = (link.get_attribute("href") or "").strip()
            if href and href != "#":
                return f"href:{href}"
        for attr in ("data-attachment-id", "data-file-id", "data-id"):
            el = dl_cell.locator(f"[{attr}]").first
            if el.count() > 0:
                val = (el.get_attribute(attr) or "").strip()
                if val:
                    return val

    created = (
        cells.nth(created_date_idx).inner_text().strip()
        if created_date_idx is not None and cells.count() > created_date_idx
        else ""
    )
    desc = (
        cells.nth(desc_idx).inner_text().strip()
        if desc_idx is not None and cells.count() > desc_idx
        else ""
    )
    return f"p{page_num}:r{row_idx}|{file_type}|{filename_info}|{created}|{desc}"


def _find_enabled_next_page_button(page: Page) -> Locator | None:
    combined = ", ".join(NEXT_PAGE_SELECTORS)
    loc = page.locator(combined)
    count = loc.count()
    for idx in range(count):
        item = loc.nth(idx)
        try:
            if not item.is_visible():
                continue
            if item.is_disabled():
                continue
            aria_disabled = (item.get_attribute("aria-disabled") or "").lower()
            if aria_disabled == "true":
                continue
            return item
        except Exception:
            continue
    return None


def _go_to_attachments_page(
    page: Page,
    target_page_num: int,
    current_page_num: int,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
) -> int:
    """Navigate paginated attachment table to target_page_num (1-based)."""
    if target_page_num == current_page_num:
        return current_page_num

    # Reset to page 1 if moving backwards
    if target_page_num < current_page_num:
        combined_first = ", ".join(FIRST_PAGE_SELECTORS)
        first_btn = page.locator(combined_first).first
        if first_btn.count() > 0 and first_btn.is_visible() and not first_btn.is_disabled():
            first_btn.click(timeout=element_timeout_ms)
            wait_for_loaders_to_clear(page, navigation_timeout_ms)
            current_page_num = 1
        else:
            # Click page "1" button if present
            p1 = page.locator("button:has-text('1'), a:has-text('1')").first
            if p1.count() > 0 and p1.is_visible():
                p1.click(timeout=element_timeout_ms)
                wait_for_loaders_to_clear(page, navigation_timeout_ms)
                current_page_num = 1

    while current_page_num < target_page_num:
        nxt = _find_enabled_next_page_button(page)
        if nxt is None:
            break
        nxt.click(timeout=element_timeout_ms)
        wait_for_loaders_to_clear(page, navigation_timeout_ms)
        current_page_num += 1

    return current_page_num


def _enumerate_all_attachments(
    page: Page,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
    max_pages: int = 50,
) -> tuple[list[_DiscoveredAttachment], list[_DiscoveredAttachment], int]:
    """Visit all pages of the File Attachments table and collect distinct loss-run and unclear rows.

    Returns (loss_runs, unclear_rows, last_page_visited).
    """
    loss_runs: list[_DiscoveredAttachment] = []
    unclear_rows: list[_DiscoveredAttachment] = []
    seen_ids: set[str] = set()
    page_num = 1

    while page_num <= max_pages:
        table = _find_attachments_table(page, element_timeout_ms)
        table.scroll_into_view_if_needed(timeout=element_timeout_ms)

        file_type_idx = find_column_index(table, ["file type", "type"])
        file_name_idx = find_column_index(table, ["file name", "filename", "name"])
        download_col_idx = find_column_index(table, ["download"])
        created_date_idx = find_column_index(table, ["created date", "date"])
        desc_idx = find_column_index(table, ["description"])

        rows = table.locator("tbody tr")
        row_count = rows.count()
        page_sig_before: list[str] = []

        for r_idx in range(row_count):
            row = rows.nth(r_idx)
            if not row.is_visible():
                continue
            cells = row.locator("td")
            if cells.count() == 0:
                continue

            file_type_text = (
                cells.nth(file_type_idx).inner_text().strip()
                if file_type_idx is not None and cells.count() > file_type_idx
                else ""
            )
            if file_name_idx is not None and cells.count() > file_name_idx:
                fn_cell = cells.nth(file_name_idx)
                file_name_info = ""
                for attr in ("data-filename", "title", "data-original-title", "aria-label"):
                    val = (fn_cell.get_attribute(attr) or "").strip()
                    if val:
                        file_name_info = val
                        break
                if not file_name_info:
                    titled = fn_cell.locator("[title]").first
                    if titled.count() > 0:
                        file_name_info = (titled.get_attribute("title") or "").strip()
                if not file_name_info:
                    file_name_info = fn_cell.inner_text().strip()
            else:
                file_name_info = row.inner_text().strip()
            att_id = _extract_row_identity(
                row,
                cells,
                file_type_text,
                file_name_info,
                download_col_idx,
                created_date_idx,
                desc_idx,
                page_num,
                r_idx,
            )
            page_sig_before.append(att_id)

            if att_id in seen_ids:
                continue
            seen_ids.add(att_id)

            cls = classify_attachment(file_type_text, file_name_info)
            item = _DiscoveredAttachment(
                attachment_id=att_id,
                original_filename=file_name_info,
                file_type=file_type_text,
                page_number=page_num,
                row_index_on_page=r_idx,
                classification=cls,
            )
            if cls == "loss_run":
                loss_runs.append(item)
            elif cls == "unclear":
                unclear_rows.append(item)

        nxt = _find_enabled_next_page_button(page)
        if nxt is None:
            break

        nxt.click(timeout=element_timeout_ms)
        wait_for_loaders_to_clear(page, navigation_timeout_ms)

        # Guard against infinite pagination loop if Next didn't actually change rows
        table_after = _find_attachments_table(page, element_timeout_ms)
        rows_after = table_after.locator("tbody tr")
        after_texts = [
            rows_after.nth(i).inner_text().strip()
            for i in range(rows_after.count())
            if rows_after.nth(i).is_visible()
        ]
        if page_num > 1 and not after_texts:
            break
        page_num += 1

    return loss_runs, unclear_rows, page_num


def _locate_download_control_for_row(
    table: Locator,
    row: Locator,
    element_timeout_ms: int,
) -> Locator:
    download_col_idx = find_column_index(table, ["download"])
    download_scope: Locator = row
    dl_selectors = list(DOWNLOAD_ICON_SELECTORS)
    if download_col_idx is not None:
        cells = row.locator("td")
        if cells.count() > download_col_idx:
            download_scope = cells.nth(download_col_idx)
            dl_selectors.extend(
                [
                    "button:has(svg)",
                    "a:has(svg)",
                    "button:has(mat-icon)",
                    "a:has(mat-icon)",
                    "img[src*='download' i]",
                    "img[alt*='download' i]",
                    "button",
                    "a",
                    "[role='button']",
                    "mat-icon",
                    "svg",
                    "img",
                    "i",
                ]
            )
    return find_first_visible(
        download_scope, dl_selectors, element_timeout_ms, "row-scoped Download (cloud) icon"
    )


def _download_single_attachment(
    page: Page,
    att: _DiscoveredAttachment,
    prospect_folder: Path,
    *,
    force_id_suffix: bool,
    element_timeout_ms: int,
    navigation_timeout_ms: int,
    max_retries: int = 2,
) -> tuple[str, Path, Path, int]:
    """Download one attachment to a temp file, verify, and atomically finalize it.

    Returns (suggested_filename, file_folder, final_file_path, size_bytes).
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 2):
        temp_path = prospect_folder.parent / f".tmp_dl_{uuid.uuid4().hex}.part"
        try:
            table = _find_attachments_table(page, element_timeout_ms)
            rows = table.locator("tbody tr")
            target_row = rows.nth(att.row_index_on_page)
            target_row.scroll_into_view_if_needed(timeout=element_timeout_ms)

            dl_btn = _locate_download_control_for_row(table, target_row, element_timeout_ms)
            with page.expect_download(timeout=navigation_timeout_ms) as dl_info:
                dl_btn.click(timeout=element_timeout_ms)

            download: Download = dl_info.value
            suggested_filename = (download.suggested_filename or "").strip()
            if not suggested_filename:
                raise ActionExecutionError("Download completed without a suggested filename.")

            temp_path.parent.mkdir(parents=True, exist_ok=True)
            download.save_as(str(temp_path))

            failure_reason = download.failure()
            if failure_reason:
                raise ActionExecutionError(f"Browser reported download failure: {failure_reason}")

            file_folder, final_path = build_batch_attachment_path(
                prospect_folder,
                suggested_filename,
                attachment_id=att.attachment_id,
                force_id_suffix=force_id_suffix,
            )
            size_bytes = finalize_verified_download(temp_path, final_path)
            wait_for_loaders_to_clear(page, navigation_timeout_ms)
            return suggested_filename, file_folder, final_path, size_bytes

        except Exception as exc:
            last_exc = exc
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except Exception:
                pass
            if attempt <= max_retries:
                wait_for_loaders_to_clear(page, navigation_timeout_ms)
                continue

    assert last_exc is not None
    raise last_exc


def run_iq_batch(
    *,
    workbook_path: Path | None = None,
    input_dir: Path | None = None,
    sheet_name: str | None = None,
    prospect_column: str = DEFAULT_PROSPECT_COLUMN,
    download_root: Path | None = None,
    report_dir: Path | None = None,
    profile_id: str | None = None,
    resume_run_id: str | None = None,
    headless_override: bool | None = None,
    max_download_retries: int = 2,
    bots_dir: Path | None = None,
    profiles_dir: Path | None = None,
    env_path: Path | None = None,
    env_override: dict[str, str] | None = None,
    runs_dir: Path | None = None,
    log: Callable[[str], None] = print,
    on_otp_wait: Callable[[Page], None] | None = None,
    on_after_attachment: Callable[[int, AttachmentRecord], None] | None = None,
) -> BatchRunSummary:
    """Execute or resume an Excel batch loss-run download run for iq_acord."""
    bot = load_bot("iq_acord", bots_dir=bots_dir)

    # Load prior checkpoint if resuming
    prior_ckpt: dict[str, Any] | None = None
    if resume_run_id:
        ckpt_path, prior_ckpt = _load_batch_checkpoint(resume_run_id, runs_dir=runs_dir)
        selected_profile = profile_id or prior_ckpt["account_profile"]
        if selected_profile != prior_ckpt["account_profile"]:
            raise ExcelBatchConfigError(
                f"Run '{resume_run_id}' is bound to profile '{prior_ckpt['account_profile']}', "
                f"not '{selected_profile}'. Refusing to mix credentials."
            )
        resolved_workbook = Path(prior_ckpt["workbook_path"]).resolve()
        selected_sheet = prior_ckpt["worksheet"]
        prospect_column = prior_ckpt["prospect_column"]
        resolved_download_root = Path(prior_ckpt["download_root"]).resolve()
        report_path = Path(prior_ckpt["report_path"]).resolve()
        resolved_report_dir = report_path.parent
        run_id = resume_run_id
    else:
        selected_profile = profile_id or bot.account_profile
        resolved_workbook = select_input_workbook(
            workbook_path=workbook_path,
            input_dir=input_dir or DEFAULT_BATCH_INPUT_DIR,
        )
        resolved_download_root = (download_root or DEFAULT_BATCH_DOWNLOAD_ROOT).expanduser().resolve()
        resolved_report_dir = (report_dir or DEFAULT_BATCH_REPORT_DIR).expanduser().resolve()
        run_id = f"iq_acord_batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        report_path = build_report_path(resolved_report_dir, run_id)
        ckpt_path = _checkpoint_file(run_id, runs_dir=runs_dir)
        selected_sheet = sheet_name

    # Validate output dirs and workbook BEFORE opening browser
    validate_output_directories(resolved_download_root, resolved_report_dir)
    actual_sheet, _header_row, prospect_rows = load_prospect_rows(
        resolved_workbook,
        sheet_name=selected_sheet,
        prospect_column=prospect_column,
    )
    if not prospect_rows:
        raise ExcelBatchConfigError(
            f"Worksheet '{actual_sheet}' in {resolved_workbook.name} contains no nonblank prospect rows."
        )

    input_fingerprint = compute_input_fingerprint(prospect_rows)
    if prior_ckpt is not None and prior_ckpt.get("input_fingerprint") != input_fingerprint:
        raise ExcelBatchConfigError(
            f"Source workbook prospect input rows changed since run '{run_id}' started. "
            "Refusing to apply resumed results to modified input rows; start a fresh run or restore the original input rows."
        )

    credentials = resolve_account_profile(
        selected_profile,
        bot_id="iq_acord",
        profiles_dir=profiles_dir,
        env_path=env_path,
        env_override=env_override,
    )
    portal_url = credentials.portal_url or bot.website

    ensure_runtime_dirs("iq_acord", run_id)
    updater = SourceWorkbookUpdater(
        workbook_path=resolved_workbook,
        sheet_name=actual_sheet,
        prospect_column=prospect_column,
        backup_dir=resolved_report_dir / "backups",
    )
    if prior_ckpt and prior_ckpt.get("backup_path"):
        updater.backup_path = Path(prior_ckpt["backup_path"])

    # Hydrate prior results by source_row
    results_by_row: dict[int, ProspectBatchResult] = {}
    if prior_ckpt:
        for raw_res in prior_ckpt.get("results", []):
            parsed = ProspectBatchResult.from_dict(raw_res)
            results_by_row[parsed.source_row] = parsed

    # Track prospect folder collisions (sanitized folder name -> verified prospect key)
    folder_owners: dict[str, str] = dict(prior_ckpt.get("folder_owners", {}) if prior_ckpt else {})
    # Track completed verified prospects for duplicate input row deduplication
    verified_prospect_results: dict[str, ProspectBatchResult] = {}
    for res in results_by_row.values():
        if res.status in {BATCH_STATUS_COMPLETED, BATCH_STATUS_NO_LOSS_RUNS} and res.matched_portal_name:
            dedup_key = f"{normalize_text(res.matched_portal_name)}|{normalize_text(res.portal_id)}"
            verified_prospect_results[dedup_key] = res

    def persist_durable_state() -> None:
        all_results = [results_by_row[k] for k in sorted(results_by_row.keys())]
        payload = {
            "run_id": run_id,
            "bot_id": "iq_acord",
            "account_profile": credentials.profile_id,
            "workbook_path": str(resolved_workbook),
            "worksheet": actual_sheet,
            "prospect_column": prospect_column,
            "download_root": str(resolved_download_root),
            "report_path": str(report_path),
            "backup_path": str(updater.backup_path) if updater.backup_path else None,
            "input_fingerprint": input_fingerprint,
            "folder_owners": folder_owners,
            "results": [r.to_dict() for r in all_results],
            "updated_at": _local_now_iso(),
        }
        _save_batch_checkpoint(ckpt_path, payload)
        write_results_report(report_path, all_results)

    headless = bot.headless if headless_override is None else headless_override
    browser_manager = BrowserManager(
        headless=headless,
        element_timeout_ms=bot.timeouts.element_timeout_ms,
        navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
        allowed_domains=bot.allowed_domains,
    )

    stopped_early_reason: str | None = None
    log(
        f"[running] Starting IQ batch '{run_id}': {len(prospect_rows)} prospect row(s) from "
        f"'{resolved_workbook.name}' [{actual_sheet}]"
    )

    try:
        page = browser_manager.start()
        _ensure_authenticated_session(
            page,
            browser_manager,
            credentials,
            portal_url,
            bot.timeouts.element_timeout_ms,
            bot.timeouts.navigation_timeout_ms,
            bot.timeouts.otp_timeout_ms,
            log,
            on_otp_wait=on_otp_wait,
        )

        consecutive_nav_failures = 0

        for idx, row_input in enumerate(prospect_rows, start=1):
            existing_res = results_by_row.get(row_input.row_number)

            # Skip already completed terminal rows on resume (after verifying files still exist)
            if existing_res is not None and existing_res.status in {
                BATCH_STATUS_COMPLETED,
                BATCH_STATUS_NO_LOSS_RUNS,
                BATCH_STATUS_NOT_FOUND,
                BATCH_STATUS_NEEDS_REVIEW,
            }:
                all_files_intact = True
                if existing_res.status == BATCH_STATUS_COMPLETED:
                    for att in existing_res.attachments:
                        if att.file_status in {"Verified", "Reused"}:
                            try:
                                validate_saved_file(Path(att.saved_file_path))
                            except Exception:
                                all_files_intact = False
                                break
                if all_files_intact:
                    log(
                        f"[running] [{idx}/{len(prospect_rows)}] Row {row_input.row_number} "
                        f"'{row_input.prospect_name}': already {existing_res.status}; skipping."
                    )
                    continue

            # Formula error in Excel cell: report explicitly without guessing
            if row_input.formula_error:
                res = ProspectBatchResult(
                    source_workbook=str(resolved_workbook),
                    worksheet=actual_sheet,
                    source_row=row_input.row_number,
                    requested_prospect_name=row_input.prospect_name,
                    status=BATCH_STATUS_NEEDS_REVIEW,
                    available_count=None,
                    downloaded_count=0,
                    failed_count=None,
                    result_excel_path=str(report_path),
                    error_remarks=row_input.formula_error,
                    processed_at=_local_now_iso(),
                    run_id=run_id,
                )
                results_by_row[row_input.row_number] = res
                res.source_update_status = updater.update_rows(
                    [(row_input.row_number, row_input.prospect_name, res)]
                )
                persist_durable_state()
                continue

            # Duplicate input row deduplication (same normalized name & compatible ID)
            wanted_id = row_input.quote_id or row_input.prospect_id or ""
            dup_match: ProspectBatchResult | None = None
            for prev_res in verified_prospect_results.values():
                if normalize_text(prev_res.matched_portal_name) == normalize_text(
                    row_input.prospect_name
                ):
                    if not wanted_id or normalize_text(prev_res.portal_id) == normalize_text(wanted_id):
                        dup_match = prev_res
                        break

            if dup_match is not None:
                log(
                    f"[running] [{idx}/{len(prospect_rows)}] Row {row_input.row_number} "
                    f"'{row_input.prospect_name}': reusing verified result from row {dup_match.source_row}."
                )
                cloned_atts = [
                    AttachmentRecord(
                        source_row=row_input.row_number,
                        requested_prospect_name=row_input.prospect_name,
                        matched_portal_name=a.matched_portal_name,
                        attachment_id=a.attachment_id,
                        original_filename=a.original_filename,
                        file_type=a.file_type,
                        file_folder_path=a.file_folder_path,
                        saved_file_path=a.saved_file_path,
                        verified_size_bytes=a.verified_size_bytes,
                        file_status="Reused" if a.file_status in {"Verified", "Reused"} else a.file_status,
                        error=a.error,
                        completed_at=a.completed_at,
                    )
                    for a in dup_match.attachments
                ]
                res = ProspectBatchResult(
                    source_workbook=str(resolved_workbook),
                    worksheet=actual_sheet,
                    source_row=row_input.row_number,
                    requested_prospect_name=row_input.prospect_name,
                    matched_portal_name=dup_match.matched_portal_name,
                    portal_id=dup_match.portal_id,
                    status=dup_match.status,
                    available_count=dup_match.available_count,
                    downloaded_count=dup_match.downloaded_count,
                    failed_count=dup_match.failed_count,
                    saved_folder_path=dup_match.saved_folder_path,
                    result_excel_path=str(report_path),
                    error_remarks=f"Duplicate prospect row; reused verified result from row {dup_match.source_row}.",
                    processed_at=_local_now_iso(),
                    run_id=run_id,
                    attachments=cloned_atts,
                )
                results_by_row[row_input.row_number] = res
                res.source_update_status = updater.update_rows(
                    [(row_input.row_number, row_input.prospect_name, res)]
                )
                persist_durable_state()
                continue

            log(
                f"[running] [{idx}/{len(prospect_rows)}] Row {row_input.row_number}: "
                f"Processing '{row_input.prospect_name}'..."
            )

            # Ensure authenticated Quote Management state before each prospect
            nav_ok = False
            for nav_try in range(3):
                try:
                    if not _is_authenticated(page):
                        log("[running] Session expired; reauthenticating...")
                        _ensure_authenticated_session(
                            page,
                            browser_manager,
                            credentials,
                            portal_url,
                            bot.timeouts.element_timeout_ms,
                            bot.timeouts.navigation_timeout_ms,
                            bot.timeouts.otp_timeout_ms,
                            log,
                            on_otp_wait=on_otp_wait,
                        )
                    _ensure_quote_management_ready(
                        page,
                        bot.timeouts.element_timeout_ms,
                        bot.timeouts.navigation_timeout_ms,
                    )
                    nav_ok = True
                    consecutive_nav_failures = 0
                    break
                except Exception as nav_exc:
                    if nav_try == 2:
                        consecutive_nav_failures += 1
                        stopped_early_reason = sanitize_error_text(
                            f"Could not restore authenticated Quote Management state: {nav_exc}",
                            credentials,
                        )
                        log(f"[failed] {stopped_early_reason}")
            if not nav_ok:
                persist_durable_state()
                break

            try:
                outcome, table_loc, row_loc, matched_name, detail_or_id = _search_prospect_rows(
                    page,
                    row_input,
                    bot.timeouts.element_timeout_ms,
                    bot.timeouts.navigation_timeout_ms,
                )

                if outcome == "not_found":
                    res = ProspectBatchResult(
                        source_workbook=str(resolved_workbook),
                        worksheet=actual_sheet,
                        source_row=row_input.row_number,
                        requested_prospect_name=row_input.prospect_name,
                        status=BATCH_STATUS_NOT_FOUND,
                        available_count=None,
                        downloaded_count=0,
                        failed_count=None,
                        result_excel_path=str(report_path),
                        error_remarks=detail_or_id,
                        processed_at=_local_now_iso(),
                        run_id=run_id,
                    )
                    results_by_row[row_input.row_number] = res
                    res.source_update_status = updater.update_rows(
                        [(row_input.row_number, row_input.prospect_name, res)]
                    )
                    persist_durable_state()
                    log(
                        f"[running] [{idx}/{len(prospect_rows)}] Row {row_input.row_number} "
                        f"'{row_input.prospect_name}': Not Found - {detail_or_id}"
                    )
                    continue

                if outcome == "needs_review":
                    res = ProspectBatchResult(
                        source_workbook=str(resolved_workbook),
                        worksheet=actual_sheet,
                        source_row=row_input.row_number,
                        requested_prospect_name=row_input.prospect_name,
                        status=BATCH_STATUS_NEEDS_REVIEW,
                        available_count=None,
                        downloaded_count=0,
                        failed_count=None,
                        result_excel_path=str(report_path),
                        error_remarks=detail_or_id,
                        processed_at=_local_now_iso(),
                        run_id=run_id,
                    )
                    results_by_row[row_input.row_number] = res
                    res.source_update_status = updater.update_rows(
                        [(row_input.row_number, row_input.prospect_name, res)]
                    )
                    persist_durable_state()
                    log(
                        f"[running] [{idx}/{len(prospect_rows)}] Row {row_input.row_number} "
                        f"'{row_input.prospect_name}': Needs Review - {detail_or_id}"
                    )
                    continue

                assert table_loc is not None and row_loc is not None
                portal_id = detail_or_id

                _open_prospect_and_upload_files(
                    page,
                    table_loc,
                    row_loc,
                    matched_name,
                    bot.timeouts.element_timeout_ms,
                    bot.timeouts.navigation_timeout_ms,
                )

                loss_runs, unclear_rows, current_att_page = _enumerate_all_attachments(
                    page,
                    bot.timeouts.element_timeout_ms,
                    bot.timeouts.navigation_timeout_ms,
                )
                listing_complete = True

                # Build prospect folder with collision check across distinct prospects
                prospect_identity = f"{normalize_text(matched_name)}|{normalize_text(portal_id)}"
                base_folder_name = sanitize_windows_component(matched_name, fallback="prospect")
                owner = folder_owners.get(base_folder_name)
                if owner is not None and owner != prospect_identity:
                    prospect_folder = build_prospect_folder_path(
                        resolved_download_root,
                        matched_name,
                        collision_id=portal_id or f"row{row_input.row_number}",
                    )
                else:
                    folder_owners[base_folder_name] = prospect_identity
                    prospect_folder = build_prospect_folder_path(
                        resolved_download_root, matched_name
                    )

                # Hydrate any previously verified attachments for this row on resume
                prior_att_map: dict[str, AttachmentRecord] = {}
                if existing_res is not None:
                    for pa in existing_res.attachments:
                        prior_att_map[pa.attachment_id] = pa

                # Detect duplicate filenames among discovered loss runs
                filename_counts: dict[str, int] = {}
                for lr in loss_runs:
                    norm_fn = normalize_text(lr.original_filename)
                    filename_counts[norm_fn] = filename_counts.get(norm_fn, 0) + 1

                # Initialize working result record so every verified file is durably saved
                working_res = ProspectBatchResult(
                    source_workbook=str(resolved_workbook),
                    worksheet=actual_sheet,
                    source_row=row_input.row_number,
                    requested_prospect_name=row_input.prospect_name,
                    matched_portal_name=matched_name,
                    portal_id=portal_id,
                    status=BATCH_STATUS_PARTIAL,
                    available_count=len(loss_runs),
                    downloaded_count=0,
                    failed_count=0,
                    saved_folder_path=str(prospect_folder) if loss_runs else "",
                    result_excel_path=str(report_path),
                    run_id=run_id,
                    attachments=[],
                )
                results_by_row[row_input.row_number] = working_res

                # Map of attachment_id -> AttachmentRecord for clean updates
                att_records: list[AttachmentRecord] = []

                for lr in loss_runs:
                    prior_rec = prior_att_map.get(lr.attachment_id)
                    force_suffix = filename_counts.get(normalize_text(lr.original_filename), 0) > 1

                    # 1. Check checkpointed verified file
                    if prior_rec is not None and prior_rec.file_status in {"Verified", "Reused"}:
                        try:
                            validate_saved_file(Path(prior_rec.saved_file_path))
                            reused = AttachmentRecord(
                                source_row=row_input.row_number,
                                requested_prospect_name=row_input.prospect_name,
                                matched_portal_name=matched_name,
                                attachment_id=lr.attachment_id,
                                original_filename=prior_rec.original_filename,
                                file_type=lr.file_type,
                                file_folder_path=prior_rec.file_folder_path,
                                saved_file_path=prior_rec.saved_file_path,
                                verified_size_bytes=Path(prior_rec.saved_file_path).stat().st_size,
                                file_status="Reused",
                                completed_at=prior_rec.completed_at or _local_now_iso(),
                            )
                            att_records.append(reused)
                            working_res.attachments = list(att_records)
                            persist_durable_state()
                            continue
                        except Exception:
                            pass

                    # 2. Crash reconciliation: check deterministic path on disk if filename is complete
                    if lr.original_filename and "..." not in lr.original_filename:
                        det_folder, det_path = build_batch_attachment_path(
                            prospect_folder,
                            lr.original_filename,
                            attachment_id=lr.attachment_id,
                            force_id_suffix=force_suffix,
                        )
                        if det_path.exists():
                            try:
                                validate_saved_file(det_path)
                                reconciled = AttachmentRecord(
                                    source_row=row_input.row_number,
                                    requested_prospect_name=row_input.prospect_name,
                                    matched_portal_name=matched_name,
                                    attachment_id=lr.attachment_id,
                                    original_filename=lr.original_filename,
                                    file_type=lr.file_type,
                                    file_folder_path=str(det_folder),
                                    saved_file_path=str(det_path),
                                    verified_size_bytes=det_path.stat().st_size,
                                    file_status="Reused",
                                    completed_at=_local_now_iso(),
                                )
                                att_records.append(reconciled)
                                working_res.attachments = list(att_records)
                                persist_durable_state()
                                continue
                            except Exception:
                                pass

                    # 3. Navigate to attachment's page and download
                    current_att_page = _go_to_attachments_page(
                        page,
                        lr.page_number,
                        current_att_page,
                        bot.timeouts.element_timeout_ms,
                        bot.timeouts.navigation_timeout_ms,
                    )

                    try:
                        suggested_fn, file_folder, final_path, size_bytes = _download_single_attachment(
                            page,
                            lr,
                            prospect_folder,
                            force_id_suffix=force_suffix,
                            element_timeout_ms=bot.timeouts.element_timeout_ms,
                            navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
                            max_retries=max_download_retries,
                        )
                        rec = AttachmentRecord(
                            source_row=row_input.row_number,
                            requested_prospect_name=row_input.prospect_name,
                            matched_portal_name=matched_name,
                            attachment_id=lr.attachment_id,
                            original_filename=suggested_fn,
                            file_type=lr.file_type,
                            file_folder_path=str(file_folder),
                            saved_file_path=str(final_path),
                            verified_size_bytes=size_bytes,
                            file_status="Verified",
                            completed_at=_local_now_iso(),
                        )
                    except Exception as dl_exc:
                        rec = AttachmentRecord(
                            source_row=row_input.row_number,
                            requested_prospect_name=row_input.prospect_name,
                            matched_portal_name=matched_name,
                            attachment_id=lr.attachment_id,
                            original_filename=lr.original_filename,
                            file_type=lr.file_type,
                            file_status="Failed",
                            error=sanitize_error_text(str(dl_exc), credentials),
                            completed_at=_local_now_iso(),
                        )

                    att_records.append(rec)
                    working_res.attachments = list(att_records)
                    working_res.downloaded_count = sum(
                        1 for a in att_records if a.file_status in {"Verified", "Reused"}
                    )
                    working_res.failed_count = sum(
                        1 for a in att_records if a.file_status == "Failed"
                    )
                    persist_durable_state()

                    if on_after_attachment is not None:
                        on_after_attachment(row_input.row_number, rec)

                # Add any unclear attachments to the Files sheet for review
                for unc in unclear_rows:
                    att_records.append(
                        AttachmentRecord(
                            source_row=row_input.row_number,
                            requested_prospect_name=row_input.prospect_name,
                            matched_portal_name=matched_name,
                            attachment_id=unc.attachment_id,
                            original_filename=unc.original_filename,
                            file_type=unc.file_type,
                            file_status="Unclear",
                            error="Attachment lacked a clear File Type/Category; requires manual review.",
                            completed_at=_local_now_iso(),
                        )
                    )

                verified_cnt = sum(
                    1 for a in att_records if a.file_status in {"Verified", "Reused"}
                )
                failed_cnt = sum(1 for a in att_records if a.file_status == "Failed")
                avail_cnt = len(loss_runs) if listing_complete else None

                remarks_parts: list[str] = []
                if unclear_rows:
                    status = BATCH_STATUS_NEEDS_REVIEW
                    remarks_parts.append(
                        f"{len(unclear_rows)} attachment(s) could not be classified unambiguously."
                    )
                elif listing_complete and avail_cnt == 0:
                    status = BATCH_STATUS_NO_LOSS_RUNS
                    remarks_parts.append("No loss-run attachments found.")
                elif listing_complete and avail_cnt is not None and verified_cnt == avail_cnt and failed_cnt == 0:
                    status = BATCH_STATUS_COMPLETED
                elif verified_cnt > 0:
                    status = BATCH_STATUS_PARTIAL
                    remarks_parts.append(
                        f"Downloaded {verified_cnt}/{avail_cnt} loss-run attachment(s); {failed_cnt} failed."
                    )
                else:
                    status = BATCH_STATUS_FAILED
                    remarks_parts.append(f"All {failed_cnt} loss-run download(s) failed.")

                working_res.status = status
                working_res.available_count = avail_cnt
                working_res.downloaded_count = verified_cnt
                working_res.failed_count = failed_cnt if listing_complete else None
                working_res.saved_folder_path = str(prospect_folder) if verified_cnt > 0 else ""
                working_res.error_remarks = " ".join(remarks_parts)
                working_res.processed_at = _local_now_iso()
                working_res.attachments = att_records

                if status in {BATCH_STATUS_COMPLETED, BATCH_STATUS_NO_LOSS_RUNS}:
                    verified_prospect_results[prospect_identity] = working_res

                working_res.source_update_status = updater.update_rows(
                    [(row_input.row_number, row_input.prospect_name, working_res)]
                )
                persist_durable_state()
                log(
                    f"[running] [{idx}/{len(prospect_rows)}] Row {row_input.row_number} "
                    f"'{matched_name}': {status} (available={avail_cnt}, downloaded={verified_cnt}, failed={failed_cnt})"
                )

            except Exception as row_exc:
                clean_err = sanitize_error_text(str(row_exc), credentials)
                prev_working = results_by_row.get(row_input.row_number)
                preserved_atts = list(prev_working.attachments) if prev_working else []
                verified_so_far = sum(
                    1 for a in preserved_atts if a.file_status in {"Verified", "Reused"}
                )
                failed_so_far = sum(1 for a in preserved_atts if a.file_status == "Failed")
                res = ProspectBatchResult(
                    source_workbook=str(resolved_workbook),
                    worksheet=actual_sheet,
                    source_row=row_input.row_number,
                    requested_prospect_name=row_input.prospect_name,
                    matched_portal_name=prev_working.matched_portal_name if prev_working else "",
                    portal_id=prev_working.portal_id if prev_working else "",
                    status=BATCH_STATUS_PARTIAL if verified_so_far > 0 else BATCH_STATUS_FAILED,
                    available_count=prev_working.available_count if prev_working else None,
                    downloaded_count=verified_so_far,
                    failed_count=failed_so_far if prev_working and prev_working.available_count is not None else None,
                    saved_folder_path=(
                        prev_working.saved_folder_path
                        if (prev_working and verified_so_far > 0)
                        else ""
                    ),
                    result_excel_path=str(report_path),
                    error_remarks=clean_err,
                    processed_at=_local_now_iso(),
                    run_id=run_id,
                    attachments=preserved_atts,
                )
                results_by_row[row_input.row_number] = res
                res.source_update_status = updater.update_rows(
                    [(row_input.row_number, row_input.prospect_name, res)]
                )
                persist_durable_state()
                log(
                    f"[failed] [{idx}/{len(prospect_rows)}] Row {row_input.row_number} "
                    f"'{row_input.prospect_name}': {clean_err}"
                )

        # Retry any pending source-workbook updates (e.g. if Excel was closed before run finished)
        if updater.pending_row_numbers:
            final_flush = updater.flush_pending_updates()
            if final_flush == "updated":
                for res in results_by_row.values():
                    if res.source_update_status == "pending_lock":
                        res.source_update_status = "updated"
                persist_durable_state()

    finally:
        browser_manager.close()

    all_results = [results_by_row[k] for k in sorted(results_by_row.keys())]
    return BatchRunSummary(
        run_id=run_id,
        bot_id="iq_acord",
        account_profile=credentials.profile_id,
        workbook_path=str(resolved_workbook),
        worksheet=actual_sheet,
        download_root=str(resolved_download_root),
        report_path=str(report_path),
        checkpoint_path=str(ckpt_path),
        backup_path=str(updater.backup_path) if updater.backup_path else None,
        total_rows=len(prospect_rows),
        results=all_results,
        pending_source_update_rows=updater.pending_row_numbers,
        stopped_early_reason=stopped_early_reason,
    )

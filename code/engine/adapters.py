"""Registered site-specific adapters for portal behavior beyond generic actions.

All IQ portal adapters reuse the proven Phase 1 selectors, waits, row scoping,
Supplemental exclusion, and download validation helpers.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from playwright.sync_api import Download, Locator

from .actions import (
    ActionContext,
    ActionExecutionError,
    ActionOutcome,
    NeedsInputError,
    find_column_index,
    find_first_visible,
    normalize_text,
    wait_for_loaders_to_clear,
)
from .adp_notes import (
    adp_export_employee_notes,
    adp_open_employee_notes,
    adp_search_and_select_employee,
    adp_select_all_employees_filter,
    adp_submit_credentials,
)
from .download import build_safe_download_path, validate_saved_file

# Proven Phase 1 IQ selector candidates
USERNAME_INPUT_SELECTORS = [
    "input[type='email']",
    "input[name*='email' i]",
    "input[id*='email' i]",
    "input[name*='user' i]",
    "input[id*='user' i]",
    "input[placeholder*='email' i]",
    "input[placeholder*='user' i]",
]
PASSWORD_INPUT_SELECTORS = [
    "input[type='password']",
    "input[name*='pass' i]",
    "input[id*='pass' i]",
]
LOGIN_BUTTON_NAME_RE = re.compile(r"^\s*(log\s*in|sign\s*in|submit)\s*$", re.I)

QUOTE_MANAGEMENT_TEXT_RE = re.compile(r"^\s*Quote\s+Management\s*$", re.I)
SIDEBAR_CONTAINERS = "nav, aside, [class*='sidebar' i], [class*='sidenav' i], [class*='menu' i]"

SUBMISSION_LISTS_TEXT_RE = re.compile(r"Submission\s+Lists", re.I)
PROSPECTS_TAB_TEXT_RE = re.compile(r"^\s*Prospects\s*$", re.I)
GLOBAL_SEARCH_SELECTORS = [
    "input[placeholder*='Global Search' i]",
    "input[aria-label*='Global Search' i]",
    "input[name*='globalSearch' i]",
    "input[id*='globalSearch' i]",
    "input[placeholder*='Search' i]:not(header input)",
]
EDIT_ICON_SELECTORS = [
    "button[title*='Edit' i]",
    "a[title*='Edit' i]",
    "[aria-label*='Edit' i]",
    "button:has(.fa-pencil)",
    "button:has(.fa-edit)",
    "button:has(.pi-pencil)",
    "button:has(.bi-pencil)",
    "a:has(.fa-pencil)",
    "a:has(.fa-edit)",
    "a:has(.pi-pencil)",
    "a:has(.bi-pencil)",
    ".fa-pencil",
    ".fa-edit",
    ".pi-pencil",
    ".bi-pencil",
    "i[title*='Edit' i]",
    "span[title*='Edit' i]",
]
UPLOAD_FILES_STEP_RE = re.compile(r"Upload\s+Files", re.I)
FILE_ATTACHMENTS_TEXT_RE = re.compile(r"File\s+Attachments", re.I)
DOWNLOAD_ICON_SELECTORS = [
    "button[title*='Download' i]",
    "a[title*='Download' i]",
    "[aria-label*='Download' i]",
    "a[download]",
    "button:has(.fa-cloud-download)",
    "button:has(.fa-cloud-arrow-down)",
    "button:has(.fa-download)",
    "button:has(.pi-cloud-download)",
    "button:has(.pi-download)",
    "button:has(.bi-cloud-download)",
    "button:has(.bi-cloud-arrow-down)",
    "a:has(.fa-cloud-download)",
    "a:has(.fa-cloud-arrow-down)",
    "a:has(.fa-download)",
    "a:has(.pi-cloud-download)",
    "a:has(.pi-download)",
    ".fa-cloud-download",
    ".fa-cloud-arrow-down",
    ".fa-download",
    ".pi-cloud-download",
    ".pi-download",
    ".bi-cloud-download",
    ".bi-cloud-arrow-down",
    "i[title*='Download' i]",
    "span[title*='Download' i]",
]


def iq_submit_credentials(step, ctx: ActionContext) -> ActionOutcome:
    """Fill IQ username/password and submit login. Skips if already authenticated."""
    page = ctx.page
    # Idempotency check: never resubmit credentials if dashboard is already visible
    auth_indicator = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
    try:
        if auth_indicator.count() > 0 and auth_indicator.is_visible():
            return ActionOutcome(
                message="Already authenticated on IQ dashboard; skipped credential submission.",
                skipped=True,
            )
    except Exception:
        pass

    username_input = find_first_visible(
        page, USERNAME_INPUT_SELECTORS, ctx.element_timeout_ms, "login username/email input"
    )
    password_input = find_first_visible(
        page, PASSWORD_INPUT_SELECTORS, ctx.element_timeout_ms, "login password input"
    )
    username_input.fill(ctx.credentials.username, timeout=ctx.element_timeout_ms)
    password_input.fill(ctx.credentials.password, timeout=ctx.element_timeout_ms)

    login_button = page.get_by_role("button", name=LOGIN_BUTTON_NAME_RE).first
    if login_button.count() == 0:
        login_button = page.locator("button[type='submit'], input[type='submit']").first
    login_button.wait_for(state="visible", timeout=ctx.element_timeout_ms)
    login_button.click(timeout=ctx.element_timeout_ms)
    return ActionOutcome(message="Submitted IQ credentials; awaiting manual OTP verification.")


def iq_open_quote_management(step, ctx: ActionContext) -> ActionOutcome:
    """Click Quote Management in the left sidebar and wait for Prospects table."""
    page = ctx.page
    sidebar = page.locator(SIDEBAR_CONTAINERS)
    if sidebar.count() > 0:
        qm_item = sidebar.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
        if qm_item.count() == 0:
            qm_item = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
    else:
        qm_item = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first

    qm_item.wait_for(state="visible", timeout=ctx.element_timeout_ms)
    qm_item.click(timeout=ctx.element_timeout_ms)

    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    page.get_by_text(SUBMISSION_LISTS_TEXT_RE).first.wait_for(
        state="visible", timeout=ctx.navigation_timeout_ms
    )

    prospects_tab = page.get_by_role("tab", name=PROSPECTS_TAB_TEXT_RE).first
    if prospects_tab.count() == 0:
        prospects_tab = page.get_by_text(PROSPECTS_TAB_TEXT_RE).first
    prospects_tab.wait_for(state="visible", timeout=ctx.element_timeout_ms)

    aria_selected = prospects_tab.get_attribute("aria-selected")
    if aria_selected != "true":
        prospects_tab.click(timeout=ctx.element_timeout_ms)
        wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    find_first_visible(
        page, GLOBAL_SEARCH_SELECTORS, ctx.navigation_timeout_ms, "table Global Search input"
    )
    return ActionOutcome(message="Quote Management (Prospects tab) is ready.")


def _locate_unique_iq_prospect_row(ctx: ActionContext, expected_prospect_name: str) -> tuple[Locator, Locator]:
    """Find the unique IQ prospect table row matching expected_prospect_name."""
    page = ctx.page
    expected_norm = normalize_text(expected_prospect_name)
    table = page.locator("table").first
    table.wait_for(state="visible", timeout=ctx.navigation_timeout_ms)

    matching_text_re = re.compile(
        r"\s+".join(re.escape(part) for part in expected_prospect_name.split()),
        re.I,
    )
    try:
        table.locator("tbody tr").filter(has_text=matching_text_re).first.wait_for(
            state="visible", timeout=ctx.navigation_timeout_ms
        )
    except Exception as exc:
        raise NeedsInputError(
            f"Prospect row with Name of Business '{expected_prospect_name}' was not found."
        ) from exc

    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    business_col_idx = find_column_index(table, ["name of business", "business name"])
    rows = table.locator("tbody tr")
    row_count = rows.count()

    matched_rows: list[tuple[int, Locator, str]] = []
    for idx in range(row_count):
        row = rows.nth(idx)
        if not row.is_visible():
            continue
        cells = row.locator("td")
        if business_col_idx is not None and cells.count() > business_col_idx:
            cell_text = cells.nth(business_col_idx).inner_text()
            if normalize_text(cell_text) == expected_norm:
                matched_rows.append(
                    (idx, row, " | ".join(c.strip() for c in cells.all_inner_texts() if c.strip()))
                )
        else:
            for c_idx in range(cells.count()):
                if normalize_text(cells.nth(c_idx).inner_text()) == expected_norm:
                    matched_rows.append(
                        (idx, row, " | ".join(c.strip() for c in cells.all_inner_texts() if c.strip()))
                    )
                    break

    if len(matched_rows) == 0:
        raise NeedsInputError(
            f"Prospect row with Name of Business '{expected_prospect_name}' was not found."
        )

    if len(matched_rows) > 1:
        summary = "\n".join(f"  - Row {i + 1}: {desc}" for i, _, desc in matched_rows)
        raise NeedsInputError(
            f"Multiple rows matched '{expected_prospect_name}'. "
            f"Refusing to guess which row to open:\n{summary}\n"
            "Please clarify which prospect row should be used."
        )

    _, matched_row, _ = matched_rows[0]
    return table, matched_row


def iq_search_prospect(step, ctx: ActionContext) -> ActionOutcome:
    """Search in Global Search and verify a unique matching prospect row."""
    page = ctx.page
    prospect_search = ctx.resolve_text(str(step.params["value"]))
    expected_name = ctx.resolve_text(str(step.params["expected_prospect_name"]))

    search_input = find_first_visible(
        page, GLOBAL_SEARCH_SELECTORS, ctx.element_timeout_ms, "table Global Search input"
    )
    search_input.click(timeout=ctx.element_timeout_ms)
    search_input.fill(prospect_search, timeout=ctx.element_timeout_ms)
    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    table, matched_row = _locate_unique_iq_prospect_row(ctx, expected_name)
    ctx.runtime_cache["iq_prospect_table"] = table
    ctx.runtime_cache["iq_prospect_row"] = matched_row
    return ActionOutcome(message=f"Found unique prospect row for '{expected_name}'.")


def iq_open_prospect_record(step, ctx: ActionContext) -> ActionOutcome:
    """Click the pencil icon in the Edit column of the matched prospect row."""
    page = ctx.page
    expected_name = ctx.resolve_text(str(step.params["expected_prospect_name"]))

    table = ctx.runtime_cache.get("iq_prospect_table")
    prospect_row = ctx.runtime_cache.get("iq_prospect_row")
    if table is None or prospect_row is None:
        table, prospect_row = _locate_unique_iq_prospect_row(ctx, expected_name)

    edit_col_idx = find_column_index(table, ["edit"])
    scope: Locator = prospect_row
    selectors = list(EDIT_ICON_SELECTORS)
    if edit_col_idx is not None:
        cells = prospect_row.locator("td")
        if cells.count() > edit_col_idx:
            scope = cells.nth(edit_col_idx)
            # Scoped strictly to the Edit column cell of the matched prospect row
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

    try:
        edit_control = find_first_visible(
            scope, selectors, ctx.element_timeout_ms, "row-scoped Edit (pencil) icon"
        )
    except Exception as exc:
        cell_html = ""
        try:
            cell_html = f" | Cell HTML: {scope.inner_html()[:300]}"
        except Exception:
            pass
        raise ActionExecutionError(f"{exc}{cell_html}") from exc
    edit_control.click(timeout=ctx.element_timeout_ms)
    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    heading_re = re.compile(
        r"Prospect\s+Name\s*:\s*"
        + r"\s+".join(re.escape(part) for part in expected_name.split()),
        re.I,
    )
    page.get_by_text(heading_re).first.wait_for(
        state="visible", timeout=ctx.navigation_timeout_ms
    )
    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)
    return ActionOutcome(message=f"Confirmed Prospect Name: {expected_name}.")


def iq_open_upload_files(step, ctx: ActionContext) -> ActionOutcome:
    """Click step 3 (Upload Files) and scroll to File Attachments."""
    page = ctx.page
    upload_step = page.get_by_text(UPLOAD_FILES_STEP_RE).first
    upload_step.wait_for(state="visible", timeout=ctx.element_timeout_ms)
    upload_step.click(timeout=ctx.element_timeout_ms)

    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    attachments_heading = page.get_by_text(FILE_ATTACHMENTS_TEXT_RE).first
    attachments_heading.wait_for(state="visible", timeout=ctx.navigation_timeout_ms)
    attachments_heading.scroll_into_view_if_needed(timeout=ctx.element_timeout_ms)
    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)
    return ActionOutcome(message="File Attachments section is visible.")


def _extract_row_filename_info(cell: Locator) -> str:
    parts = [cell.inner_text()]
    for attr in ("title", "data-original-title", "aria-label", "data-filename"):
        val = cell.get_attribute(attr)
        if val:
            parts.append(val)
    titled = cell.locator("[title]").first
    if titled.count() > 0:
        val = titled.get_attribute("title")
        if val:
            parts.append(val)
    return " ".join(p.strip() for p in parts if p and p.strip())


def iq_download_acord(step, ctx: ActionContext) -> ActionOutcome:
    """Locate matching attachment row(s), download them, save, and validate each file.

    Supports both single-file strict matching (default) and multi-file download
    (`download_all_matches=True`) with optional File Type column-only matching
    (`match_file_type_only=True`), e.g. for downloading all 'Loss Runs' files.
    """
    download_all_matches = bool(step.params.get("download_all_matches", False))
    match_file_type_only = bool(step.params.get("match_file_type_only", False))

    # Idempotency check for single-file runs: do not repeat already completed downloads
    if not download_all_matches:
        for existing in ctx.existing_output_paths:
            existing_path = Path(existing)
            if existing_path.exists() and existing_path.is_file() and existing_path.stat().st_size > 0:
                validate_saved_file(existing_path)
                return ActionOutcome(
                    message=f"Reused already-verified download: {existing_path}",
                    output_paths=[str(existing_path.resolve())],
                    skipped=True,
                )

    page = ctx.page
    document_keyword = ctx.resolve_text(str(step.params["document_keyword"]))
    download_root = Path(ctx.resolve_text(str(step.params["download_root"])))

    tables = page.locator("table")
    table_count = tables.count()
    attachments_table: Locator | None = None
    for idx in range(table_count):
        candidate = tables.nth(idx)
        if not candidate.is_visible():
            continue
        header_text = (
            normalize_text(candidate.locator("thead").inner_text())
            if candidate.locator("thead").count() > 0
            else ""
        )
        if "file type" in header_text or "file name" in header_text:
            attachments_table = candidate
            break

    if attachments_table is None:
        attachments_table = page.locator("table").last
        attachments_table.wait_for(state="visible", timeout=ctx.element_timeout_ms)

    attachments_table.scroll_into_view_if_needed(timeout=ctx.element_timeout_ms)

    file_type_idx = find_column_index(attachments_table, ["file type", "type"])
    file_name_idx = find_column_index(attachments_table, ["file name", "filename", "name"])
    download_col_idx = find_column_index(attachments_table, ["download"])

    if match_file_type_only and file_type_idx is None:
        raise ActionExecutionError(
            "File Attachments table does not have a visible 'File Type' column header."
        )

    keyword_norm = normalize_text(document_keyword)
    rows = attachments_table.locator("tbody tr")
    row_count = rows.count()

    matched_rows: list[tuple[int, Locator, str, str]] = []
    for idx in range(row_count):
        row = rows.nth(idx)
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
        file_name_info = (
            _extract_row_filename_info(cells.nth(file_name_idx))
            if file_name_idx is not None and cells.count() > file_name_idx
            else row.inner_text().strip()
        )

        type_norm = normalize_text(file_type_text)
        name_norm = normalize_text(file_name_info)

        if match_file_type_only:
            # Match strictly using the File Type column (handles singular/plural like 'Loss Run' / 'Loss Runs')
            if type_norm and (keyword_norm in type_norm or type_norm in keyword_norm):
                matched_rows.append((idx, row, file_type_text, file_name_info))
            continue

        # Exclude unrelated Supplemental rows explicitly when not filtering strictly by File Type
        if "supplemental" in type_norm and keyword_norm not in type_norm:
            continue

        if keyword_norm in type_norm or keyword_norm in name_norm:
            matched_rows.append((idx, row, file_type_text, file_name_info))

    if len(matched_rows) == 0:
        raise NeedsInputError(
            f"No attachment row matching '{document_keyword}' was found in File Attachments."
        )

    if not download_all_matches and len(matched_rows) > 1:
        choices = "\n".join(
            f"  - Row {i + 1}: File Type='{ft}', File Name='{fn}'"
            for i, _, ft, fn in matched_rows
        )
        raise NeedsInputError(
            f"Multiple '{document_keyword}' rows matched. Refusing to guess:\n{choices}\n"
            "Please specify which document row should be downloaded."
        )

    saved_paths: list[str] = []
    original_filenames: list[str] = []
    total = len(matched_rows)

    for pos, (_, matched_row, matched_type, matched_name) in enumerate(matched_rows, start=1):
        matched_row.scroll_into_view_if_needed(timeout=ctx.element_timeout_ms)

        download_scope: Locator = matched_row
        dl_selectors = list(DOWNLOAD_ICON_SELECTORS)
        if download_col_idx is not None:
            cells = matched_row.locator("td")
            if cells.count() > download_col_idx:
                download_scope = cells.nth(download_col_idx)
                # Scoped strictly to the Download column cell of the matched attachment row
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

        try:
            download_control = find_first_visible(
                download_scope,
                dl_selectors,
                ctx.element_timeout_ms,
                f"row-scoped Download (cloud) icon ({pos}/{total})",
            )
        except Exception as exc:
            cell_html = ""
            try:
                cell_html = f" | Cell HTML: {download_scope.inner_html()[:300]}"
            except Exception:
                pass
            raise ActionExecutionError(f"{exc}{cell_html}") from exc

        with page.expect_download(timeout=ctx.navigation_timeout_ms) as download_info:
            download_control.click(timeout=ctx.element_timeout_ms)

        download: Download = download_info.value
        suggested_filename = (download.suggested_filename or "").strip()
        if not suggested_filename:
            raise ActionExecutionError(
                f"Download ({pos}/{total}) completed without a suggested filename."
            )

        target_path = build_safe_download_path(download_root, suggested_filename)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        download.save_as(str(target_path))

        failure_reason = download.failure()
        if failure_reason:
            raise ActionExecutionError(
                f"Browser reported download failure ({pos}/{total}): {failure_reason}"
            )

        validate_saved_file(target_path)
        resolved_str = str(target_path.resolve())
        saved_paths.append(resolved_str)
        original_filenames.append(suggested_filename)
        wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    artifacts: dict[str, str] = {
        "downloaded_count": str(len(saved_paths)),
        "original_filename": original_filenames[0],
        "original_filenames": "; ".join(original_filenames),
        "saved_path": saved_paths[0],
    }

    if total == 1:
        msg = f"Downloaded '{original_filenames[0]}' to {saved_paths[0]}"
    else:
        msg = f"Downloaded {total} '{document_keyword}' file(s): {', '.join(original_filenames)}"

    return ActionOutcome(
        message=msg,
        output_paths=saved_paths,
        artifacts=artifacts,
    )


ADAPTER_REGISTRY: dict[str, Callable[[object, ActionContext], ActionOutcome]] = {
    "iq_submit_credentials": iq_submit_credentials,
    "iq_open_quote_management": iq_open_quote_management,
    "iq_search_prospect": iq_search_prospect,
    "iq_open_prospect_record": iq_open_prospect_record,
    "iq_open_upload_files": iq_open_upload_files,
    "iq_download_acord": iq_download_acord,
    "iq_download_attachments": iq_download_acord,
    "adp_submit_credentials": adp_submit_credentials,
    "adp_open_employee_notes": adp_open_employee_notes,
    "adp_select_all_employees_filter": adp_select_all_employees_filter,
    "adp_search_and_select_employee": adp_search_and_select_employee,
    "adp_export_employee_notes": adp_export_employee_notes,
}

"""IQ Portal ACORD Download Automation.

Minimal synchronous Playwright workflow:
1. Log in and wait for manual OTP verification in the visible browser.
2. Open Quote Management -> Prospects tab.
3. Search for the configured prospect via the table's Global Search input.
4. Open the matched prospect record via its row-scoped Edit (pencil) icon.
5. Open step 3 (Upload Files) and scroll to File Attachments.
6. Locate the matching ACORD row and download the document into a
   filename-based folder under DOWNLOAD_ROOT.

NOTE ON UNVERIFIED SELECTORS:
Live DOM inspection of https://iq.wcinsnow.com/ was unavailable when this
script was authored (Chrome DevTools could not connect and authenticated
pages require credentials + manual OTP). The selector candidates in
SELECTORS below use resilient semantic patterns (roles, labels, placeholders,
visible text, and common icon/table attributes), but MUST be verified against
the actual portal DOM during the first run or by inspecting the page HTML.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import (
    Download,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

# ---------------------------------------------------------------------------
# Unverified DOM selector candidates (update if live portal DOM differs)
# ---------------------------------------------------------------------------

# Loading overlays/spinners to wait out before interacting
LOADING_OVERLAY_SELECTORS = [
    ".ngx-spinner-overlay",
    ".p-progress-spinner",
    ".loading-overlay",
    ".loading-backdrop",
    ".spinner-overlay",
    ".MuiBackdrop-root",
    "[role='progressbar']",
    "[aria-busy='true']",
]

# Step 1: Login form (UNVERIFIED against live DOM)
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

# Step 1 -> 2: Authenticated indicator & Quote Management sidebar item (UNVERIFIED)
QUOTE_MANAGEMENT_TEXT_RE = re.compile(r"^\s*Quote\s+Management\s*$", re.I)
SIDEBAR_CONTAINERS = "nav, aside, [class*='sidebar' i], [class*='sidenav' i], [class*='menu' i]"

# Step 2 -> 3: Submission Lists, Prospects tab, Global Search input (UNVERIFIED)
SUBMISSION_LISTS_TEXT_RE = re.compile(r"Submission\s+Lists", re.I)
PROSPECTS_TAB_TEXT_RE = re.compile(r"^\s*Prospects\s*$", re.I)
GLOBAL_SEARCH_SELECTORS = [
    "input[placeholder*='Global Search' i]",
    "input[aria-label*='Global Search' i]",
    "input[name*='globalSearch' i]",
    "input[id*='globalSearch' i]",
    "input[placeholder*='Search' i]:not(header input)",
]

# Step 4: Row-scoped Edit (pencil) control (UNVERIFIED)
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

# Step 5: Upload Files workflow step & File Attachments section (UNVERIFIED)
UPLOAD_FILES_STEP_RE = re.compile(r"Upload\s+Files", re.I)
FILE_ATTACHMENTS_TEXT_RE = re.compile(r"File\s+Attachments", re.I)

# Step 6: Row-scoped Download (cloud) control (UNVERIFIED)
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

# Windows reserved filenames (case-insensitive, without extension)
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass(frozen=True)
class Config:
    portal_url: str
    portal_username: str
    portal_password: str
    prospect_search: str
    expected_prospect_name: str
    document_keyword: str
    download_root: Path
    element_timeout_ms: int
    navigation_timeout_ms: int
    otp_timeout_ms: int


def normalize_text(value: str) -> str:
    """Collapse internal whitespace and lowercase for reliable comparison."""
    return " ".join(value.split()).casefold()


def load_config() -> Config:
    """Load and validate configuration from the local .env file."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        raise RuntimeError(
            f"Missing configuration file: {env_path}. "
            "Copy .env.example to .env and fill in your credentials."
        )

    load_dotenv(dotenv_path=env_path)

    def require_env(name: str) -> str:
        val = (os.getenv(name) or "").strip()
        if not val:
            raise RuntimeError(f"Required environment variable '{name}' is missing or empty in {env_path}.")
        return val

    def parse_timeout(name: str, default_ms: int) -> int:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return default_ms
        try:
            ms = int(raw)
        except ValueError as exc:
            raise RuntimeError(f"Environment variable '{name}' must be an integer (milliseconds).") from exc
        if ms <= 0:
            raise RuntimeError(f"Environment variable '{name}' must be positive.")
        return ms

    return Config(
        portal_url=require_env("PORTAL_URL"),
        portal_username=require_env("PORTAL_USERNAME"),
        portal_password=require_env("PORTAL_PASSWORD"),
        prospect_search=require_env("PROSPECT_SEARCH"),
        expected_prospect_name=require_env("EXPECTED_PROSPECT_NAME"),
        document_keyword=require_env("DOCUMENT_KEYWORD"),
        download_root=Path(require_env("DOWNLOAD_ROOT")),
        element_timeout_ms=parse_timeout("ELEMENT_TIMEOUT_MS", 60_000),
        navigation_timeout_ms=parse_timeout("NAVIGATION_TIMEOUT_MS", 120_000),
        otp_timeout_ms=parse_timeout("OTP_TIMEOUT_MS", 300_000),
    )


def wait_for_loaders_to_clear(page: Page, timeout_ms: int) -> None:
    """Wait for any visible loading overlays/spinners to disappear."""
    for selector in LOADING_OVERLAY_SELECTORS:
        locator = page.locator(selector)
        try:
            count = locator.count()
            for idx in range(count):
                item = locator.nth(idx)
                if item.is_visible():
                    item.wait_for(state="hidden", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            raise
        except Exception:
            # Ignore transient detachments while polling optional overlay selectors.
            continue


def find_first_visible(
    scope: Page | Locator,
    selectors: list[str],
    timeout_ms: int,
    description: str,
) -> Locator:
    """Wait until any candidate selector becomes visible and return it."""
    combined = ", ".join(selectors)
    first_match = scope.locator(combined).first
    try:
        first_match.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightTimeoutError as exc:
        raise PlaywrightTimeoutError(
            f"Timed out waiting for {description}. "
            f"Selectors checked (unverified): {combined}"
        ) from exc
    return first_match


def login_and_wait_for_otp(page: Page, config: Config) -> None:
    """Open the portal, submit credentials, and wait for manual OTP verification."""
    print(f"[1/6] Opening portal: {config.portal_url}")
    page.goto(config.portal_url, wait_until="domcontentloaded", timeout=config.navigation_timeout_ms)
    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    username_input = find_first_visible(
        page, USERNAME_INPUT_SELECTORS, config.element_timeout_ms, "login username/email input"
    )
    password_input = find_first_visible(
        page, PASSWORD_INPUT_SELECTORS, config.element_timeout_ms, "login password input"
    )

    username_input.fill(config.portal_username, timeout=config.element_timeout_ms)
    password_input.fill(config.portal_password, timeout=config.element_timeout_ms)

    login_button = page.get_by_role("button", name=LOGIN_BUTTON_NAME_RE).first
    if login_button.count() == 0:
        login_button = page.locator("button[type='submit'], input[type='submit']").first
    login_button.wait_for(state="visible", timeout=config.element_timeout_ms)
    login_button.click(timeout=config.element_timeout_ms)

    print(
        "[1/6] Credentials submitted. Please check Outlook for your OTP and complete "
        "verification manually in the open browser window. Waiting up to "
        f"{config.otp_timeout_ms // 1000} seconds..."
    )

    # Wait for a clear authenticated navigation indicator (Quote Management in sidebar).
    # Continues automatically as soon as OTP verification completes.
    auth_indicator = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
    auth_indicator.wait_for(state="visible", timeout=config.otp_timeout_ms)
    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)
    print("[1/6] Authenticated dashboard detected.")


def open_quote_management(page: Page, config: Config) -> None:
    """Click Quote Management in the left sidebar and wait for Prospects table."""
    print("[2/6] Opening Quote Management...")
    sidebar = page.locator(SIDEBAR_CONTAINERS)
    if sidebar.count() > 0:
        qm_item = sidebar.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
        if qm_item.count() == 0:
            qm_item = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first
    else:
        qm_item = page.get_by_text(QUOTE_MANAGEMENT_TEXT_RE).first

    qm_item.wait_for(state="visible", timeout=config.element_timeout_ms)
    qm_item.click(timeout=config.element_timeout_ms)

    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    # Wait for Submission Lists heading, Prospects tab, and Global Search input
    page.get_by_text(SUBMISSION_LISTS_TEXT_RE).first.wait_for(
        state="visible", timeout=config.navigation_timeout_ms
    )

    prospects_tab = page.get_by_role("tab", name=PROSPECTS_TAB_TEXT_RE).first
    if prospects_tab.count() == 0:
        prospects_tab = page.get_by_text(PROSPECTS_TAB_TEXT_RE).first
    prospects_tab.wait_for(state="visible", timeout=config.element_timeout_ms)

    # Click Prospects tab if it is not already selected
    aria_selected = prospects_tab.get_attribute("aria-selected")
    if aria_selected != "true":
        prospects_tab.click(timeout=config.element_timeout_ms)
        wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    find_first_visible(
        page, GLOBAL_SEARCH_SELECTORS, config.navigation_timeout_ms, "table Global Search input"
    )
    print("[2/6] Quote Management (Prospects tab) is ready.")


def _find_column_index(table: Locator, header_patterns: list[str]) -> int | None:
    """Return the 0-based index of a table column matching any header pattern."""
    headers = table.locator("thead th")
    count = headers.count()
    for idx in range(count):
        text = normalize_text(headers.nth(idx).inner_text())
        for pattern in header_patterns:
            if pattern in text:
                return idx
    return None


def search_and_find_prospect_row(page: Page, config: Config) -> tuple[Locator, Locator]:
    """Search for the prospect in Global Search and return (table, matched_row)."""
    print(f"[3/6] Searching for prospect: {config.prospect_search}")
    search_input = find_first_visible(
        page, GLOBAL_SEARCH_SELECTORS, config.element_timeout_ms, "table Global Search input"
    )
    search_input.click(timeout=config.element_timeout_ms)
    search_input.fill(config.prospect_search, timeout=config.element_timeout_ms)

    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    # Wait until the expected prospect name appears in the table body
    expected_norm = normalize_text(config.expected_prospect_name)
    table = page.locator("table").first
    table.wait_for(state="visible", timeout=config.navigation_timeout_ms)

    # Wait for filtered row containing expected prospect name
    matching_text_re = re.compile(
        r"\s+".join(re.escape(part) for part in config.expected_prospect_name.split()),
        re.I,
    )
    table.locator("tbody tr").filter(has_text=matching_text_re).first.wait_for(
        state="visible", timeout=config.navigation_timeout_ms
    )
    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    business_col_idx = _find_column_index(table, ["name of business", "business name"])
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
                matched_rows.append((idx, row, " | ".join(c.strip() for c in cells.all_inner_texts() if c.strip())))
        else:
            # Fallback if header text differs: check exact normalized match on any cell
            for c_idx in range(cells.count()):
                if normalize_text(cells.nth(c_idx).inner_text()) == expected_norm:
                    matched_rows.append((idx, row, " | ".join(c.strip() for c in cells.all_inner_texts() if c.strip())))
                    break

    if len(matched_rows) == 0:
        raise RuntimeError(
            f"Prospect row with Name of Business '{config.expected_prospect_name}' was not found "
            f"after searching '{config.prospect_search}'."
        )

    if len(matched_rows) > 1:
        summary = "\n".join(f"  - Row {i + 1}: {desc}" for i, _, desc in matched_rows)
        raise RuntimeError(
            f"Multiple rows matched '{config.expected_prospect_name}'. "
            f"Refusing to guess which row to open:\n{summary}\n"
            "Please clarify which prospect row should be used."
        )

    _, matched_row, _ = matched_rows[0]
    print(f"[3/6] Found unique prospect row for '{config.expected_prospect_name}'.")
    return table, matched_row


def open_prospect_record(page: Page, table: Locator, prospect_row: Locator, config: Config) -> None:
    """Click the pencil icon in the Edit column of the matched prospect row."""
    print(f"[4/6] Opening record for '{config.expected_prospect_name}'...")
    edit_col_idx = _find_column_index(table, ["edit"])
    scope: Locator = prospect_row
    if edit_col_idx is not None:
        cells = prospect_row.locator("td")
        if cells.count() > edit_col_idx:
            scope = cells.nth(edit_col_idx)

    edit_control = find_first_visible(
        scope, EDIT_ICON_SELECTORS, config.element_timeout_ms, "row-scoped Edit (pencil) icon"
    )
    edit_control.click(timeout=config.element_timeout_ms)

    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    # Confirm page heading shows Prospect Name: <EXPECTED_PROSPECT_NAME>
    heading_re = re.compile(
        r"Prospect\s+Name\s*:\s*"
        + r"\s+".join(re.escape(part) for part in config.expected_prospect_name.split()),
        re.I,
    )
    page.get_by_text(heading_re).first.wait_for(
        state="visible", timeout=config.navigation_timeout_ms
    )
    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)
    print(f"[4/6] Confirmed Prospect Name: {config.expected_prospect_name}.")


def open_upload_files_step(page: Page, config: Config) -> None:
    """Click step 3 (Upload Files) in the prospect workflow bar and wait for File Attachments."""
    print("[5/6] Opening step 3: Upload Files...")
    upload_step = page.get_by_text(UPLOAD_FILES_STEP_RE).first
    upload_step.wait_for(state="visible", timeout=config.element_timeout_ms)
    upload_step.click(timeout=config.element_timeout_ms)

    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)

    attachments_heading = page.get_by_text(FILE_ATTACHMENTS_TEXT_RE).first
    attachments_heading.wait_for(state="visible", timeout=config.navigation_timeout_ms)
    attachments_heading.scroll_into_view_if_needed(timeout=config.element_timeout_ms)
    wait_for_loaders_to_clear(page, config.navigation_timeout_ms)
    print("[5/6] File Attachments section is visible.")


def _extract_row_filename_info(cell: Locator) -> str:
    """Collect visible text plus title/aria-label/data attributes for filename matching."""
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


def locate_and_download_acord(page: Page, config: Config) -> tuple[str, Path]:
    """Locate the matching ACORD row, download the file, save it, and validate it."""
    print(f"[6/6] Locating '{config.document_keyword}' document in File Attachments...")

    tables = page.locator("table")
    table_count = tables.count()
    attachments_table: Locator | None = None
    for idx in range(table_count):
        candidate = tables.nth(idx)
        if not candidate.is_visible():
            continue
        header_text = normalize_text(candidate.locator("thead").inner_text()) if candidate.locator("thead").count() > 0 else ""
        if "file type" in header_text or "file name" in header_text:
            attachments_table = candidate
            break

    if attachments_table is None:
        attachments_table = page.locator("table").last
        attachments_table.wait_for(state="visible", timeout=config.element_timeout_ms)

    attachments_table.scroll_into_view_if_needed(timeout=config.element_timeout_ms)

    file_type_idx = _find_column_index(attachments_table, ["file type", "type"])
    file_name_idx = _find_column_index(attachments_table, ["file name", "filename", "name"])
    download_col_idx = _find_column_index(attachments_table, ["download"])

    keyword_norm = normalize_text(config.document_keyword)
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

        # Exclude unrelated Supplemental rows explicitly
        if "supplemental" in type_norm and keyword_norm not in type_norm:
            continue

        if keyword_norm in type_norm or keyword_norm in name_norm:
            matched_rows.append((idx, row, file_type_text, file_name_info))

    if len(matched_rows) == 0:
        raise RuntimeError(
            f"No attachment row matching '{config.document_keyword}' was found in File Attachments."
        )

    if len(matched_rows) > 1:
        choices = "\n".join(
            f"  - Row {i + 1}: File Type='{ft}', File Name='{fn}'"
            for i, _, ft, fn in matched_rows
        )
        raise RuntimeError(
            f"Multiple '{config.document_keyword}' rows matched. Refusing to guess:\n{choices}\n"
            "Please specify which document row should be downloaded."
        )

    _, matched_row, matched_type, matched_name = matched_rows[0]
    print(f"[6/6] Matched attachment row (File Type='{matched_type}', Display='{matched_name}').")

    download_scope: Locator = matched_row
    if download_col_idx is not None:
        cells = matched_row.locator("td")
        if cells.count() > download_col_idx:
            download_scope = cells.nth(download_col_idx)

    download_control = find_first_visible(
        download_scope,
        DOWNLOAD_ICON_SELECTORS,
        config.element_timeout_ms,
        "row-scoped Download (cloud) icon",
    )

    print("[6/6] Starting download...")
    with page.expect_download(timeout=config.navigation_timeout_ms) as download_info:
        download_control.click(timeout=config.element_timeout_ms)

    download: Download = download_info.value
    suggested_filename = (download.suggested_filename or "").strip()
    if not suggested_filename:
        raise RuntimeError("Download completed without a suggested filename.")

    target_path = build_safe_download_path(config.download_root, suggested_filename)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    # Explicitly save the completed download before closing browser context
    download.save_as(str(target_path))
    failure_reason = download.failure()
    if failure_reason:
        raise RuntimeError(f"Browser reported download failure: {failure_reason}")

    validate_saved_file(target_path)
    return suggested_filename, target_path


def sanitize_windows_component(name: str, fallback: str = "document") -> str:
    """Make a single Windows path component safe while preserving valid characters."""
    cleaned = Path(name).name
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    cleaned = cleaned.strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback

    stem_upper = Path(cleaned).stem.upper()
    if stem_upper in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def build_safe_download_path(download_root: Path, suggested_filename: str) -> Path:
    """Build <DOWNLOAD_ROOT>\\<filename-without-ext>\\<filename-with-ext>.

    If the target file already exists, append a timestamp suffix to the filename
    instead of overwriting it.
    """
    safe_filename = sanitize_windows_component(suggested_filename, fallback="downloaded_file")
    filename_path = Path(safe_filename)
    stem = sanitize_windows_component(filename_path.stem, fallback="downloaded_file")
    suffix = filename_path.suffix

    folder_path = download_root / stem
    target_path = folder_path / safe_filename

    if target_path.exists():
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_path = folder_path / f"{filename_path.stem}_{timestamp}{suffix}"

    resolved_root = download_root.resolve()
    resolved_target = target_path.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise RuntimeError(f"Unsafe target download path resolved outside DOWNLOAD_ROOT: {resolved_target}") from exc

    return resolved_target


def validate_saved_file(file_path: Path) -> None:
    """Verify the saved file exists, is nonempty, and is not an HTML login/error page."""
    if not file_path.exists() or not file_path.is_file():
        raise RuntimeError(f"Downloaded file was not saved at expected path: {file_path}")

    size = file_path.stat().st_size
    if size <= 0:
        raise RuntimeError(f"Downloaded file is empty (0 bytes): {file_path}")

    if file_path.suffix.lower() not in {".html", ".htm"}:
        with file_path.open("rb") as f:
            head = f.read(2048).lstrip().lower()
        html_markers = (b"<!doctype html", b"<html", b"<head", b"<body")
        if any(head.startswith(marker) or marker in head[:512] for marker in html_markers):
            raise RuntimeError(
                f"Downloaded file appears to be an HTML login or error page rather than a document: {file_path}"
            )


def main() -> int:
    current_step = "Configuration"
    browser = None
    context = None
    try:
        config = load_config()
        with sync_playwright() as playwright:
            current_step = "Browser startup"
            browser = playwright.chromium.launch(headless=False)
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            page.set_default_timeout(config.element_timeout_ms)
            page.set_default_navigation_timeout(config.navigation_timeout_ms)

            current_step = "Step 1: Login and manual OTP verification"
            login_and_wait_for_otp(page, config)

            current_step = "Step 2: Open Quote Management"
            open_quote_management(page, config)

            current_step = "Step 3: Search and match prospect row"
            table, prospect_row = search_and_find_prospect_row(page, config)

            current_step = "Step 4: Open prospect record"
            open_prospect_record(page, table, prospect_row, config)

            current_step = "Step 5: Open Upload Files step"
            open_upload_files_step(page, config)

            current_step = "Step 6: Locate and download ACORD form"
            original_filename, saved_path = locate_and_download_acord(page, config)

            print("\nDownload completed successfully:")
            print(f"  Prospect Name    : {config.expected_prospect_name}")
            print(f"  Original Filename: {original_filename}")
            print(f"  Saved Path       : {saved_path.resolve()}")
            return 0

    except PlaywrightTimeoutError as exc:
        print(f"\nERROR (Timeout) during [{current_step}]: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"\nERROR during [{current_step}]: {exc}", file=sys.stderr)
        return 1
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())

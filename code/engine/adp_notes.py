"""ADP Workforce Now — Single Employee Notes export engine and registered adapters.

Implements:
- Explicit MM/DD/YYYY date parsing and Windows-safe collision-aware PDF/TXT naming
- Screenshot-based multi-page PDF generation (clipped Details panel + pypdf verification)
- Editable verbatim UTF-8 .txt generation and verification
- Non-secret local run manifest/checkpoint with resume & partial-pair repair
- Registered Playwright adapters for ADP login, navigation, employee search, and note export
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import Frame, Locator, Page, TimeoutError as PlaywrightTimeoutError
from pypdf import PdfReader
from pydantic import BaseModel, Field

from .actions import (
    ActionContext,
    ActionExecutionError,
    ActionOutcome,
    NeedsInputError,
    atomic_replace_file,
    find_column_index,
    find_first_visible,
    normalize_text,
    wait_for_loaders_to_clear,
)
from .adp_excel_batch import normalize_adp_status, verify_employee_name_match
from .download import sanitize_windows_component, short_stable_id
from .profiles import sanitize_error_text
from .schemas import RunStatus

# ---------------------------------------------------------------------------
# Constants & Forbidden Controls
# ---------------------------------------------------------------------------

FORBIDDEN_ACTION_LABELS = (
    "add note",
    "save",
    "save and add another",
    "delete",
    "remove",
)

ADP_DATE_RE = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")
MAX_SCROLL_PAGES = 50
MAX_SAFE_RETRIES = 2  # At most 2 additional attempts after initial attempt

ADP_USERNAME_SELECTORS = [
    "input[name='USER']",
    "input[id*='login-form_username' i]",
    "input[id*='user' i]:not([type='hidden'])",
    "input[name*='user' i]:not([type='hidden'])",
    "input[type='email']",
    "input[autocomplete='username']",
]
ADP_PASSWORD_SELECTORS = [
    "input[type='password']",
    "input[name='PASSWORD']",
    "input[id*='password' i]",
    "input[autocomplete='current-password']",
]
ADP_NEXT_BUTTON_RE = re.compile(r"^\s*(next|continue)\s*$", re.I)
ADP_SIGN_IN_BUTTON_RE = re.compile(r"^\s*(sign\s*in|log\s*in|submit)\s*$", re.I)
ADP_PEOPLE_NAV_RE = re.compile(r"^\s*People\s*$", re.I)
ADP_EMPLOYEE_NOTES_RE = re.compile(r"^\s*Employee\s+Notes\s*$", re.I)


class DurableRecordingError(RuntimeError):
    """Raised when durable manifest/checkpoint persistence fails."""


class SessionExpiredError(RuntimeError):
    """Raised when ADP authentication or employee identity is lost mid-run."""


# ---------------------------------------------------------------------------
# Manifest / Checkpoint Schemas (Non-Secret)
# ---------------------------------------------------------------------------


def _local_iso_now() -> str:
    """Return current timestamp with explicit timezone offset."""
    return datetime.now().astimezone().isoformat()


def _adp_trace(ctx: ActionContext | None, msg: str) -> None:
    """Print live progress immediately and append to run_dir/live_trace.log for post-mortem diagnosis."""
    stamp = datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(f"  -> {line}", flush=True)
    if ctx is not None and ctx.run_dir is not None:
        try:
            ctx.run_dir.mkdir(parents=True, exist_ok=True)
            with (ctx.run_dir / "live_trace.log").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


class AdpEmployeeIdentity(BaseModel):
    employee_search_identifier: str
    employee_name: str | None = None
    position_id: str | None = None
    result_summary: str | None = None


class AdpNoteManifestEntry(BaseModel):
    note_identity: str
    occurrence_index: int = 0
    page_number: int = 1
    row_index_on_page: int = 0
    subject_raw: str = ""
    created_on_raw: str = ""
    created_on_iso: str | None = None
    created_by: str | None = None
    description_extraction_status: str = "pending"  # pending | extracted | confirmed_blank | extraction_unresolved
    description_sha256: str | None = None
    description_length: int | None = None
    pdf_path: str | None = None
    pdf_status: str = "pending"  # pending | verified | failed | skipped_review
    pdf_page_count: int = 0
    txt_path: str | None = None
    txt_status: str = "pending"  # pending | verified | failed | skipped_review
    word_path: str | None = None  # legacy field preserved for older manifest compatibility
    word_status: str = "not_used"
    note_status: str = "pending"  # pending | completed | partial | failed | needs_review
    error: str | None = None
    timestamp_with_offset: str = Field(default_factory=_local_iso_now)


class AdpRunManifest(BaseModel):
    run_id: str
    employee_search_identifier: str
    selected_employee_identity: AdpEmployeeIdentity | None = None
    output_folder: str = ""
    enumeration_complete: bool = False
    notes_discovered: int | None = None  # None when enumeration is incomplete
    run_status: str = "running"  # completed | partial | no_notes | not_found | needs_input | failed
    notes: list[AdpNoteManifestEntry] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    updated_at: str = Field(default_factory=_local_iso_now)


def save_adp_manifest(manifest: AdpRunManifest, manifest_path: Path) -> Path:
    """Atomically persist the non-secret ADP run manifest."""
    try:
        manifest.updated_at = _local_iso_now()
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = manifest_path.with_suffix(".json.tmp")
        tmp_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        atomic_replace_file(tmp_path, manifest_path)
        return manifest_path
    except Exception as exc:
        raise DurableRecordingError(f"Failed to persist ADP run manifest at {manifest_path}: {exc}") from exc


def load_adp_manifest(manifest_path: Path) -> AdpRunManifest | None:
    if not manifest_path.exists():
        return None
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return AdpRunManifest.model_validate(raw)


# ---------------------------------------------------------------------------
# Explicit Date Parsing & Windows-Safe Output Naming
# ---------------------------------------------------------------------------


def parse_adp_created_on(raw_value: str | None) -> tuple[str, str]:
    """Parse an ADP Created On date strictly as MM/DD/YYYY -> (YYYY-MM-DD, raw_trimmed).

    Raises ValueError if missing, malformed, or ambiguous; never guesses or substitutes today's date.
    """
    if raw_value is None:
        raise ValueError("Created On date is missing.")
    trimmed = raw_value.strip()
    if not trimmed:
        raise ValueError("Created On date is empty.")
    match = ADP_DATE_RE.match(trimmed)
    if not match:
        raise ValueError(
            f"Created On date '{trimmed}' does not match expected MM/DD/YYYY format."
        )
    month, day, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        parsed = datetime(year, month, day)
    except ValueError as exc:
        raise ValueError(f"Created On date '{trimmed}' is not a valid calendar date: {exc}") from exc
    return parsed.strftime("%Y-%m-%d"), trimmed


def sanitize_adp_subject(subject_raw: str, max_len: int = 80) -> str:
    """Convert a note Subject into a Windows-safe filename component (spaces -> underscores)."""
    collapsed = re.sub(r"\s+", "_", subject_raw.strip())
    return sanitize_windows_component(collapsed, fallback="note", max_len=max_len)


def build_adp_employee_folder(
    output_root: Path,
    employee_search_id: str,
    *,
    folder_name: str | None = None,
) -> Path:
    """Build and verify <output_root>\\<folder_name or employee_search_identifier>."""
    raw_folder = (folder_name or employee_search_id).strip()
    safe_emp = sanitize_windows_component(raw_folder, fallback="employee", max_len=90)
    resolved_root = output_root.resolve()
    emp_dir = (resolved_root / safe_emp).resolve()
    try:
        emp_dir.relative_to(resolved_root)
    except ValueError as exc:
        raise RuntimeError(
            f"Employee output directory resolved outside output_root: {emp_dir}"
        ) from exc
    return emp_dir


def build_adp_note_paths(
    output_root: Path,
    employee_search_id: str,
    subject_raw: str,
    created_on_iso: str,
    note_identity: str,
    *,
    force_collision_suffix: bool = False,
    max_path_len: int = 240,
    employee_folder_name: str | None = None,
) -> tuple[Path, Path]:
    """Build deterministic matching (<pdf_path>, <txt_path>) for one note.

    Layout:
      <output_root>\\<employee_folder>\\<safe_subject>__<YYYY-MM-DD>[__<key>].pdf
      <output_root>\\<employee_folder>\\<safe_subject>__<YYYY-MM-DD>[__<key>].txt
    """
    emp_dir = build_adp_employee_folder(
        output_root, employee_search_id, folder_name=employee_folder_name
    )
    suffix_tag = f"__{short_stable_id(note_identity, 8)}" if force_collision_suffix else ""
    date_part = f"__{created_on_iso}"
    ext_overhead = len(".pdf")
    # Budget for safe_subject inside emp_dir\<safe_subject>__YYYY-MM-DD[__key].txt
    overhead = len(str(emp_dir)) + 1 + len(date_part) + len(suffix_tag) + ext_overhead
    max_subject_len = max(12, min(90, max_path_len - overhead))

    safe_subj = sanitize_adp_subject(subject_raw, max_len=max_subject_len)
    stem = sanitize_windows_component(
        f"{safe_subj}{date_part}{suffix_tag}",
        fallback=f"note{date_part}{suffix_tag}",
        max_len=max_subject_len + len(date_part) + len(suffix_tag),
    )

    pdf_path = (emp_dir / f"{stem}.pdf").resolve()
    txt_path = (emp_dir / f"{stem}.txt").resolve()

    resolved_root = output_root.resolve()
    for p in (pdf_path, txt_path):
        try:
            p.relative_to(resolved_root)
        except ValueError as exc:
            raise RuntimeError(f"Unsafe note output path outside output_root: {p}") from exc

    return pdf_path, txt_path


# ---------------------------------------------------------------------------
# Screenshot-Based PDF Creation & Verification
# ---------------------------------------------------------------------------


def _load_caption_font(size: int = 15) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp TrueType font on Windows with safe fallback to Pillow's default font."""
    for font_path in (
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\calibri.ttf",
    ):
        if os.path.exists(font_path):
            try:
                return ImageFont.truetype(font_path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _compose_captioned_image(
    img: Image.Image,
    *,
    caption_lines: list[str],
) -> Image.Image:
    """Attach a crisp, clearly labeled metadata header above a screenshot image."""
    rgb = img.convert("RGB")
    if not caption_lines:
        return rgb

    font = _load_caption_font(size=14)
    is_ttf = isinstance(font, ImageFont.FreeTypeFont)
    line_height = 20 if is_ttf else 16
    pad_x = 14
    pad_y = 8
    header_height = pad_y * 2 + line_height * len(caption_lines) + 4

    width = max(rgb.width, 640)
    canvas = Image.new("RGB", (width, header_height + rgb.height), color=(255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    # Light neutral header background + bottom divider
    draw.rectangle([(0, 0), (width, header_height)], fill=(242, 245, 249))
    draw.line([(0, header_height - 1), (width, header_height - 1)], fill=(180, 190, 205), width=2)

    y = pad_y
    for line in caption_lines:
        text_to_draw = (
            line
            if is_ttf
            else line.encode("latin-1", errors="replace").decode("latin-1")
        )
        draw.text((pad_x, y), text_to_draw, fill=(20, 28, 40), font=font)
        y += line_height

    canvas.paste(rgb, (0, header_height))
    return canvas


def verify_screenshot_pdf(pdf_path: Path, *, min_pages: int = 1) -> int:
    """Verify that pdf_path exists, is nonempty, opens with pypdf, and has embedded images on every page."""
    if not pdf_path.exists() or not pdf_path.is_file():
        raise RuntimeError(f"PDF file does not exist: {pdf_path}")
    if pdf_path.stat().st_size <= 0:
        raise RuntimeError(f"PDF file is empty (0 bytes): {pdf_path}")

    with pdf_path.open("rb") as f:
        header = f.read(5)
    if header != b"%PDF-":
        raise RuntimeError(f"File is not a valid PDF (missing %PDF- header): {pdf_path}")

    reader = PdfReader(str(pdf_path))
    page_count = len(reader.pages)
    if page_count < min_pages:
        raise RuntimeError(
            f"PDF has {page_count} page(s), expected at least {min_pages}: {pdf_path}"
        )

    for idx, page in enumerate(reader.pages, start=1):
        has_images = False
        try:
            if len(page.images) > 0:
                has_images = True
        except Exception:
            pass
        if not has_images:
            resources = page.get("/Resources")
            if resources and "/XObject" in resources:
                has_images = True
        if not has_images:
            raise RuntimeError(
                f"PDF page {idx} does not contain an embedded screenshot image: {pdf_path}"
            )

    return page_count


def build_screenshot_pdf(
    image_paths: list[Path],
    target_pdf_path: Path,
    *,
    subject_raw: str,
    created_on_raw: str,
    employee_search_id: str,
    employee_name: str | None = None,
    position_id: str | None = None,
    temp_dir: Path,
) -> tuple[int, int]:
    """Embed one or more real PNG screenshots into a verified multi-page PDF.

    Returns (verified_byte_size, page_count).
    """
    if not image_paths:
        raise RuntimeError("Cannot build screenshot PDF without at least one captured screenshot.")

    total_pages = len(image_paths)
    composed_pages: list[Image.Image] = []
    try:
        for idx, img_path in enumerate(image_paths, start=1):
            if not img_path.exists() or img_path.stat().st_size <= 0:
                raise RuntimeError(f"Screenshot image missing or empty: {img_path}")
            with Image.open(img_path) as raw_img:
                raw_img.load()
                if raw_img.width < 20 or raw_img.height < 20:
                    raise RuntimeError(
                        f"Captured screenshot dimensions ({raw_img.width}x{raw_img.height}) are unreadable."
                    )
                emp_parts = [f"Search ID: {employee_search_id}"]
                if employee_name:
                    emp_parts.append(f"Employee: {employee_name}")
                if position_id:
                    emp_parts.append(f"Position ID: {position_id}")
                cont = f" | Page {idx} of {total_pages}" + (" (continued)" if idx > 1 else "")
                caption_lines = [
                    f"Metadata (Retained Row) | {' | '.join(emp_parts)}",
                    f"Subject: {subject_raw} | Created On: {created_on_raw}{cont}",
                ]
                composed_pages.append(_compose_captioned_image(raw_img, caption_lines=caption_lines))

        temp_dir.mkdir(parents=True, exist_ok=True)
        tmp_pdf = temp_dir / f"{target_pdf_path.stem}.tmp.pdf"
        if tmp_pdf.exists():
            tmp_pdf.unlink()

        first, rest = composed_pages[0], composed_pages[1:]
        first.save(
            str(tmp_pdf),
            format="PDF",
            save_all=True,
            append_images=rest,
            resolution=150.0,
        )

        page_count = verify_screenshot_pdf(tmp_pdf, min_pages=total_pages)
        target_pdf_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(tmp_pdf), str(target_pdf_path))
        verify_screenshot_pdf(target_pdf_path, min_pages=total_pages)
        return target_pdf_path.stat().st_size, page_count
    finally:
        for im in composed_pages:
            try:
                im.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Editable UTF-8 Text (.txt) Creation & Verification
# ---------------------------------------------------------------------------

TXT_DESCRIPTION_DIVIDER = "\n--- Description ---\n"


def _normalize_line_endings(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def verify_note_txt(
    txt_path: Path,
    *,
    expected_subject: str,
    expected_description: str | None = None,
    description_status: str = "extracted",
) -> None:
    """Verify .txt exists, is valid UTF-8, and contains the exact metadata and full Description."""
    if not txt_path.exists() or not txt_path.is_file():
        raise RuntimeError(f"Text file does not exist: {txt_path}")
    if txt_path.stat().st_size <= 0:
        raise RuntimeError(f"Text file is empty (0 bytes): {txt_path}")

    raw_content = txt_path.read_text(encoding="utf-8")
    norm_content = _normalize_line_endings(raw_content)

    if TXT_DESCRIPTION_DIVIDER not in norm_content:
        raise RuntimeError(f"Text file is missing '{TXT_DESCRIPTION_DIVIDER.strip()}' section: {txt_path}")

    header_part, desc_part = norm_content.split(TXT_DESCRIPTION_DIVIDER, 1)

    meta_map: dict[str, str] = {}
    for line in header_part.split("\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            meta_map[k.strip()] = v.strip()

    if expected_subject and meta_map.get("Subject", "") != expected_subject.strip():
        raise RuntimeError(
            f"TXT metadata Subject mismatch in {txt_path}: "
            f"expected '{expected_subject.strip()}', got '{meta_map.get('Subject', '')}'."
        )

    if description_status == "confirmed_blank":
        if meta_map.get("Description Extraction Status") != "confirmed_blank":
            raise RuntimeError(
                f"TXT file missing confirmed_blank metadata status: {txt_path}"
            )
        if desc_part != "":
            raise RuntimeError(
                f"TXT file for confirmed_blank note unexpectedly contains Description text: {txt_path}"
            )
        return

    if expected_description is not None:
        expected_norm = _normalize_line_endings(expected_description)
        if desc_part != expected_norm:
            raise RuntimeError(
                f"TXT Description text does not match extracted source verbatim in {txt_path} "
                f"(expected {len(expected_norm)} chars, got {len(desc_part)} chars)."
            )


def build_note_txt(
    target_txt_path: Path,
    *,
    employee_search_id: str,
    employee_name: str | None,
    position_id: str | None,
    subject_raw: str,
    created_on_raw: str,
    created_on_iso: str,
    created_by: str | None,
    note_identity: str,
    description_text: str,
    description_status: str,
    temp_dir: Path,
) -> int:
    """Generate a verified editable UTF-8 .txt file with metadata and verbatim Description text."""
    meta_lines = [
        f"Employee Search Identifier: {employee_search_id}",
        f"Employee Name: {employee_name or 'Not available'}",
        f"Position ID: {position_id or 'Not available'}",
        f"Subject: {subject_raw}",
        f"Created On: {created_on_raw}",
        f"Created On (ISO): {created_on_iso}",
        f"Created By: {created_by or 'Not available'}",
        f"Note Identity: {note_identity}",
        f"Description Extraction Status: {description_status}",
    ]
    norm_desc = _normalize_line_endings(description_text)
    body = "" if (description_status == "confirmed_blank" or norm_desc == "") else norm_desc
    full_payload = "\n".join(meta_lines) + TXT_DESCRIPTION_DIVIDER + body

    temp_dir.mkdir(parents=True, exist_ok=True)
    tmp_txt = temp_dir / f"{target_txt_path.stem}.tmp.txt"
    if tmp_txt.exists():
        tmp_txt.unlink()
    with tmp_txt.open("w", encoding="utf-8", newline="\n") as f:
        f.write(full_payload)

    verify_note_txt(
        tmp_txt,
        expected_subject=subject_raw,
        expected_description=norm_desc,
        description_status=description_status,
    )

    target_txt_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(str(tmp_txt), str(target_txt_path))
    verify_note_txt(
        target_txt_path,
        expected_subject=subject_raw,
        expected_description=norm_desc,
        description_status=description_status,
    )
    return target_txt_path.stat().st_size


# ---------------------------------------------------------------------------
# Playwright DOM Helpers (Frame-Aware, Read-Only, Scoped)
# ---------------------------------------------------------------------------


def _first_visible_in(locator: Locator, max_check: int = 12) -> Locator | None:
    """Return the first visible element among all matches (avoids hidden .first traps)."""
    try:
        cnt = min(locator.count(), max_check)
        for idx in range(cnt):
            cand = locator.nth(idx)
            try:
                if cand.is_visible():
                    return cand
            except Exception:
                continue
    except Exception:
        pass
    return None


def _get_active_scope(page: Page) -> Page | Frame:
    """Return the first frame (or main page) where Employee Notes controls are visible."""
    patterns = (
        re.compile(r"^\s*Search\s+for\s+people\s*$", re.I),
        re.compile(r"Select\s+a\s+filter\s+to\s+search\s+for\s+people", re.I),
        re.compile(r"Search\s+for\s+people", re.I),
    )
    candidates: list[Page | Frame] = [f for f in page.frames if f != page.main_frame] + [page]
    for scope in candidates:
        try:
            if _first_visible_in(scope.locator(".mdf-list-header, sdf-box.small-card--list-card"), max_check=4) is not None:
                return scope
            for pat in patterns:
                if _first_visible_in(scope.get_by_text(pat)) is not None:
                    return scope
            if _first_visible_in(scope.locator("table thead").filter(has_text=re.compile(r"Subject", re.I))) is not None:
                return scope
        except Exception:
            continue
    return page


def _is_ag_grid_loading(container: Locator) -> bool:
    """Return True if an ADP AG-Grid (<wfn-grid>) inside container is still loading rows."""
    try:
        loading_els = container.locator(
            ".ag-row-loading, .ag-loading, .ag-overlay-loading-center, sdf-busy-indicator"
        )
        if _first_visible_in(loading_els, max_check=4) is not None:
            return True
    except Exception:
        pass
    try:
        summary = container.locator("[data-ref='lbLastRowOnPage']").first
        if summary.count() > 0 and summary.is_visible() and summary.inner_text().strip() == "?":
            return True
    except Exception:
        pass
    return False


def _wait_for_ag_grid_ready(container: Locator, page: Page, timeout_ms: int) -> None:
    """Wait until AG-Grid loading indicators clear inside container."""
    deadline = time.monotonic() + (min(timeout_ms, 45_000) / 1000.0)
    while time.monotonic() < deadline:
        if not _is_adp_busy_visible(page) and not _is_ag_grid_loading(container):
            return
        page.wait_for_timeout(250)


def _is_adp_busy_visible(page: Page) -> bool:
    """Return True if ADP's fullscreen #shellBusyIndicator is visible in the page or any iframe."""
    scopes: list[Page | Frame] = [page] + [f for f in page.frames if f != page.main_frame]
    for sc in scopes:
        try:
            busy = sc.locator("#shellBusyIndicator, sdf-busy-indicator[fullscreen]")
            if _first_visible_in(busy, max_check=4) is not None:
                return True
        except Exception:
            continue
    return False


def _wait_for_adp_busy_indicator(
    page: Page,
    timeout_ms: int,
    *,
    allow_reload_recovery: bool = True,
) -> None:
    """Wait for ADP's fullscreen #shellBusyIndicator overlay to clear.

    If ADP's SPA route loader stalls with #shellBusyIndicator visible for >20s,
    performs one clean page.reload() recovery so the route finishes loading cleanly.
    """
    initial_wait_ms = min(timeout_ms, 20_000)
    deadline = time.monotonic() + (initial_wait_ms / 1000.0)
    while time.monotonic() < deadline:
        if not _is_adp_busy_visible(page):
            return
        page.wait_for_timeout(250)

    if not _is_adp_busy_visible(page):
        return

    if allow_reload_recovery:
        try:
            page.reload(wait_until="domcontentloaded", timeout=min(timeout_ms, 60_000))
        except Exception:
            pass
        recovery_deadline = time.monotonic() + (min(timeout_ms, 30_000) / 1000.0)
        while time.monotonic() < recovery_deadline:
            if not _is_adp_busy_visible(page):
                return
            page.wait_for_timeout(250)


def _wait_for_employee_notes_scope(page: Page, timeout_ms: int) -> Page | Frame:
    """Poll main page and all iframes until Employee Notes controls are visible."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    exact_re = re.compile(r"^\s*Search\s+for\s+people\s*$", re.I)
    filter_re = re.compile(r"Select\s+a\s+filter\s+to\s+search\s+for\s+people", re.I)
    while time.monotonic() < deadline:
        candidates: list[Page | Frame] = [f for f in page.frames if f != page.main_frame] + [page]
        for scope in candidates:
            try:
                if (
                    _first_visible_in(scope.get_by_text(exact_re)) is not None
                    or _first_visible_in(scope.get_by_text(filter_re)) is not None
                ):
                    return scope
            except Exception:
                continue
        page.wait_for_timeout(250)
    raise PlaywrightTimeoutError(
        f"Timed out after {timeout_ms}ms waiting for Employee Notes controls across "
        f"{len(page.frames)} frame(s) at URL '{page.url}'."
    )


def _is_authenticated_adp(page: Page) -> bool:
    """Return True if the ADP main navigation (People menu) is visible."""
    try:
        loc = page.get_by_role("button", name=ADP_PEOPLE_NAV_RE).first
        if loc.count() > 0 and loc.is_visible():
            return True
    except Exception:
        pass
    try:
        loc = page.get_by_role("link", name=ADP_PEOPLE_NAV_RE).first
        if loc.count() > 0 and loc.is_visible():
            return True
    except Exception:
        pass
    try:
        loc = page.locator("nav, header, [role='navigation']").get_by_text(ADP_PEOPLE_NAV_RE).first
        if loc.count() > 0 and loc.is_visible():
            return True
    except Exception:
        pass
    return False


def _is_login_screen_visible(page: Page) -> bool:
    """Detect whether the session expired back to an ADP login prompt."""
    for sel in ADP_USERNAME_SELECTORS + ADP_PASSWORD_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def _extract_control_text_verbatim(loc: Locator) -> tuple[str, str]:
    """Read full text verbatim from an input/textarea, Stencil sdf-input/sdf-textarea, or static container.

    Returns (text, extraction_status) where extraction_status is 'extracted' or 'confirmed_blank'.
    """
    tag = loc.evaluate("el => (el.tagName || '').toLowerCase()")
    if tag in {"textarea", "input"}:
        val = loc.input_value()
        return ("", "confirmed_blank") if val == "" else (val, "extracted")

    extracted = loc.evaluate(
        """el => {
            const inner = (el.querySelector && el.querySelector('textarea, input'))
                || (el.shadowRoot && el.shadowRoot.querySelector('textarea, input'));
            if (inner && typeof inner.value === 'string') {
                return { kind: 'control', value: inner.value };
            }
            if (typeof el.value === 'string') {
                return { kind: 'control', value: el.value };
            }
            const text = (typeof el.innerText === 'string') ? el.innerText : (el.textContent || '');
            return { kind: 'static', value: text };
        }"""
    )
    if not extracted or extracted.get("value") is None:
        raise ActionExecutionError("Description container returned null text.")
    text = str(extracted["value"])
    if extracted.get("kind") == "control":
        return ("", "confirmed_blank") if text == "" else (text, "extracted")
    return ("", "confirmed_blank") if text.strip() == "" else (text, "extracted")


def _compute_details_clip_box(
    page: Page,
    panel: Locator,
    desc_locator: Locator | None,
) -> dict[str, float] | None:
    """Align the Details panel in the viewport and compute the exact white-drawer clip box.

    Excludes the left dimmed overlay, top ADP shell bar, and background notes rows underneath,
    matching the cropped Details panel reference image (from '← Back' down to 'Save / Cancel').
    """
    try:
        # 1. Reset internal drawer scroll and align '← Back' / 'Details' near top of viewport
        try:
            panel.evaluate(
                """el => {
                    el.scrollTop = 0;
                    if (el.shadowRoot) {
                        for (const n of el.shadowRoot.querySelectorAll('*')) {
                            if (n.scrollTop) n.scrollTop = 0;
                        }
                    }
                }"""
            )
        except Exception:
            pass

        back_re = re.compile(r"Back\s*$", re.I)
        back_el = (
            _first_visible_in(panel.get_by_role("link", name=back_re))
            or _first_visible_in(panel.get_by_role("button", name=back_re))
            or _first_visible_in(panel.locator("sdf-link, a, button, [role='link'], [role='button']").filter(has_text=back_re))
            or _first_visible_in(panel.get_by_text(back_re))
        )
        details_hdr = (
            _first_visible_in(panel.get_by_role("heading", name=re.compile(r"^\s*Details\s*$", re.I)))
            or _first_visible_in(panel.get_by_text(re.compile(r"^\s*Details\s*$", re.I)))
        )

        top_anchor_el = back_el or details_hdr
        if top_anchor_el is not None:
            box0 = top_anchor_el.bounding_box()
            if box0 is None or box0["y"] < 6 or box0["y"] > 380:
                try:
                    page.evaluate("window.scrollTo(0, 0)")
                except Exception:
                    pass
                try:
                    top_anchor_el.scroll_into_view_if_needed(timeout=3_000)
                except Exception:
                    pass
                page.wait_for_timeout(120)
        else:
            panel.scroll_into_view_if_needed(timeout=3_000)

        vp = page.viewport_size or page.evaluate(
            "() => ({ width: window.innerWidth || 1440, height: window.innerHeight || 900 })"
        )
        vp_w = float(vp["width"])
        vp_h = float(vp["height"])

        panel_box = panel.bounding_box()
        if not panel_box:
            return None

        # 2. Inspect panel + open shadow roots for the white right-hand drawer surface
        surface_info = panel.evaluate(
            """el => {
                const elRect = el.getBoundingClientRect();
                const vw = window.innerWidth || document.documentElement.clientWidth || 1440;
                const candidates = [];
                function visit(node) {
                    if (!node || node.nodeType !== 1) return;
                    const r = node.getBoundingClientRect();
                    if (r.width >= 260 && r.height >= 160) {
                        const cs = window.getComputedStyle(node);
                        const bg = cs.backgroundColor || '';
                        const m = bg.match(/rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([0-9.]+))?\\s*\\)/i);
                        const alpha = m && m[4] !== undefined ? parseFloat(m[4]) : (m ? 1 : 0);
                        const isWhite = m && alpha > 0.85 && parseInt(m[1]) >= 235 && parseInt(m[2]) >= 235 && parseInt(m[3]) >= 235;
                        const txt = (node.innerText || (node.shadowRoot && node.shadowRoot.innerText) || '');
                        const hasAllDetails = /Details/i.test(txt) && /Subject/i.test(txt) && /Description/i.test(txt);
                        const hasBgPage = /Field\\s+Selector|Select\\s+a\\s+filter|Tax\\s+ID/i.test(txt);
                        if (isWhite && hasAllDetails && !hasBgPage) {
                            candidates.push({
                                x: r.left,
                                y: r.top,
                                width: r.width,
                                height: r.height,
                                isSubWidth: r.width < vw * 0.92
                            });
                        }
                    }
                    if (node.shadowRoot) {
                        for (const c of node.shadowRoot.children) visit(c);
                    }
                    for (const c of node.children) visit(c);
                }
                visit(el);
                const sub = candidates.filter(c => c.isSubWidth);
                const pool = sub.length > 0 ? sub : candidates;
                if (pool.length === 0) return { elRect, surface: null };
                pool.sort((a, b) => a.width - b.width);
                return { elRect, surface: pool[0] };
            }"""
        )

        # Translate frame-local rect to top-level page viewport coordinates
        el_rect = surface_info.get("elRect") or {"x": panel_box["x"], "y": panel_box["y"]}
        off_x = panel_box["x"] - float(el_rect.get("x", 0.0))
        off_y = panel_box["y"] - float(el_rect.get("y", 0.0))

        surface = surface_info.get("surface")
        surface_page: dict[str, float] | None = None
        if surface:
            surface_page = {
                "x": float(surface["x"]) + off_x,
                "y": float(surface["y"]) + off_y,
                "width": float(surface["width"]),
                "height": float(surface["height"]),
            }

        # 3. Measure actual inner control boxes (already in top-level page coordinates)
        subj_el = _first_visible_in(
            panel.locator(
                "[data-testid='details-subject'], "
                "sdf-input input:not([placeholder*='Search' i]), "
                "input[name*='subject' i], "
                "input[type='text']:not([placeholder*='Search' i]):not([data-id='mdf-searchbox-id'])"
            )
        )
        action_btns = panel.locator("sdf-button, button").filter(
            has_text=re.compile(r"^\s*(Save|Save\s+and\s+add\s+another|Cancel)\s*$", re.I)
        )

        control_boxes: list[dict[str, float]] = []
        for loc_item in (back_el, details_hdr, subj_el, desc_locator):
            if loc_item is not None:
                try:
                    b = loc_item.bounding_box()
                    if b and b["width"] > 0 and b["height"] > 0:
                        control_boxes.append(b)
                except Exception:
                    continue

        btn_boxes: list[dict[str, float]] = []
        try:
            for bi in range(min(action_btns.count(), 6)):
                b = action_btns.nth(bi).bounding_box()
                if b and b["width"] > 0 and b["height"] > 0:
                    btn_boxes.append(b)
        except Exception:
            pass

        all_boxes = control_boxes + btn_boxes
        if not all_boxes and not surface_page:
            return None

        # Horizontal bounds: prefer white drawer surface when narrower than full screen; else tight padding around controls
        if surface_page and surface_page["width"] < vp_w * 0.92:
            left_x = max(0.0, surface_page["x"])
            right_x = min(vp_w, surface_page["x"] + surface_page["width"])
            if all_boxes:
                left_x = max(0.0, min(left_x, min(b["x"] for b in all_boxes) - 16.0))
                right_x = min(vp_w, max(right_x, max(b["x"] + b["width"] for b in all_boxes) + 16.0))
        elif all_boxes:
            left_x = max(0.0, min(b["x"] for b in all_boxes) - 24.0)
            right_x = min(vp_w, max(b["x"] + b["width"] for b in all_boxes) + 24.0)
        else:
            left_x = max(0.0, panel_box["x"])
            right_x = min(vp_w, panel_box["x"] + panel_box["width"])

        # Vertical top: just above '← Back' / 'Details'
        top_candidates: list[float] = []
        for top_loc in (back_el, details_hdr):
            if top_loc is not None:
                try:
                    tb = top_loc.bounding_box()
                    if tb:
                        top_candidates.append(tb["y"] - 16.0)
                except Exception:
                    pass
        if top_candidates:
            top_y = max(0.0, min(top_candidates))
            if surface_page and surface_page["y"] >= 0:
                top_y = max(surface_page["y"], top_y) if top_y < surface_page["y"] else top_y
        elif surface_page:
            top_y = max(0.0, surface_page["y"])
        else:
            top_y = max(0.0, panel_box["y"])

        # Vertical bottom: 28px below Save/Cancel row (or Description box), never extending into background rows
        bottom_candidates: list[float] = []
        for b in btn_boxes:
            bottom_candidates.append(b["y"] + b["height"] + 28.0)
        if desc_locator is not None:
            try:
                db = desc_locator.bounding_box()
                if db:
                    bottom_candidates.append(db["y"] + db["height"] + 28.0)
            except Exception:
                pass
        if bottom_candidates:
            bottom_y = min(vp_h, max(bottom_candidates))
        elif surface_page:
            bottom_y = min(vp_h, surface_page["y"] + surface_page["height"])
        else:
            bottom_y = min(vp_h, panel_box["y"] + panel_box["height"])

        width = right_x - left_x
        height = bottom_y - top_y
        if width < 180 or height < 120:
            return None

        return {
            "x": round(left_x, 1),
            "y": round(top_y, 1),
            "width": round(width, 1),
            "height": round(height, 1),
        }
    except Exception:
        return None


def capture_details_panel_screenshots(
    panel: Locator,
    desc_locator: Locator | None,
    temp_dir: Path,
    note_key: str,
) -> list[Path]:
    """Capture clipped PNG screenshot(s) of ONLY the white Details panel, scrolling internally if needed."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    page = panel.page
    clip_box = _compute_details_clip_box(page, panel, desc_locator)

    # Check if the Description control itself has internal vertical overflow (scrollHeight > clientHeight)
    # Note: never treat the outer full-page wrapper as scroll_target so we don't scroll background rows
    scroll_target: Locator | None = None
    scroll_info: dict[str, int] = {"scrollHeight": 0, "clientHeight": 0}

    if desc_locator is not None:
        try:
            metrics = desc_locator.evaluate(
                """el => {
                    const target = (el.tagName && el.tagName.toLowerCase() === 'textarea')
                        ? el
                        : ((el.querySelector && el.querySelector('textarea'))
                            || (el.shadowRoot && el.shadowRoot.querySelector('textarea'))
                            || el);
                    return {
                        scrollHeight: Math.ceil(target.scrollHeight || 0),
                        clientHeight: Math.ceil(target.clientHeight || 0),
                        scrollTop: Math.ceil(target.scrollTop || 0)
                    };
                }"""
            )
            if metrics["scrollHeight"] > metrics["clientHeight"] + 4 and metrics["clientHeight"] > 20:
                scroll_target = desc_locator
                scroll_info = metrics
        except Exception:
            pass

    def _take_shot(dest: Path) -> None:
        if clip_box is not None:
            page.screenshot(path=str(dest), clip=clip_box)
        else:
            panel.screenshot(path=str(dest))

    captured: list[Path] = []
    if scroll_target is None:
        img_path = temp_dir / f"{note_key}_p01.png"
        _take_shot(img_path)
        captured.append(img_path)
        return captured

    # Capture sequential readable sections with ~15% overlap; never edit control value
    total_h = scroll_info["scrollHeight"]
    view_h = scroll_info["clientHeight"]
    step = max(20, int(view_h * 0.85))
    offsets: list[int] = [0]
    pos = step
    while pos + view_h < total_h and len(offsets) < MAX_SCROLL_PAGES - 1:
        offsets.append(pos)
        pos += step
    last_offset = max(0, total_h - view_h)
    if last_offset > offsets[-1]:
        offsets.append(last_offset)

    try:
        for idx, offset in enumerate(offsets, start=1):
            scroll_target.evaluate(
                """(el, y) => {
                    const target = (el.tagName && el.tagName.toLowerCase() === 'textarea')
                        ? el
                        : ((el.querySelector && el.querySelector('textarea'))
                            || (el.shadowRoot && el.shadowRoot.querySelector('textarea'))
                            || el);
                    target.scrollTop = y;
                }""",
                offset,
            )
            page.wait_for_timeout(80)
            img_path = temp_dir / f"{note_key}_p{idx:02d}.png"
            _take_shot(img_path)
            captured.append(img_path)
    finally:
        try:
            scroll_target.evaluate(
                """el => {
                    const target = (el.tagName && el.tagName.toLowerCase() === 'textarea')
                        ? el
                        : ((el.querySelector && el.querySelector('textarea'))
                            || (el.shadowRoot && el.shadowRoot.querySelector('textarea'))
                            || el);
                    target.scrollTop = 0;
                }"""
            )
        except Exception:
            pass

    return captured


# ---------------------------------------------------------------------------
# Registered ADP Adapters
# ---------------------------------------------------------------------------


def adp_submit_credentials(step, ctx: ActionContext) -> ActionOutcome:
    """Complete ADP login or reuse an already-authenticated / remembered-user session."""
    page = ctx.page

    # Poll until one of: (a) already authenticated ('People' nav), (b) username step, or (c) password-only step
    username_input: Locator | None = None
    password_only_input: Locator | None = None
    deadline = time.monotonic() + (ctx.element_timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        if _is_authenticated_adp(page) or "employeenotes" in (page.url or "").lower():
            return ActionOutcome(
                message="Reused saved authenticated ADP session; skipped login and OTP.",
                skipped=True,
            )
        for sel in ADP_USERNAME_SELECTORS:
            cand = _first_visible_in(page.locator(sel), max_check=3)
            if cand is not None:
                username_input = cand
                break
        if username_input is not None:
            break

        for sel in ADP_PASSWORD_SELECTORS:
            cand = _first_visible_in(page.locator(sel), max_check=3)
            if cand is not None:
                password_only_input = cand
                break
        if password_only_input is not None:
            break
        page.wait_for_timeout(250)

    if _is_authenticated_adp(page) or "employeenotes" in (page.url or "").lower():
        return ActionOutcome(
            message="Reused saved authenticated ADP session; skipped login and OTP.",
            skipped=True,
        )

    if username_input is not None:
        try:
            if username_input.is_editable():
                username_input.fill(ctx.credentials.username, timeout=ctx.element_timeout_ms)
        except Exception:
            username_input.fill(ctx.credentials.username, timeout=ctx.element_timeout_ms)

        # Optionally tick 'Remember user ID' on the ADP sign-in page (only if not already checked)
        remember_flag = str(step.params.get("remember_user_id", "true")).strip().lower() in {"true", "1", "yes"}
        if remember_flag:
            remember_re = re.compile(r"Remember\s+user\s+ID", re.I)
            try:
                checkbox = _first_visible_in(page.get_by_role("checkbox", name=remember_re)) or _first_visible_in(
                    page.get_by_label(remember_re)
                )
                if checkbox is not None:
                    if not checkbox.is_checked():
                        try:
                            checkbox.check(timeout=ctx.element_timeout_ms)
                        except Exception:
                            checkbox.click(timeout=ctx.element_timeout_ms)
                else:
                    label = _first_visible_in(page.locator("label, sdf-checkbox").filter(has_text=remember_re))
                    if label is not None:
                        is_checked = label.evaluate(
                            """el => {
                                const inp = el.querySelector('input[type=checkbox]')
                                    || (el.shadowRoot && el.shadowRoot.querySelector('input[type=checkbox]'));
                                if (inp) return !!inp.checked;
                                const a = el.getAttribute('aria-checked') || el.getAttribute('checked');
                                return a === 'true' || a === '' ;
                            }"""
                        )
                        if not is_checked:
                            label.click(timeout=ctx.element_timeout_ms)
            except Exception:
                pass  # Non-critical convenience option; never block login

        # Check whether password field is already visible on the same page
        password_visible = any(
            _first_visible_in(page.locator(sel), max_check=2) is not None for sel in ADP_PASSWORD_SELECTORS
        )
        if not password_visible:
            next_btn = _first_visible_in(page.get_by_role("button", name=ADP_NEXT_BUTTON_RE)) or _first_visible_in(
                page.locator("button[type='submit'], input[type='submit']")
            )
            if next_btn is None:
                raise ActionExecutionError("Could not locate 'Next' button on ADP sign-in page.")
            next_btn.click(timeout=ctx.element_timeout_ms)
            page.wait_for_timeout(500)

    password_input = password_only_input or find_first_visible(
        page, ADP_PASSWORD_SELECTORS, ctx.element_timeout_ms, "ADP password input"
    )
    password_input.fill(ctx.credentials.password, timeout=ctx.element_timeout_ms)

    submit_btn = _first_visible_in(page.get_by_role("button", name=ADP_SIGN_IN_BUTTON_RE)) or _first_visible_in(
        page.locator("button[type='submit'], input[type='submit']")
    )
    if submit_btn is None:
        raise ActionExecutionError("Could not locate 'Sign In' button on ADP password page.")
    submit_btn.click(timeout=ctx.element_timeout_ms)

    # Wait briefly so if trusted-device cookies skip MFA/OTP, 'People' is already visible before Step 3
    auth_quick_deadline = time.monotonic() + 4.0
    while time.monotonic() < auth_quick_deadline:
        if _is_authenticated_adp(page):
            break
        page.wait_for_timeout(250)

    return ActionOutcome(
        message="Submitted ADP credentials; continuing (or awaiting manual MFA/OTP only if requested)."
    )


def adp_open_employee_notes(step, ctx: ActionContext) -> ActionOutcome:
    """Open People -> Employee Notes under Personal Information and wait for page readiness."""
    page = ctx.page

    # Wait for any initial fullscreen ADP shell spinner before interacting
    _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms)

    # Idempotency: if already on Employee Notes URL or 'Search for people' is already visible, do not re-click People
    if "employeenotes" in (page.url or "").lower():
        _wait_for_employee_notes_scope(page, timeout_ms=ctx.navigation_timeout_ms)
        _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms)
        return ActionOutcome(message="Already on Employee Notes page; ready.", skipped=True)

    try:
        _wait_for_employee_notes_scope(page, timeout_ms=1500)
        _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms)
        return ActionOutcome(message="Employee Notes page is already loaded and ready.", skipped=True)
    except PlaywrightTimeoutError:
        pass

    # Click People in main navigation
    people_btn = page.get_by_role("button", name=ADP_PEOPLE_NAV_RE).first
    if people_btn.count() == 0:
        people_btn = page.get_by_role("link", name=ADP_PEOPLE_NAV_RE).first
    if people_btn.count() == 0:
        people_btn = page.locator("nav, header, [role='navigation']").get_by_text(ADP_PEOPLE_NAV_RE).first
    people_btn.wait_for(state="visible", timeout=ctx.element_timeout_ms)
    people_btn.click(timeout=ctx.element_timeout_ms)

    # Click Employee Notes (under Personal Information)
    emp_notes_link = page.get_by_role("link", name=ADP_EMPLOYEE_NOTES_RE).first
    if emp_notes_link.count() == 0:
        emp_notes_link = page.get_by_role("menuitem", name=ADP_EMPLOYEE_NOTES_RE).first
    if emp_notes_link.count() == 0:
        emp_notes_link = page.get_by_text(ADP_EMPLOYEE_NOTES_RE).first
    emp_notes_link.wait_for(state="visible", timeout=ctx.element_timeout_ms)
    emp_notes_link.click(timeout=ctx.element_timeout_ms)

    # Wait across main page and all child iframes for Employee Notes controls and fullscreen spinner to clear
    _wait_for_employee_notes_scope(page, timeout_ms=ctx.navigation_timeout_ms)
    _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms)
    return ActionOutcome(message="Employee Notes page is loaded and ready.")


def adp_select_all_employees_filter(step, ctx: ActionContext) -> ActionOutcome:
    """Select 'all employees' from 'Select a filter to search for people' without editing saved filters."""
    page = ctx.page
    _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms, allow_reload_recovery=True)
    scope = _wait_for_employee_notes_scope(page, timeout_ms=ctx.element_timeout_ms)
    filter_value = ctx.resolve_text(str(step.params.get("people_filter", "{input.people_filter}"))).strip()
    filter_label_re = re.compile(r"Select\s+a\s+filter\s+to\s+search\s+for\s+people", re.I)
    filter_val_re = re.compile(rf"^\s*{re.escape(filter_value)}\s*$", re.I)

    # 1. Try direct label-associated control (native <select> or custom combobox/button)
    opened = False
    labeled = scope.get_by_label(filter_label_re).first
    if labeled.count() > 0 and labeled.is_visible():
        tag = labeled.evaluate("el => (el.tagName || '').toLowerCase()")
        if tag == "select":
            labeled.select_option(label=filter_value, timeout=ctx.element_timeout_ms)
            page.wait_for_timeout(400)
            return ActionOutcome(message=f"Selected people filter '{filter_value}'.")
        try:
            if filter_val_re.match(labeled.inner_text().strip()):
                return ActionOutcome(message=f"People filter is already '{filter_value}'.", skipped=True)
        except Exception:
            pass
        labeled.click(timeout=ctx.element_timeout_ms)
        opened = True

    # 2. Try combobox or interactive control inside the same container as the label text
    if not opened:
        label_el = _first_visible_in(scope.get_by_text(filter_label_re))
        if label_el is None:
            label_el = scope.get_by_text(filter_label_re).first
            label_el.wait_for(state="visible", timeout=ctx.element_timeout_ms)
        container = label_el.locator("xpath=..")
        trigger_candidates = [
            _first_visible_in(container.locator("select")),
            _first_visible_in(container.locator("sdf-select, [role='combobox'], [aria-haspopup='listbox'], [aria-haspopup='true']")),
            _first_visible_in(container.locator("button, [role='button'], input[readonly], [class*='select' i], [class*='dropdown' i]")),
            _first_visible_in(scope.get_by_role("combobox", name=filter_label_re)),
            _first_visible_in(
                scope.locator("button, [role='combobox'], [role='button'], sdf-select").filter(
                    has_text=re.compile(r"status\s+is\s+active|all\s+employees", re.I)
                )
            ),
        ]
        for cand in trigger_candidates:
            if cand is None:
                continue
            try:
                tag = cand.evaluate("el => (el.tagName || '').toLowerCase()")
                if tag == "select":
                    cand.select_option(label=filter_value, timeout=ctx.element_timeout_ms)
                    page.wait_for_timeout(400)
                    return ActionOutcome(message=f"Selected people filter '{filter_value}'.")
                txt = (cand.inner_text() or "").strip()
                if filter_val_re.match(txt):
                    return ActionOutcome(message=f"People filter is already '{filter_value}'.", skipped=True)
                cand.click(timeout=ctx.element_timeout_ms)
                opened = True
                break
            except Exception:
                continue

    if not opened:
        raise ActionExecutionError(
            "Could not locate clickable dropdown control for 'Select a filter to search for people'."
        )

    # 3. Select 'all employees' option (popup may render inside the iframe or in the top-level page)
    option_scopes: list[Page | Frame] = [scope] if scope == page else [scope, page]
    deadline = time.monotonic() + (ctx.element_timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for opt_scope in option_scopes:
            for opt in (
                _first_visible_in(opt_scope.get_by_role("option", name=filter_val_re)),
                _first_visible_in(opt_scope.get_by_role("menuitem", name=filter_val_re)),
                _first_visible_in(
                    opt_scope.locator("li, [role='option'], [role='menuitem'], a, button, span, div").filter(
                        has_text=filter_val_re
                    )
                ),
            ):
                if opt is None:
                    continue
                try:
                    opt.click(timeout=ctx.element_timeout_ms)
                    page.wait_for_timeout(400)
                    # Ensure the filter dropdown popup is dismissed so it cannot obscure 'Search for people'
                    try:
                        if _first_visible_in(opt_scope.get_by_text(re.compile(r"^\s*Standard\s+Filters\s*$", re.I))) is not None:
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(300)
                    except Exception:
                        pass
                    return ActionOutcome(message=f"Selected people filter '{filter_value}'.")
                except Exception:
                    continue
        page.wait_for_timeout(200)

    raise ActionExecutionError(
        f"Opened people filter dropdown, but option '{filter_value}' did not appear."
    )


def _wait_first_visible_any(
    page: Page,
    locators: list[Locator],
    timeout_ms: int,
    description: str,
) -> Locator:
    """Poll multiple candidate locators until any visible match appears."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for loc in locators:
            found = _first_visible_in(loc)
            if found is not None:
                return found
        page.wait_for_timeout(200)
    raise PlaywrightTimeoutError(f"Timed out after {timeout_ms}ms waiting for {description}.")


def _locate_people_search_dialog(scope: Page | Frame, page: Page, timeout_ms: int) -> Locator:
    """Locate the visible Search for People dialog once its body ('By Position') has rendered."""
    scopes: list[Page | Frame] = [scope] if scope == page else [scope, page]
    by_pos_re = re.compile(r"By\s+Position", re.I)
    search_name_re = re.compile(r"Search\s+by\s+name|Display\s+Results", re.I)
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for sc in scopes:
            for cand in (
                _first_visible_in(sc.get_by_role("dialog").filter(has_text=by_pos_re)),
                _first_visible_in(
                    sc.locator(
                        "sdf-dialog, sdf-modal, sdf-drawer, [role='dialog'], .modal, [data-testid='people-search-dialog']"
                    ).filter(has_text=by_pos_re)
                ),
                _first_visible_in(
                    sc.locator("div, section, aside, form").filter(has_text=by_pos_re).filter(
                        has_text=search_name_re
                    )
                ),
            ):
                if cand is not None:
                    return cand
        page.wait_for_timeout(200)
    raise PlaywrightTimeoutError(
        f"Timed out after {timeout_ms}ms waiting for 'Search for People' dialog ('By Position' control)."
    )


def _name_tokens(value: str | None) -> set[str]:
    if not value:
        return set()
    return {tok for tok in re.findall(r"[a-z0-9]+", value.casefold()) if len(tok) >= 2}


def _names_match_flexibly(name_a: str | None, name_b: str | None) -> bool:
    """Compare ADP names across 'Last, First' and 'First Middle Last' formats."""
    if not name_a or not name_b:
        return True
    if normalize_text(name_a) == normalize_text(name_b):
        return True
    toks_a = _name_tokens(name_a)
    toks_b = _name_tokens(name_b)
    if not toks_a or not toks_b:
        return True
    smaller, larger = (toks_a, toks_b) if len(toks_a) <= len(toks_b) else (toks_b, toks_a)
    return smaller.issubset(larger)


def _extract_selected_employee_card(scope: Page | Frame) -> tuple[str | None, str | None]:
    """Read live employee name and Position ID from the compact selected employee card."""
    # 1. Explicit testid/class container (mock fixture)
    mock_card = _first_visible_in(
        scope.locator(
            "[data-testid='selected-employee-card'], .selected-employee-card, [aria-label*='Selected Employee' i]"
        )
    )
    if mock_card is not None:
        try:
            name_el = _first_visible_in(
                mock_card.locator("[data-testid='selected-employee-name'], .employee-name, h2, h3")
            )
            pos_el = _first_visible_in(
                mock_card.locator("[data-testid='selected-position-id'], .position-id")
            )
            emp_name = name_el.inner_text().strip() if name_el is not None else None
            pos_id = pos_el.inner_text().strip() if pos_el is not None else None
            if pos_id:
                pos_id = re.sub(r"^\s*Position\s*ID\s*:\s*", "", pos_id, flags=re.I).strip()
            return emp_name or None, pos_id or None
        except Exception:
            return None, None

    # 2. Live ADP compact employee card: walk up from the 'Position ID' label to the smallest
    #    card container that holds 'Position ID' + 'Hire Date', stopping before outer page wrappers
    #    (which contain 'Field Selector', 'Select a filter', or 'Add note').
    try:
        pos_label = _first_visible_in(scope.get_by_text(re.compile(r"^\s*Position\s+ID\s*$", re.I)))
        if pos_label is None:
            return None, None
        info = pos_label.evaluate(
            """el => {
                let cur = el.parentElement;
                let card = null;
                while (cur && cur !== document.body) {
                    const txt = cur.innerText || '';
                    if (/Field\\s+Selector|Select\\s+a\\s+filter|Add\\s+note/i.test(txt)) {
                        break;
                    }
                    if (/Position\\s+ID/i.test(txt) && /Hire\\s+Date|Tax\\s+ID/i.test(txt)) {
                        card = cur;
                        // Keep walking only while we haven't captured the employee name on the left side of the card
                        const lines = txt.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
                        if (lines.length >= 5 && !/^Position\\s+ID$/i.test(lines[0])) {
                            break;
                        }
                    }
                    cur = cur.parentElement;
                }
                if (!card) return null;
                const lines = (card.innerText || '')
                    .split(/\\r?\\n/)
                    .map(s => s.trim())
                    .filter(Boolean);
                let posId = null;
                for (let i = 0; i < lines.length; i++) {
                    if (/^Position\\s*ID$/i.test(lines[i]) && i + 1 < lines.length) {
                        posId = lines[i + 1];
                        break;
                    }
                    const m = lines[i].match(/^Position\\s*ID\\s*:\\s*(\\S+)/i);
                    if (m) {
                        posId = m[1];
                        break;
                    }
                }
                const ignore = /^(Active|Terminated|Inactive|Leave|Position\\s*ID|Tax\\s*ID.*|Hire\\s*Date)$/i;
                let empName = null;
                for (const ln of lines) {
                    if (!ignore.test(ln) && ln.length >= 3 && !/^XXX-/i.test(ln)) {
                        empName = ln;
                        break;
                    }
                }
                return { empName, posId };
            }"""
        )
        if not info:
            return None, None
        return (info.get("empName") or None), (info.get("posId") or None)
    except Exception:
        return None, None


def adp_search_and_select_employee(step, ctx: ActionContext) -> ActionOutcome:
    """Search for one employee by exact search identifier (By Position) and verify selection."""
    page = ctx.page
    _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms, allow_reload_recovery=False)
    scope = _wait_for_employee_notes_scope(page, timeout_ms=ctx.element_timeout_ms)
    emp_search_id = ctx.resolve_text(
        str(step.params.get("employee_search_identifier", "{input.employee_search_identifier}"))
    ).strip()
    display_results = ctx.resolve_text(
        str(step.params.get("display_results", "{input.display_results}"))
    ).strip()
    expected_name = (ctx.inputs.get("expected_employee_name") or "").strip() or None
    expected_pos_id = (ctx.inputs.get("expected_position_id") or "").strip() or None

    # Open 'Search for people' dialog (use exact ^...$ match so we never match 'Select a filter to search for people')
    exact_search_people_re = re.compile(r"^\s*Search\s+for\s+people\s*$", re.I)
    search_people_btn = (
        _first_visible_in(scope.get_by_role("link", name=exact_search_people_re))
        or _first_visible_in(scope.get_by_role("button", name=exact_search_people_re))
        or _first_visible_in(
            scope.locator("a, button, sdf-link, sdf-button").filter(has_text=exact_search_people_re)
        )
        or _first_visible_in(scope.get_by_text(exact_search_people_re))
    )
    if search_people_btn is None:
        raise ActionExecutionError("Could not locate visible 'Search for people' link/button.")
    search_people_btn.click(timeout=ctx.element_timeout_ms)

    dialog = _locate_people_search_dialog(scope, page, ctx.element_timeout_ms)

    # Select 'By Position' under Display Results inside the dialog
    by_pos_re = re.compile(rf"^\s*{re.escape(display_results)}\s*$", re.I)
    by_pos = _wait_first_visible_any(
        page,
        [
            dialog.get_by_label(by_pos_re),
            dialog.get_by_role("radio", name=re.compile(re.escape(display_results), re.I)),
            dialog.locator("sdf-radio, label, span").filter(has_text=by_pos_re),
            dialog.get_by_text(by_pos_re),
        ],
        timeout_ms=ctx.element_timeout_ms,
        description=f"'{display_results}' option inside Search for People dialog",
    )
    by_pos.click(timeout=ctx.element_timeout_ms)
    page.wait_for_timeout(400)

    # Scoped strictly to the dialog's search input (live ADP: <sdf-search id="searchForPeopleByName">, label: 'Search by name')
    search_input = _wait_first_visible_any(
        page,
        [
            dialog.locator("#searchForPeopleByName input"),
            dialog.get_by_label(re.compile(r"Search\s+by\s+name", re.I)),
            dialog.get_by_placeholder(re.compile(r"Search\s+by\s+name", re.I)),
            dialog.locator("sdf-search input, input[type='search'], input[type='text']"),
        ],
        timeout_ms=ctx.element_timeout_ms,
        description="'Search by name' input inside Search for People dialog",
    )
    search_input.click(timeout=ctx.element_timeout_ms)
    search_input.fill("", timeout=ctx.element_timeout_ms)
    # Type character-by-character so Stencil <sdf-search debounce-time="250"> fires all native input events
    search_input.press_sequentially(emp_search_id, delay=35)

    # Trigger search inside dialog (explicit Search button, sdf-search magnifier button, or Enter)
    dialog_search_btn = _first_visible_in(
        dialog.get_by_role("button", name=re.compile(r"^\s*Search\s*$", re.I))
    ) or _first_visible_in(
        dialog.locator(
            "#searchForPeopleByName button[aria-label*='search' i], "
            "#searchForPeopleByName sdf-icon-button[icon*='search' i]"
        )
    )
    if dialog_search_btn is not None:
        dialog_search_btn.click(timeout=ctx.element_timeout_ms)
    else:
        search_input.press("Enter", timeout=ctx.element_timeout_ms)

    # Give <sdf-search debounce-time="250"> time to start the query, then wait for AG-Grid Loading... to finish
    page.wait_for_timeout(800)
    _wait_for_ag_grid_ready(dialog, page, ctx.navigation_timeout_ms)

    # Use explicit mock results container if present; otherwise search the full dialog
    # (never pick the first [role='rowgroup'], which is the table header rowgroup in ARIA grids)
    results_container = (
        _first_visible_in(dialog.locator("[data-testid='people-search-results'], .people-search-results"))
        or dialog
    )

    # Check if the results container explicitly carries a data-query attribute matching our query
    query_attr = results_container.get_attribute("data-query")
    if query_attr is not None and query_attr.strip() != emp_search_id:
        raise ActionExecutionError(
            f"People search results still reflect stale query '{query_attr}' instead of '{emp_search_id}'."
        )

    # Gather result links inside the results container (exclude dialog chrome links like 'Apply more filters')
    excluded_link_texts = {
        "apply more filters",
        "create a filter",
        "cancel",
        "use this filter",
        "name",
        "status",
        "position id",
        "job title",
        "rate type",
    }
    visible_results: list[tuple[Locator, str, str | None]] = []

    # Wait for at least 1 employee result link or a confirmed post-loading '0 results'
    search_started = time.monotonic()
    zero_since: float | None = None
    wait_deadline = search_started + max(30.0, min(ctx.element_timeout_ms / 1000.0, 45.0))
    while time.monotonic() < wait_deadline:
        # Never evaluate results or '0 results' while AG-Grid is still showing 'Loading...' / '1 to ? of More'
        if _is_ag_grid_loading(dialog) or _is_adp_busy_visible(page):
            zero_since = None
            page.wait_for_timeout(300)
            continue

        result_items = results_container.locator(
            "a[data-testid='employee-result-link'], "
            "[col-id='name'] a, [col-id='name'] sdf-link, [col-id='name'] [role='link'], [col-id='name'] button, "
            "tbody tr a, tbody tr sdf-link, tbody tr [role='link'], "
            "[role='cell'] a, [role='cell'] sdf-link, [role='cell'] [role='link'], "
            "[role='gridcell'] a, [role='gridcell'] sdf-link, [role='gridcell'] [role='link'], "
            "sdf-link, a, button.employee-link"
        )
        visible_results = []
        seen_labels: set[tuple[str, str | None]] = set()
        for idx in range(result_items.count()):
            item = result_items.nth(idx)
            try:
                if not item.is_visible():
                    continue
                label = item.inner_text().strip()
                if not label or normalize_text(label) in excluded_link_texts:
                    continue
                pos_id = item.get_attribute("data-position-id")
                if not pos_id:
                    # Prefer explicit AG-Grid col-id="positionId" on the same row, then 3rd cell fallback
                    try:
                        parent_row = item.locator("xpath=ancestor::tr[1] | ancestor::*[@role='row'][1]").first
                        if parent_row.count() > 0:
                            pos_cell = parent_row.locator("[col-id='positionId']").first
                            if pos_cell.count() > 0:
                                candidate_pos = pos_cell.inner_text().strip()
                                if candidate_pos and len(candidate_pos) <= 32:
                                    pos_id = candidate_pos
                            if not pos_id:
                                row_cells = parent_row.locator("td, [role='cell'], [role='gridcell']")
                                if row_cells.count() >= 3:
                                    candidate_pos = row_cells.nth(2).inner_text().strip()
                                    if candidate_pos and len(candidate_pos) <= 32:
                                        pos_id = candidate_pos
                    except Exception:
                        pass
                key = (label, pos_id)
                if key not in seen_labels:
                    seen_labels.add(key)
                    visible_results.append((item, label, pos_id))
            except Exception:
                continue

        if visible_results:
            break

        # Fallback: if the Name cell in AG-Grid renders a custom clickable element without <a>/<sdf-link>
        try:
            ag_rows = results_container.locator(
                "[role='row']:not(.ag-header-row):not(.ag-row-loading)"
            )
            for r_i in range(min(ag_rows.count(), 25)):
                ag_row = ag_rows.nth(r_i)
                if not ag_row.is_visible():
                    continue
                name_cell = ag_row.locator("[col-id='name']").first
                if name_cell.count() == 0 or not name_cell.is_visible():
                    continue
                # Find the inner link/span excluding the 2-letter avatar badge (e.g. 'JG')
                click_target = (
                    _first_visible_in(name_cell.locator("a, sdf-link, [role='link'], button"))
                    or _first_visible_in(name_cell.locator("span, div").filter(has_text=re.compile(r"[A-Za-z]+,\s*[A-Za-z]+")))
                )
                if click_target is None:
                    continue
                label = click_target.inner_text().strip()
                if not label or normalize_text(label) in excluded_link_texts:
                    continue
                pos_cell = ag_row.locator("[col-id='positionId']").first
                pos_id = pos_cell.inner_text().strip() if pos_cell.count() > 0 else None
                key = (label, pos_id)
                if key not in {(lbl, pid) for _, lbl, pid in visible_results}:
                    visible_results.append((click_target, label, pos_id))
        except Exception:
            pass
        if visible_results:
            break

        try:
            dlg_text = dialog.inner_text()
            has_positive_count = bool(re.search(r"\b[1-9]\d*\s+results?\b", dlg_text, re.I))
            explicit_no_records = bool(
                re.search(r"no\s+records?\s+found|no\s+results?\s+found|no\s+rows?\s+to\s+show", dlg_text, re.I)
            )
            zero_count = bool(re.search(r"\b0\s+results?\b", dlg_text, re.I)) and not has_positive_count
        except Exception:
            explicit_no_records = False
            zero_count = False

        if explicit_no_records:
            break

        now = time.monotonic()
        if zero_count:
            if zero_since is None:
                zero_since = now
            elif now - zero_since >= 2.5 and now - search_started >= 3.5:
                break
        else:
            zero_since = None
        page.wait_for_timeout(300)

    # If ADP reports N>=1 results but no clickable link was found, this is a locator failure,
    # not 'not_found'. Save diagnostics and fail clearly.
    if not visible_results:
        reported_count = None
        count_texts: list[str] = []
        for sc in ([scope] if scope == page else [scope, page]):
            try:
                count_texts.extend(sc.get_by_text(re.compile(r"^\s*\d+\s+results?\s*$", re.I)).all_inner_texts())
            except Exception:
                pass
        try:
            count_texts.append(dialog.inner_text())
        except Exception:
            pass
        for txt in count_texts:
            m = re.search(r"\b(\d+)\s+results?\b", txt, re.I)
            if m and int(m.group(1)) > 0:
                reported_count = int(m.group(1))
                break
        if ctx.run_dir:
            try:
                page.screenshot(path=str(ctx.run_dir / "diag_search_results.png"))
                (ctx.run_dir / "diag_search_dialog.html").write_text(
                    dialog.evaluate("el => el.outerHTML"), encoding="utf-8"
                )
            except Exception:
                pass
        if reported_count and reported_count > 0:
            raise ActionExecutionError(
                f"ADP reports {reported_count} result(s) for '{emp_search_id}', but the employee-name link "
                f"could not be located. Diagnostics saved to {ctx.run_dir}."
            )

    # Optional narrowing when explicit expected_employee_name / expected_position_id is supplied
    if len(visible_results) > 1 and (expected_name or expected_pos_id):
        narrowed = []
        for item, label, pos_id in visible_results:
            name_ok = not expected_name or normalize_text(expected_name) == normalize_text(label)
            pos_ok = not expected_pos_id or (pos_id and pos_id.strip() == expected_pos_id)
            if name_ok and pos_ok:
                narrowed.append((item, label, pos_id))
        if narrowed:
            visible_results = narrowed

    if len(visible_results) == 0:
        msg = f"No employee result found for search identifier '{emp_search_id}'."
        if ctx.run_dir:
            manifest = AdpRunManifest(
                run_id=ctx.run_id or "unknown",
                employee_search_identifier=emp_search_id,
                output_folder=str(
                    build_adp_employee_folder(Path(ctx.inputs["output_root"]), emp_search_id)
                )
                if ctx.inputs.get("output_root")
                else "",
                enumeration_complete=False,
                notes_discovered=None,
                run_status=RunStatus.NOT_FOUND.value,
                errors=[msg],
            )
            save_adp_manifest(manifest, ctx.run_dir / "adp_manifest.json")
        return ActionOutcome(
            message=msg,
            artifacts={
                "employee_search_identifier": emp_search_id,
                "notes_discovered": "0",
                "completed_pairs": "0",
                "failed_or_incomplete_notes": "0",
            },
            run_status_override=RunStatus.NOT_FOUND.value,
        )

    if len(visible_results) > 1:
        choices = "\n".join(
            f"  - {label}" + (f" (Position ID: {pid})" if pid else "")
            for _, label, pid in visible_results
        )
        raise NeedsInputError(
            f"Multiple employee records matched '{emp_search_id}'. "
            f"Provide expected_employee_name or expected_position_id to disambiguate:\n{choices}"
        )

    chosen_link, chosen_name, chosen_pos_id = visible_results[0]
    chosen_link.click(timeout=ctx.element_timeout_ms)
    wait_for_loaders_to_clear(page, ctx.navigation_timeout_ms)

    # Conditional live behavior: click 'Use this filter' ONLY if dialog remains open and requires it
    try:
        page.wait_for_timeout(800)
        use_filter_re = re.compile(r"^\s*Use\s+this\s+filter\s*$", re.I)
        for sc in ([scope] if scope == page else [scope, page]):
            use_filter_btn = _first_visible_in(sc.get_by_role("button", name=use_filter_re)) or _first_visible_in(
                sc.locator("button, sdf-button").filter(has_text=use_filter_re)
            )
            if use_filter_btn is not None and use_filter_btn.is_enabled():
                use_filter_btn.click(timeout=ctx.element_timeout_ms)
                page.wait_for_timeout(600)
                _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms, allow_reload_recovery=False)
                break
    except Exception:
        pass

    # Wait until the Search dialog closes and the selected employee's notes grid finishes loading
    try:
        close_deadline = time.monotonic() + 10.0
        while time.monotonic() < close_deadline:
            if not dialog.is_visible():
                break
            page.wait_for_timeout(250)
    except Exception:
        pass
    _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms, allow_reload_recovery=False)

    # Wait for the employee card to update from the initial default employee to the selected employee
    card_name: str | None = None
    card_pos_id: str | None = None
    card_deadline = time.monotonic() + 12.0
    while time.monotonic() < card_deadline:
        card_name, card_pos_id = _extract_selected_employee_card(scope)
        pos_ok = bool(card_pos_id and chosen_pos_id and card_pos_id.strip() == chosen_pos_id.strip())
        name_ok = bool(card_name and _names_match_flexibly(card_name, chosen_name))
        if pos_ok or name_ok:
            break
        page.wait_for_timeout(300)

    # Verify selected employee card continuity (handles 'Last, First' vs 'First Middle Last' and Position ID)
    pos_match = bool(card_pos_id and chosen_pos_id and card_pos_id.strip() == chosen_pos_id.strip())
    if card_name and not pos_match and not _names_match_flexibly(card_name, chosen_name):
        raise NeedsInputError(
            f"Selected employee card mismatch: clicked '{chosen_name}' for query '{emp_search_id}', "
            f"but employee card shows '{card_name}'. Refusing to export another employee."
        )

    final_name = card_name or chosen_name
    final_pos_id = card_pos_id or chosen_pos_id

    identity = AdpEmployeeIdentity(
        employee_search_identifier=emp_search_id,
        employee_name=final_name,
        position_id=final_pos_id,
        result_summary=chosen_name,
    )
    ctx.runtime_cache["adp_selected_employee"] = identity

    return ActionOutcome(
        message=f"Selected employee '{final_name}' (search identifier '{emp_search_id}'"
        + (f", Position ID '{final_pos_id}'" if final_pos_id else "")
        + ").",
        artifacts={
            "employee_search_identifier": emp_search_id,
            "selected_employee_name": final_name or "",
            "selected_position_id": final_pos_id or "",
        },
    )


@dataclass
class AdpEmployeeSearchOutcome:
    """Structured outcome from batch employee search, status filtering, and name verification."""

    status: str  # matched | not_found | status_mismatch | name_mismatch | ambiguous
    message: str
    web_id: str = ""
    web_name: str = ""
    web_status: str = ""
    identity: AdpEmployeeIdentity | None = None


def adp_dismiss_people_search_dialog(dialog: Locator, page: Page, timeout_ms: int) -> None:
    """Close the 'Search for People' modal cleanly via Cancel or close icon (read-only)."""
    cancel_re = re.compile(r"^\s*Cancel\s*$", re.I)
    close_btn = (
        _first_visible_in(dialog.get_by_role("button", name=cancel_re))
        or _first_visible_in(dialog.locator("button, sdf-button").filter(has_text=cancel_re))
        or _first_visible_in(
            dialog.locator(
                "button[aria-label*='close' i], sdf-icon-button[icon*='close' i], "
                "[data-testid='close-search-dialog'], .modal-close"
            )
        )
    )
    if close_btn is not None:
        try:
            close_btn.click(timeout=min(timeout_ms, 5_000))
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
    else:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            if not dialog.is_visible():
                return
        except Exception:
            return
        page.wait_for_timeout(150)


def _extract_row_status_and_pos(item: Locator) -> tuple[str | None, str | None]:
    """Fast single-pass DOM extraction of (position_id, status_text) from a search result row."""
    try:
        info = item.evaluate(
            """el => {
                let posId = el.getAttribute('data-position-id') || '';
                let statusText = el.getAttribute('data-status') || '';
                const row = el.closest('tr, [role="row"]');
                if (row) {
                    if (!statusText) {
                        const stCell = row.querySelector(
                            '[col-id="status"], [col-id="workerStatus"], [col-id="employmentStatus"], [col-id*="status" i]'
                        );
                        if (stCell) {
                            const t = (stCell.innerText || stCell.textContent || '').trim();
                            if (t && t.length <= 40) statusText = t;
                        }
                    }
                    if (!posId) {
                        const posCell = row.querySelector(
                            '[col-id="positionId"], [col-id*="position" i]'
                        );
                        if (posCell) {
                            const t = (posCell.innerText || posCell.textContent || '').trim();
                            if (t && t.length <= 32) posId = t;
                        }
                    }
                    if (!statusText || !posId) {
                        const cells = Array.from(row.querySelectorAll('td, [role="cell"], [role="gridcell"]'));
                        // Live ADP columns: [0] Name | [1] Status | [2] Position ID | [3] Job Title | [4] Rate Type
                        if (!statusText && cells.length >= 2) {
                            const t = (cells[1].innerText || cells[1].textContent || '').trim();
                            if (t && t.length <= 40) statusText = t;
                        }
                        if (!posId && cells.length >= 3) {
                            const t = (cells[2].innerText || cells[2].textContent || '').trim();
                            if (t && t.length <= 32) posId = t;
                        }
                    }
                }
                return { posId: posId.trim() || null, statusText: statusText.trim() || null };
            }""",
            timeout=2_000,
        )
        if isinstance(info, dict):
            return info.get("posId"), info.get("statusText")
    except Exception:
        pass
    return None, None


def adp_search_match_and_select_employee(
    ctx: ActionContext,
    *,
    emp_search_id: str,
    expected_name: str | None = None,
    expected_status: str | None = None,
    expected_position_id: str | None = None,
    display_results: str = "By Position",
) -> AdpEmployeeSearchOutcome:
    """Batch-safe ADP employee search with Status filtering, Position ID tie-breaking, and Name verification.

    Never selects or exports an employee on Name Mismatch, Status Mismatch, Not Found, or Ambiguity;
    closes the Search for People dialog cleanly so the next employee can be searched immediately.
    """
    page = ctx.page
    _wait_for_adp_busy_indicator(page, timeout_ms=ctx.navigation_timeout_ms, allow_reload_recovery=False)
    scope = _wait_for_employee_notes_scope(page, timeout_ms=ctx.element_timeout_ms)

    # 1. Scroll to top so the fixed ADP header bar never covers 'Search for people', then click it
    _adp_trace(ctx, f"Opening 'Search for people' dialog for '{emp_search_id}'...")
    try:
        page.evaluate("() => window.scrollTo(0, 0)")
        if scope != page:
            scope.evaluate("() => window.scrollTo(0, 0)")
    except Exception:
        pass
    exact_search_people_re = re.compile(r"^\s*Search\s+for\s+people\s*$", re.I)
    search_people_btn = (
        _first_visible_in(scope.get_by_role("link", name=exact_search_people_re))
        or _first_visible_in(scope.get_by_role("button", name=exact_search_people_re))
        or _first_visible_in(
            scope.locator("a, button, sdf-link, sdf-button").filter(has_text=exact_search_people_re)
        )
        or _first_visible_in(scope.get_by_text(exact_search_people_re))
    )
    if search_people_btn is None:
        raise ActionExecutionError("Could not locate visible 'Search for people' link/button.")
    try:
        search_people_btn.scroll_into_view_if_needed(timeout=3_000)
    except Exception:
        pass
    search_people_btn.click(timeout=ctx.element_timeout_ms)

    dialog = _locate_people_search_dialog(scope, page, ctx.element_timeout_ms)

    # 2. Ensure 'By Position' radio is selected
    by_pos_re = re.compile(rf"^\s*{re.escape(display_results)}\s*$", re.I)
    by_pos = _wait_first_visible_any(
        page,
        [
            dialog.get_by_label(by_pos_re),
            dialog.get_by_role("radio", name=re.compile(re.escape(display_results), re.I)),
            dialog.locator("sdf-radio, label, span").filter(has_text=by_pos_re),
            dialog.get_by_text(by_pos_re),
        ],
        timeout_ms=ctx.element_timeout_ms,
        description=f"'{display_results}' option inside Search for People dialog",
    )
    by_pos.click(timeout=ctx.element_timeout_ms)
    page.wait_for_timeout(300)

    # 3. Clear any prior search query cleanly (click clear 'x' button if visible, then fill('') + type)
    clear_btn = _first_visible_in(
        dialog.locator(
            "#searchForPeopleByName button[aria-label*='clear' i], "
            "#searchForPeopleByName sdf-icon-button[icon*='close' i], "
            "#searchForPeopleByName .clear-btn"
        )
    )
    if clear_btn is not None:
        try:
            clear_btn.click(timeout=2_000)
            page.wait_for_timeout(150)
        except Exception:
            pass

    search_input = _wait_first_visible_any(
        page,
        [
            dialog.locator("#searchForPeopleByName input"),
            dialog.get_by_label(re.compile(r"Search\s+by\s+name", re.I)),
            dialog.get_by_placeholder(re.compile(r"Search\s+by\s+name", re.I)),
            dialog.locator("sdf-search input, input[type='search'], input[type='text']"),
        ],
        timeout_ms=ctx.element_timeout_ms,
        description="'Search by name' input inside Search for People dialog",
    )
    search_input.click(timeout=ctx.element_timeout_ms)
    search_input.fill("", timeout=ctx.element_timeout_ms)
    _adp_trace(ctx, f"Typing '{emp_search_id}' ({display_results})...")
    search_input.press_sequentially(emp_search_id, delay=35)

    dialog_search_btn = _first_visible_in(
        dialog.get_by_role("button", name=re.compile(r"^\s*Search\s*$", re.I))
    ) or _first_visible_in(
        dialog.locator(
            "#searchForPeopleByName button[aria-label*='search' i], "
            "#searchForPeopleByName sdf-icon-button[icon*='search' i]"
        )
    )
    if dialog_search_btn is not None:
        dialog_search_btn.click(timeout=ctx.element_timeout_ms)
    else:
        search_input.press("Enter", timeout=ctx.element_timeout_ms)

    page.wait_for_timeout(800)
    _wait_for_ag_grid_ready(dialog, page, ctx.navigation_timeout_ms)

    results_container = (
        _first_visible_in(dialog.locator("[data-testid='people-search-results'], .people-search-results"))
        or dialog
    )
    query_attr = results_container.get_attribute("data-query", timeout=2_000)
    if query_attr is not None and query_attr.strip() != emp_search_id:
        adp_dismiss_people_search_dialog(dialog, page, ctx.element_timeout_ms)
        raise ActionExecutionError(
            f"People search results still reflect stale query '{query_attr}' instead of '{emp_search_id}'."
        )

    excluded_link_texts = {
        "apply more filters",
        "create a filter",
        "cancel",
        "use this filter",
        "name",
        "status",
        "position id",
        "job title",
        "rate type",
    }

    # Each candidate: (link_locator, label_name, pos_id, status_text)
    visible_results: list[tuple[Locator, str, str | None, str | None]] = []
    search_started = time.monotonic()
    zero_since: float | None = None
    wait_deadline = search_started + max(25.0, min(ctx.element_timeout_ms / 1000.0, 45.0))

    while time.monotonic() < wait_deadline:
        if _is_ag_grid_loading(dialog) or _is_adp_busy_visible(page):
            zero_since = None
            page.wait_for_timeout(300)
            continue

        result_items = results_container.locator(
            "a[data-testid='employee-result-link'], "
            "[col-id='name'] a, [col-id='name'] sdf-link, [col-id='name'] [role='link'], [col-id='name'] button, "
            "tbody tr a, tbody tr sdf-link, tbody tr [role='link'], "
            "[role='cell'] a, [role='cell'] sdf-link, [role='cell'] [role='link'], "
            "[role='gridcell'] a, [role='gridcell'] sdf-link, [role='gridcell'] [role='link'], "
            "sdf-link, a, button.employee-link"
        )
        visible_results = []
        seen_keys: set[tuple[str, str | None, str | None]] = set()
        for idx in range(min(result_items.count(), 40)):
            item = result_items.nth(idx)
            try:
                if not item.is_visible():
                    continue
                label = item.inner_text(timeout=1_500).strip()
                if not label or normalize_text(label) in excluded_link_texts:
                    continue
                pos_id, status_text = _extract_row_status_and_pos(item)
                key = (label, pos_id, status_text)
                if key not in seen_keys:
                    seen_keys.add(key)
                    visible_results.append((item, label, pos_id, status_text))
            except Exception:
                continue

        if visible_results:
            break

        # AG-Grid fallback if Name cell renders custom clickable span
        try:
            ag_rows = results_container.locator("[role='row']:not(.ag-header-row):not(.ag-row-loading)")
            for r_i in range(min(ag_rows.count(), 25)):
                ag_row = ag_rows.nth(r_i)
                if not ag_row.is_visible():
                    continue
                name_cell = ag_row.locator("[col-id='name']").first
                if name_cell.count() == 0 or not name_cell.is_visible():
                    continue
                click_target = (
                    _first_visible_in(name_cell.locator("a, sdf-link, [role='link'], button"))
                    or _first_visible_in(
                        name_cell.locator("span, div").filter(has_text=re.compile(r"[A-Za-z]+,\s*[A-Za-z]+"))
                    )
                )
                if click_target is None:
                    continue
                label = click_target.inner_text().strip()
                if not label or normalize_text(label) in excluded_link_texts:
                    continue
                pos_id, status_text = _extract_row_status_and_pos(click_target)
                key = (label, pos_id, status_text)
                if key not in seen_keys:
                    seen_keys.add(key)
                    visible_results.append((click_target, label, pos_id, status_text))
        except Exception:
            pass
        if visible_results:
            break

        try:
            dlg_text = dialog.inner_text()
            has_positive_count = bool(re.search(r"\b[1-9]\d*\s+results?\b", dlg_text, re.I))
            explicit_no_records = bool(
                re.search(r"no\s+records?\s+found|no\s+results?\s+found|no\s+rows?\s+to\s+show", dlg_text, re.I)
            )
            zero_count = bool(re.search(r"\b0\s+results?\b", dlg_text, re.I)) and not has_positive_count
        except Exception:
            explicit_no_records = False
            zero_count = False

        if explicit_no_records:
            break

        now = time.monotonic()
        if zero_count:
            if zero_since is None:
                zero_since = now
            elif now - zero_since >= 2.0 and now - search_started >= 3.0:
                break
        else:
            zero_since = None
        page.wait_for_timeout(250)

    # 4. Handle 0 results
    if not visible_results:
        _adp_trace(ctx, f"0 results returned by ADP for '{emp_search_id}'.")
        adp_dismiss_people_search_dialog(dialog, page, ctx.element_timeout_ms)
        return AdpEmployeeSearchOutcome(
            status="not_found",
            message=f"No employee result found in ADP for Ass ID '{emp_search_id}'.",
        )

    preview = ", ".join(f"{r[1]} [{r[3] or '?'} | {r[2] or '?'}]" for r in visible_results[:5])
    _adp_trace(ctx, f"ADP returned {len(visible_results)} result(s): {preview}")

    candidates = list(visible_results)

    # 5. Filter by normalized Status from Excel (e.g. 'Term' <-> 'Terminated', 'Active' <-> 'Active')
    norm_expected_status = normalize_adp_status(expected_status)
    if norm_expected_status:
        status_matched = [
            c for c in candidates if normalize_adp_status(c[3]) == norm_expected_status
        ]
        if not status_matched:
            first_c = candidates[0]
            observed_statuses = ", ".join(sorted({(c[3] or "Unknown") for c in candidates}))
            adp_dismiss_people_search_dialog(dialog, page, ctx.element_timeout_ms)
            return AdpEmployeeSearchOutcome(
                status="status_mismatch",
                message=(
                    f"Status mismatch for '{emp_search_id}': Excel expects '{expected_status}', "
                    f"but ADP returned status [{observed_statuses}]."
                ),
                web_id=(first_c[2] or "") if len(candidates) == 1 else "",
                web_name=first_c[1] if len(candidates) == 1 else "",
                web_status=observed_statuses,
            )
        candidates = status_matched

    # 6. Tie-breaker: if multiple rows share the same Status (e.g. KXNYBN4PH with 2 Terminated rows),
    #    disambiguate using Position ID hint from Excel Column F (Folder Name) or explicit Position ID
    if len(candidates) > 1 and expected_position_id:
        norm_pos = expected_position_id.strip().upper()
        pos_matched = [c for c in candidates if c[2] and c[2].strip().upper() == norm_pos]
        if pos_matched:
            candidates = pos_matched

    # 7. Secondary tie-breaker: narrow by matching expected_name if it uniquely resolves remaining rows
    if len(candidates) > 1 and expected_name:
        name_matched = [c for c in candidates if verify_employee_name_match(expected_name, c[1])]
        if len(name_matched) == 1:
            candidates = name_matched

    if len(candidates) > 1:
        summary = "; ".join(
            f"{c[1]} ({c[3] or '?'}, {c[2] or '?'})" for c in candidates
        )
        adp_dismiss_people_search_dialog(dialog, page, ctx.element_timeout_ms)
        return AdpEmployeeSearchOutcome(
            status="ambiguous",
            message=f"Multiple ADP rows matched '{emp_search_id}' even after Status/Position ID checks: {summary}",
            web_name=candidates[0][1],
            web_status=candidates[0][3] or "",
        )

    chosen_link, chosen_name, chosen_pos_id, chosen_status = candidates[0]

    # 8. Strict Name Verification BEFORE clicking / exporting!
    if expected_name and not verify_employee_name_match(expected_name, chosen_name):
        adp_dismiss_people_search_dialog(dialog, page, ctx.element_timeout_ms)
        return AdpEmployeeSearchOutcome(
            status="name_mismatch",
            message=(
                f"Name mismatch for '{emp_search_id}': Excel='{expected_name}', "
                f"ADP='{chosen_name}' (Position ID: {chosen_pos_id or 'N/A'})."
            ),
            web_id=chosen_pos_id or "",
            web_name=chosen_name,
            web_status=chosen_status or "",
        )

    # 9. Click the verified employee link and wait for Employee Notes card to update
    _adp_trace(
        ctx,
        f"Matched '{chosen_name}' (Status='{chosen_status or '?'}', Position ID='{chosen_pos_id or '?'}'); selecting...",
    )
    chosen_link.click(timeout=ctx.element_timeout_ms)
    _adp_trace(ctx, "Clicked employee link; waiting for busy indicator & dialog close...")
    _wait_for_adp_busy_indicator(page, timeout_ms=10_000, allow_reload_recovery=False)

    # Conditional 'Use this filter' ONLY if the Search dialog is still open
    try:
        page.wait_for_timeout(400)
        if dialog.is_visible():
            use_filter_re = re.compile(r"^\s*Use\s+this\s+filter\s*$", re.I)
            for sc in ([scope] if scope == page else [scope, page]):
                use_filter_btn = _first_visible_in(sc.get_by_role("button", name=use_filter_re)) or _first_visible_in(
                    sc.locator("button, sdf-button").filter(has_text=use_filter_re)
                )
                if use_filter_btn is not None and use_filter_btn.is_enabled():
                    _adp_trace(ctx, "Clicking 'Use this filter'...")
                    use_filter_btn.click(timeout=3_000)
                    page.wait_for_timeout(400)
                    _wait_for_adp_busy_indicator(page, timeout_ms=10_000, allow_reload_recovery=False)
                    break
    except Exception:
        pass

    try:
        close_deadline = time.monotonic() + 6.0
        while time.monotonic() < close_deadline:
            if not dialog.is_visible():
                break
            page.wait_for_timeout(200)
    except Exception:
        pass
    _wait_for_adp_busy_indicator(page, timeout_ms=10_000, allow_reload_recovery=False)

    # Wait for employee card to reflect the newly selected employee (important when switching from prior employee!)
    card_name: str | None = None
    card_pos_id: str | None = None
    card_deadline = time.monotonic() + 10.0
    while time.monotonic() < card_deadline:
        card_name, card_pos_id = _extract_selected_employee_card(scope)
        pos_ok = bool(card_pos_id and chosen_pos_id and card_pos_id.strip().upper() == chosen_pos_id.strip().upper())
        name_ok = bool(card_name and verify_employee_name_match(chosen_name, card_name))
        if pos_ok or name_ok:
            break
        page.wait_for_timeout(250)

    _adp_trace(
        ctx,
        f"Employee card ready: '{card_name or chosen_name}' (Position ID='{card_pos_id or chosen_pos_id or '?'}'). Checking notes...",
    )

    # Re-verify card name against Excel expected_name before allowing export
    if expected_name and card_name and not verify_employee_name_match(expected_name, card_name):
        return AdpEmployeeSearchOutcome(
            status="name_mismatch",
            message=(
                f"Employee card name mismatch for '{emp_search_id}': Excel='{expected_name}', "
                f"ADP card='{card_name}' (Position ID: {card_pos_id or chosen_pos_id or 'N/A'})."
            ),
            web_id=card_pos_id or chosen_pos_id or "",
            web_name=card_name,
            web_status=chosen_status or "",
        )

    final_name = card_name or chosen_name
    final_pos_id = card_pos_id or chosen_pos_id

    identity = AdpEmployeeIdentity(
        employee_search_identifier=emp_search_id,
        employee_name=final_name,
        position_id=final_pos_id,
        result_summary=chosen_name,
    )
    ctx.runtime_cache["adp_selected_employee"] = identity

    return AdpEmployeeSearchOutcome(
        status="matched",
        message=f"Verified and selected '{final_name}' ({emp_search_id}, Position ID: {final_pos_id or 'N/A'}).",
        web_id=final_pos_id or "",
        web_name=chosen_name or final_name or "",
        web_status=chosen_status or "",
        identity=identity,
    )


# ---------------------------------------------------------------------------
# Note Enumeration, Verification & Sequential Export Loop
# ---------------------------------------------------------------------------


_EMPTY_NOTES_TEXT_RE = re.compile(
    r"no\s+notes?\s+(found|available|to\s+display|exist)|"
    r"there\s+are\s+no\s+notes?|"
    r"does\s+not\s+have\s+any\s+notes?|"
    r"doesn['’]t\s+have\s+any\s+notes?|"
    r"no\s+records?\s+found|"
    r"no\s+data\s+available|"
    r"no\s+rows?\s+to\s+show",
    re.I,
)


def _find_notes_table_or_empty(scope: Page | Frame, timeout_ms: int) -> Locator | None:
    """Find the Employee Notes list/table, or return None if an empty-notes state is confirmed."""
    page = scope.page if isinstance(scope, Frame) else scope
    started = time.monotonic()
    deadline = started + (min(timeout_ms, 30_000) / 1000.0)
    add_note_seen_since: float | None = None

    while time.monotonic() < deadline:
        if _is_adp_busy_visible(page):
            add_note_seen_since = None
            page.wait_for_timeout(250)
            continue

        # 1. Live ADP MDF Employee Notes card list (<div class="sample"><div class="mdf-list-header">...)
        mdf_list = _first_visible_in(scope.locator("div.sample:has(.mdf-list-header), div:has(> .mdf-list-header)"))
        if mdf_list is not None:
            return mdf_list

        # 2. Standard HTML <table> or AG-Grid / ARIA grid with Subject & Description headers
        tables = scope.locator("table, wfn-grid, .ag-root-wrapper, [role='table'], [role='grid'], sdf-table")
        for idx in range(min(tables.count(), 15)):
            candidate = tables.nth(idx)
            try:
                if not candidate.is_visible():
                    continue
                header_cells = candidate.locator("thead th, [role='columnheader'], .mdf-list-header-column")
                if header_cells.count() > 0:
                    header_text = normalize_text(" ".join(header_cells.all_inner_texts()))
                    if "subject" in header_text and "description" in header_text:
                        return candidate
            except Exception:
                continue

        # 3. Check for explicit empty-notes state on live ADP (where .mdf-list-header is not rendered at all)
        try:
            body_text = scope.locator("body").inner_text(timeout=1_500)
            if _EMPTY_NOTES_TEXT_RE.search(body_text):
                # Wait briefly to make sure it's not flashing while notes load
                if time.monotonic() - started >= 1.2:
                    return None
        except Exception:
            pass

        # 4. If 'Add note' button is visible for >= 4.0s with no busy spinner and no notes list, confirm 0 notes
        add_btn = _first_visible_in(
            scope.locator("button, sdf-button").filter(has_text=re.compile(r"^\s*Add\s+note\s*$", re.I))
        )
        now = time.monotonic()
        if add_btn is not None:
            if add_note_seen_since is None:
                add_note_seen_since = now
            elif now - add_note_seen_since >= 4.0:
                return None
        else:
            add_note_seen_since = None

        page.wait_for_timeout(250)
    return None


def _find_notes_table(scope: Page | Frame, timeout_ms: int) -> Locator:
    """Find the Employee Notes list/table (live ADP MDF card list, AG-Grid, or HTML <table>)."""
    found = _find_notes_table_or_empty(scope, timeout_ms)
    if found is not None:
        return found
    fallback = scope.locator(
        "div.sample:has(.mdf-list-header), table[data-testid='employee-notes-table'], table"
    ).first
    fallback.wait_for(state="visible", timeout=min(timeout_ms, 5_000))
    return fallback


def _resolve_column_spec(table: Locator, header_patterns: list[str]) -> dict[str, Any] | None:
    """Resolve column metadata across HTML <table>, ADP MDF .mdf-list-header, and AG-Grid."""
    idx = find_column_index(table, header_patterns)
    if idx is not None:
        return {"col_id": None, "aria_colindex": None, "dom_index": idx}

    norm_patterns = [normalize_text(p) for p in header_patterns]

    # Live ADP MDF header columns (.mdf-list-header-column)
    mdf_headers = table.locator(".mdf-list-header .mdf-list-header-column")
    for i in range(mdf_headers.count()):
        try:
            text = normalize_text(mdf_headers.nth(i).inner_text())
            for pattern in norm_patterns:
                if pattern in text:
                    return {"col_id": None, "aria_colindex": None, "dom_index": i}
        except Exception:
            continue

    headers = table.locator("[role='columnheader']")
    for i in range(headers.count()):
        hdr = headers.nth(i)
        try:
            text = normalize_text(hdr.inner_text())
            for pattern in norm_patterns:
                if pattern in text:
                    return {
                        "col_id": hdr.get_attribute("col-id"),
                        "aria_colindex": hdr.get_attribute("aria-colindex"),
                        "dom_index": i,
                    }
        except Exception:
            continue
    return None


def _get_cell_by_spec(row: Locator, cells: Locator, spec: dict[str, Any] | None) -> Locator | None:
    """Return the exact cell in a row matching spec (handles MDF card columns, AG-Grid, and HTML td)."""
    if spec is None:
        return None
    col_id = spec.get("col_id")
    if col_id:
        cand = row.locator(f"[col-id='{col_id}']").first
        if cand.count() > 0:
            return cand
    aria_idx = spec.get("aria_colindex")
    if aria_idx:
        cand = row.locator(f"[aria-colindex='{aria_idx}']").first
        if cand.count() > 0:
            return cand
    dom_idx = spec.get("dom_index")
    if dom_idx is not None and cells.count() > dom_idx:
        return cells.nth(dom_idx)
    return None


def _get_table_data_rows(table: Locator) -> Locator:
    """Return note rows for ADP MDF card list (sdf-box.small-card--list-card), HTML <table>, or AG-Grid."""
    mdf_cards = table.locator("sdf-box.small-card--list-card, .small-card--list-card")
    if mdf_cards.count() > 0:
        return mdf_cards
    html_rows = table.locator("tbody tr")
    if html_rows.count() > 0:
        return html_rows
    return table.locator(
        "[role='row']:not(.ag-header-row):not(.ag-row-loading):has([role='gridcell'], [role='cell'], td)"
    )


def _verify_selected_employee_continuity(scope: Page | Frame, expected: AdpEmployeeIdentity) -> None:
    if _is_login_screen_visible(scope.page if isinstance(scope, Frame) else scope):
        raise SessionExpiredError("ADP session expired; login screen detected.")
    card_name, card_pos_id = _extract_selected_employee_card(scope)
    if card_pos_id and expected.position_id and card_pos_id.strip() == expected.position_id.strip():
        return
    if card_name and expected.employee_name:
        if not _names_match_flexibly(card_name, expected.employee_name):
            raise SessionExpiredError(
                f"Employee identity drift detected: expected '{expected.employee_name}', "
                f"but page now shows '{card_name}'."
            )


def _read_visible_note_rows(
    table: Locator,
    *,
    page: Page,
    page_number: int,
    occurrence_counters: dict[tuple[str, str, str], int],
    timeout_ms: int,
) -> list[dict[str, Any]]:
    """Read all note rows on the current table page (fast single-pass MDF card path + AG-Grid/HTML fallback)."""
    # Fast path for live ADP MDF card list (<sdf-box class="... small-card--list-card ...">)
    mdf_cards = table.locator("sdf-box.small-card--list-card, .small-card--list-card")
    if mdf_cards.count() > 0:
        subj_spec = _resolve_column_spec(table, ["subject"]) or {"col_id": None, "aria_colindex": None, "dom_index": 0}
        desc_spec = _resolve_column_spec(table, ["description"]) or {"col_id": None, "aria_colindex": None, "dom_index": 1}
        created_on_spec = _resolve_column_spec(table, ["created on"]) or {"col_id": None, "aria_colindex": None, "dom_index": 2}
        created_by_spec = _resolve_column_spec(table, ["created by"]) or {"col_id": None, "aria_colindex": None, "dom_index": 3}

        # Stabilize lazy-loaded MDF cards cleanly (scroll bottom only while count grows)
        try:
            for _ in range(10):
                prev_cnt = mdf_cards.count()
                if prev_cnt == 0:
                    break
                mdf_cards.nth(prev_cnt - 1).scroll_into_view_if_needed(timeout=2_500)
                page.wait_for_timeout(300)
                if mdf_cards.count() <= prev_cnt:
                    break
            mdf_cards.first.scroll_into_view_if_needed(timeout=2_500)
        except Exception:
            pass

        # Extract all MDF card metadata in ONE fast browser-side JS pass (<5ms for 50+ notes!)
        raw_cards: list[dict[str, Any]] = table.evaluate(
            """(root, idxs) => {
                const cards = Array.from(root.querySelectorAll('sdf-box.small-card--list-card, .small-card--list-card'));
                const ignoredIds = new Set(['smamll_card', 'small_card', 'note-list', '']);
                const out = [];
                cards.forEach((card, rIdx) => {
                    const style = window.getComputedStyle(card);
                    if (style && (style.display === 'none' || style.visibility === 'hidden')) return;
                    const cols = Array.from(card.querySelectorAll('.small-card--list-card-column'));
                    if (cols.length === 0) return;
                    const subjEl = card.querySelector('.column_subject') || cols[idxs.subj];
                    const descEl = card.querySelector('a.column_note, .column_note') || cols[idxs.desc];
                    const dateEl = cols[idxs.date];
                    const byEl = cols[idxs.by];
                    const subjRaw = subjEl ? (subjEl.innerText || subjEl.textContent || '').trim() : '';
                    const dateRaw = dateEl ? (dateEl.innerText || dateEl.textContent || '').trim() : '';
                    const byRaw = byEl ? (byEl.innerText || byEl.textContent || '').trim() : '';
                    let portalId = '';
                    for (const attr of ['data-note-id', 'data-id', 'row-id', 'id']) {
                        const v = (card.getAttribute(attr) || '').trim();
                        if (v && !ignoredIds.has(v)) { portalId = v; break; }
                    }
                    if (!portalId && descEl) {
                        for (const attr of ['data-note-id', 'data-id']) {
                            const v = (descEl.getAttribute(attr) || '').trim();
                            if (v && !ignoredIds.has(v)) { portalId = v; break; }
                        }
                    }
                    out.push({
                        r_idx: rIdx,
                        subject_raw: subjRaw,
                        created_on_raw: dateRaw,
                        created_by: byRaw,
                        portal_id: portalId || null,
                    });
                });
                return out;
            }""",
            {
                "subj": subj_spec.get("dom_index", 0),
                "desc": desc_spec.get("dom_index", 1),
                "date": created_on_spec.get("dom_index", 2),
                "by": created_by_spec.get("dom_index", 3),
            },
            timeout=5_000,
        )

        entries: list[dict[str, Any]] = []
        for item in raw_cards:
            subj_raw = str(item.get("subject_raw") or "")
            created_on_raw = str(item.get("created_on_raw") or "")
            created_by_raw = str(item.get("created_by") or "")
            portal_id = item.get("portal_id")
            meta_sig = (subj_raw, created_on_raw, created_by_raw)
            occ_idx = occurrence_counters.get(meta_sig, 0)
            occurrence_counters[meta_sig] = occ_idx + 1
            if portal_id:
                note_identity = f"portal:{portal_id}"
            else:
                note_identity = f"meta:{subj_raw}|{created_on_raw}|{created_by_raw}|occ={occ_idx}"
            entries.append(
                {
                    "note_identity": note_identity,
                    "occurrence_index": occ_idx,
                    "page_number": page_number,
                    "row_index_on_page": int(item["r_idx"]),
                    "ag_row_index": None,
                    "scroll_top": 0,
                    "subject_raw": subj_raw,
                    "created_on_raw": created_on_raw,
                    "created_by": created_by_raw or None,
                    "subj_spec": subj_spec,
                    "desc_spec": desc_spec,
                    "created_on_spec": created_on_spec,
                }
            )
        return entries

    # Standard HTML <table> / AG-Grid path
    _wait_for_ag_grid_ready(table, page, min(timeout_ms, 8_000))

    subj_spec = _resolve_column_spec(table, ["subject"])
    desc_spec = _resolve_column_spec(table, ["description"])
    created_on_spec = _resolve_column_spec(table, ["created on"])
    created_by_spec = _resolve_column_spec(table, ["created by"])

    if subj_spec is None or desc_spec is None:
        raise ActionExecutionError(
            "Employee Notes table is missing required 'Subject' or 'Description' columns."
        )

    # Scroll down to bottom and stabilize row count in case ADP lazy-loads additional note cards on scroll
    try:
        for _ in range(15):
            cur_rows = _get_table_data_rows(table)
            prev_cnt = cur_rows.count()
            if prev_cnt == 0:
                break
            cur_rows.nth(prev_cnt - 1).scroll_into_view_if_needed(timeout=3_000)
            page.wait_for_timeout(350)
            _wait_for_adp_busy_indicator(page, timeout_ms=4_000, allow_reload_recovery=False)
            if _get_table_data_rows(table).count() <= prev_cnt:
                break
        _get_table_data_rows(table).first.scroll_into_view_if_needed(timeout=3_000)
    except Exception:
        pass

    # Determine whether AG-Grid / MDF list has an internal vertical scroll viewport for virtualized rows
    viewport = table.locator(".ag-body-viewport, .overflowStyles").first
    scroll_offsets = [0]
    has_viewport_scroll = False
    if viewport.count() > 0:
        try:
            metrics = viewport.evaluate(
                "el => ({ sh: Math.ceil(el.scrollHeight || 0), ch: Math.ceil(el.clientHeight || 0) })"
            )
            if metrics["sh"] > metrics["ch"] + 10 and metrics["ch"] > 20:
                has_viewport_scroll = True
                step = max(80, int(metrics["ch"] * 0.75))
                pos = step
                while pos < metrics["sh"] and len(scroll_offsets) < 80:
                    scroll_offsets.append(pos)
                    pos += step
        except Exception:
            has_viewport_scroll = False

    entries: list[dict[str, Any]] = []
    seen_page_row_keys: set[str] = set()

    try:
        for scroll_y in scroll_offsets:
            if has_viewport_scroll:
                viewport.evaluate("(el, y) => { el.scrollTop = y; }", scroll_y)
                page.wait_for_timeout(150)

            rows = _get_table_data_rows(table)
            for r_idx in range(rows.count()):
                row = rows.nth(r_idx)
                try:
                    if not row.is_visible():
                        continue
                except Exception:
                    continue
                cells = row.locator(".small-card--list-card-column, td, [role='cell'], [role='gridcell']")
                if cells.count() == 0:
                    continue

                if cells.count() == 1:
                    colspan = cells.nth(0).get_attribute("colspan", timeout=1_500)
                    if colspan and int(colspan) > 1:
                        continue
                    if re.search(
                        r"no\s+notes|no\s+records|no\s+data|no\s+rows\s+to\s+show",
                        cells.nth(0).inner_text(timeout=1_500),
                        re.I,
                    ):
                        continue

                ag_row_idx = row.get_attribute("row-index", timeout=1_500)
                page_row_key = f"ag:{ag_row_idx}" if ag_row_idx is not None else f"dom:{r_idx}"
                if page_row_key in seen_page_row_keys:
                    continue
                seen_page_row_keys.add(page_row_key)

                subj_cell = _get_cell_by_spec(row, cells, subj_spec)
                created_on_cell = _get_cell_by_spec(row, cells, created_on_spec)
                created_by_cell = _get_cell_by_spec(row, cells, created_by_spec)
                desc_cell = _get_cell_by_spec(row, cells, desc_spec)

                subj_raw = subj_cell.inner_text(timeout=2_000).strip() if subj_cell is not None else ""
                created_on_raw = created_on_cell.inner_text(timeout=2_000).strip() if created_on_cell is not None else ""
                created_by_raw = created_by_cell.inner_text(timeout=2_000).strip() if created_by_cell is not None else ""

                # Ignore generic shared IDs like 'smamll_card' or 'note-list' that ADP repeats on every row
                raw_row_id = (
                    row.get_attribute("data-note-id", timeout=1_500)
                    or row.get_attribute("data-id", timeout=1_500)
                    or row.get_attribute("row-id", timeout=1_500)
                    or row.get_attribute("id", timeout=1_500)
                )
                portal_id = (
                    raw_row_id
                    if raw_row_id and raw_row_id.strip() not in {"smamll_card", "small_card", "note-list"}
                    else None
                )
                if not portal_id and desc_cell is not None:
                    desc_link = desc_cell.locator("a, sdf-link, [role='link'], button").first
                    if desc_link.count() > 0:
                        cand_id = desc_link.get_attribute("data-note-id", timeout=1_500) or desc_link.get_attribute("data-id", timeout=1_500)
                        if cand_id and cand_id.strip() not in {"note-list", "smamll_card"}:
                            portal_id = cand_id

                meta_sig = (subj_raw, created_on_raw, created_by_raw)
                occ_idx = occurrence_counters.get(meta_sig, 0)
                occurrence_counters[meta_sig] = occ_idx + 1

                if portal_id and portal_id.strip():
                    note_identity = f"portal:{portal_id.strip()}"
                else:
                    raw_key = f"{subj_raw}|{created_on_raw}|{created_by_raw}|occ={occ_idx}"
                    note_identity = f"det:{hashlib.sha256(raw_key.encode('utf-8')).hexdigest()[:16]}"

                entries.append(
                    {
                        "note_identity": note_identity,
                        "occurrence_index": occ_idx,
                        "page_number": page_number,
                        "row_index_on_page": r_idx,
                        "ag_row_index": ag_row_idx,
                        "scroll_top": scroll_y,
                        "subject_raw": subj_raw,
                        "created_on_raw": created_on_raw,
                        "created_by": created_by_raw or None,
                        "subj_spec": subj_spec,
                        "desc_spec": desc_spec,
                        "created_on_spec": created_on_spec,
                    }
                )
    finally:
        if has_viewport_scroll:
            try:
                viewport.evaluate("el => { el.scrollTop = 0; }")
            except Exception:
                pass

    return entries


def _is_paging_btn_enabled(btn: Locator) -> bool:
    try:
        if not btn.is_visible() or not btn.is_enabled():
            return False
        if (btn.get_attribute("aria-disabled") or "").lower() == "true":
            return False
        cls = (btn.get_attribute("class") or "").lower()
        if "ag-disabled" in cls or "disabled" in cls.split():
            return False
        return True
    except Exception:
        return False


def _click_next_notes_page(scope: Page | Frame, page: Page, timeout_ms: int) -> bool:
    """Advance to the next page of notes if a visible, enabled Next / Next Page control exists."""
    candidates = [
        scope.locator("[data-ref='btNext'], [aria-label='Next Page']").first,
        scope.get_by_role("button", name=re.compile(r"^\s*(Next|Next\s+Page|Load\s+more)\s*$", re.I)).first,
        scope.get_by_role("link", name=re.compile(r"^\s*(Next|Next\s+Page|Load\s+more)\s*$", re.I)).first,
    ]
    for btn in candidates:
        try:
            if btn.count() > 0 and _is_paging_btn_enabled(btn):
                btn.click(timeout=timeout_ms)
                page.wait_for_timeout(400)
                _wait_for_adp_busy_indicator(page, timeout_ms=timeout_ms, allow_reload_recovery=False)
                return True
        except Exception:
            continue
    return False


def _go_to_notes_page(scope: Page | Frame, page: Page, target_page: int, timeout_ms: int) -> None:
    """Restore the notes table to a specific 1-based page number."""
    page_btn = scope.locator(
        f"[data-testid='notes-page-{target_page}'], button[data-page='{target_page}']"
    ).first
    if page_btn.count() > 0 and page_btn.is_visible():
        if page_btn.is_enabled():
            page_btn.click(timeout=timeout_ms)
            page.wait_for_timeout(300)
        return

    # Fast-jump to page 1 via AG-Grid First Page button when available
    first_btn = scope.locator("[data-ref='btFirst'], [aria-label='First Page']").first
    if first_btn.count() > 0 and _is_paging_btn_enabled(first_btn):
        first_btn.click(timeout=timeout_ms)
        page.wait_for_timeout(400)
    else:
        for _ in range(50):
            prev_btn = (
                _first_visible_in(scope.locator("[data-ref='btPrevious'], [aria-label='Previous Page']"))
                or _first_visible_in(
                    scope.get_by_role("button", name=re.compile(r"^\s*(Previous|Previous\s+Page)\s*$", re.I))
                )
            )
            if prev_btn is not None and _is_paging_btn_enabled(prev_btn):
                prev_btn.click(timeout=timeout_ms)
                page.wait_for_timeout(300)
                continue
            break

    for _ in range(target_page - 1):
        if not _click_next_notes_page(scope, page, timeout_ms):
            raise ActionExecutionError(f"Could not restore notes list to page {target_page}.")


def _enumerate_all_notes(
    scope: Page | Frame,
    page: Page,
    timeout_ms: int,
    *,
    ctx: ActionContext | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Enumerate all notes across all pages/load-more batches, returning (rows, enumeration_complete)."""
    all_rows: list[dict[str, Any]] = []
    seen_identities: set[str] = set()
    occurrence_counters: dict[tuple[str, str, str], int] = {}

    # Ensure we start on page 1 ONLY if a notes pagination control exists (never touch employee pager)
    current_page = 1
    max_pages = 100
    while current_page <= max_pages:
        _adp_trace(ctx, f"Looking for notes container (page {current_page})...")
        table = _find_notes_table_or_empty(scope, timeout_ms)
        if table is None:
            _adp_trace(ctx, "Confirmed empty notes state (0 notes).")
            if current_page == 1:
                return [], True
            break
        if current_page == 1:
            _adp_trace(ctx, "Notes list located; reading note rows...")
        page_rows = _read_visible_note_rows(
            table,
            page=page,
            page_number=current_page,
            occurrence_counters=occurrence_counters,
            timeout_ms=timeout_ms,
        )
        _adp_trace(ctx, f"Read {len(page_rows)} note(s) on page {current_page}.")
        for row in page_rows:
            if row["note_identity"] not in seen_identities:
                seen_identities.add(row["note_identity"])
                all_rows.append(row)

        if not _click_next_notes_page(scope, page, timeout_ms):
            # Return cleanly to page 1 for sequential processing
            if current_page > 1:
                _go_to_notes_page(scope, page, 1, timeout_ms)
            return all_rows, True
        current_page += 1

    return all_rows, False


def _locate_details_panel(scope: Page | Frame, timeout_ms: int) -> Locator:
    """Locate the right-side Details drawer without capturing background page wrappers."""
    page = scope.page if isinstance(scope, Frame) else scope
    scopes: list[Page | Frame] = [scope] if scope == page else [scope, page]
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    details_marker = re.compile(r"Details", re.I)
    desc_marker = re.compile(r"Description", re.I)
    back_marker = re.compile(r"Back", re.I)
    bg_exclude = re.compile(r"Field\s+Selector|Select\s+a\s+filter|Tax\s+ID", re.I)
    while time.monotonic() < deadline:
        for sc in scopes:
            for cand in (
                _first_visible_in(
                    sc.locator(
                        "wfn-focus-pane-clone#slideIn1, "
                        "wfn-focus-pane-clone[heading='Details'], "
                        "wfn-focus-pane-clone[data-sdf-modal]"
                    )
                ),
                _first_visible_in(sc.locator("[data-testid='note-details-panel'], [aria-label='Details'], .details-panel")),
                _first_visible_in(
                    sc.locator("sdf-drawer, sdf-panel, sdf-sheet, [role='dialog'], aside").filter(
                        has_text=details_marker
                    ).filter(has_text=desc_marker)
                ),
            ):
                if cand is not None:
                    return cand

            # Fallback for custom div drawers: pick the innermost visible div containing Back + Details + Description
            # that does NOT include the background page ('Field Selector' / 'Select a filter' / 'Tax ID')
            try:
                divs = sc.locator("div, section").filter(has_text=details_marker).filter(
                    has_text=desc_marker
                ).filter(has_text=back_marker)
                best: Locator | None = None
                cnt = min(divs.count(), 25)
                for i in range(cnt):
                    d = divs.nth(i)
                    try:
                        if not d.is_visible():
                            continue
                        txt = d.inner_text()
                        if bg_exclude.search(txt):
                            continue
                        best = d  # Later matches in DOM order are deeper/innermost containers
                    except Exception:
                        continue
                if best is not None:
                    return best
            except Exception:
                continue
        page.wait_for_timeout(200)
    raise PlaywrightTimeoutError(f"Timed out after {timeout_ms}ms waiting for Details side panel.")


def _read_details_panel_fields(panel: Locator, page: Page, timeout_ms: int) -> tuple[str, str, str, Locator]:
    """Read full Subject and full Description from the opened Details panel (enabled or disabled/read-only).

    Returns (panel_subject, full_description, description_status, desc_locator).
    """
    subj_loc = _wait_first_visible_any(
        page,
        [
            panel.locator(
                "#addSlider_subject_id, "
                "[data-testid='details-subject'], "
                "sdf-input input:not([placeholder*='Search' i]), "
                "input[name*='subject' i], "
                "input[type='text']:not([placeholder*='Search' i]):not([data-id='mdf-searchbox-id'])"
            ),
            panel.get_by_label(re.compile(r"^\s*Subject\s*$", re.I)),
        ],
        timeout_ms=min(timeout_ms, 15_000),
        description="Details panel Subject field",
    )
    panel_subject, _ = _extract_control_text_verbatim(subj_loc)

    desc_loc = _wait_first_visible_any(
        page,
        [
            panel.locator(
                "#addSlider_Description_id, "
                "[data-testid='details-description'], "
                "sdf-textarea textarea, "
                "textarea[name*='description' i], "
                "textarea"
            ),
            panel.get_by_label(re.compile(r"^\s*Description\s*$", re.I)),
        ],
        timeout_ms=min(timeout_ms, 15_000),
        description="Details panel Description field",
    )
    full_desc, desc_status = _extract_control_text_verbatim(desc_loc)
    return panel_subject.strip(), full_desc, desc_status, desc_loc


def _close_lingering_details_drawer(scope: Page | Frame, page: Page) -> None:
    """Close any open Details drawer (e.g. wfn-focus-pane-clone#slideIn1) so it never blocks clicking the next note."""
    scopes: list[Page | Frame] = [scope] if scope == page else [scope, page]
    back_re = re.compile(r"Back\s*$", re.I)
    for sc in scopes:
        drawer = _first_visible_in(
            sc.locator(
                "wfn-focus-pane-clone#slideIn1, "
                "wfn-focus-pane-clone[heading='Details'], "
                "[data-testid='note-details-panel']"
            )
        )
        if drawer is None:
            continue
        back_ctrl = (
            _first_visible_in(drawer.get_by_role("link", name=back_re))
            or _first_visible_in(drawer.get_by_role("button", name=back_re))
            or _first_visible_in(drawer.locator("sdf-link, a, button").filter(has_text=back_re))
            or _first_visible_in(drawer.get_by_text(back_re))
        )
        try:
            if back_ctrl is not None:
                back_ctrl.click(timeout=5_000)
            else:
                page.keyboard.press("Escape")
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if not drawer.is_visible():
                    break
            except Exception:
                break
            page.wait_for_timeout(150)


def _click_details_back(panel: Locator, scope: Page | Frame, page: Page, timeout_ms: int) -> None:
    """Click the Details panel's Back control ('← Back') and wait for the notes list to reappear."""
    back_re = re.compile(r"Back\s*$", re.I)
    back_ctrl = (
        _first_visible_in(panel.get_by_role("link", name=back_re))
        or _first_visible_in(panel.get_by_role("button", name=back_re))
        or _first_visible_in(panel.locator("sdf-link, a, button, [role='link'], [role='button']").filter(has_text=back_re))
        or _first_visible_in(panel.get_by_text(back_re))
    )
    if back_ctrl is None:
        raise ActionExecutionError("Could not locate visible 'Back' control inside Details panel.")
    back_ctrl.click(timeout=timeout_ms)
    page.wait_for_timeout(400)
    _wait_for_adp_busy_indicator(page, timeout_ms=timeout_ms, allow_reload_recovery=False)
    # Wait until the Details drawer closes and the notes list is visible again
    close_deadline = time.monotonic() + min(timeout_ms / 1000.0, 15.0)
    while time.monotonic() < close_deadline:
        try:
            if not panel.is_visible():
                break
        except Exception:
            break
        page.wait_for_timeout(200)
    _find_notes_table(scope, timeout_ms)


def _is_existing_pair_valid(entry: AdpNoteManifestEntry) -> tuple[bool, bool]:
    """Verify whether existing PDF and TXT files on disk are valid for resume."""
    pdf_ok = False
    if entry.pdf_path:
        try:
            verify_screenshot_pdf(Path(entry.pdf_path), min_pages=max(1, entry.pdf_page_count))
            pdf_ok = True
        except Exception:
            pdf_ok = False

    txt_ok = False
    if entry.txt_path:
        try:
            verify_note_txt(
                Path(entry.txt_path),
                expected_subject=entry.subject_raw,
                expected_description=None,
                description_status=entry.description_extraction_status
                if entry.description_extraction_status in {"extracted", "confirmed_blank"}
                else "extracted",
            )
            txt_ok = True
        except Exception:
            txt_ok = False

    return pdf_ok, txt_ok


def adp_export_employee_notes(step, ctx: ActionContext) -> ActionOutcome:
    """Enumerate and sequentially export every note for the selected employee as PDF + TXT."""
    page = ctx.page
    scope = _get_active_scope(page)

    emp_search_id = ctx.resolve_text(
        str(step.params.get("employee_search_identifier", "{input.employee_search_identifier}"))
    ).strip()
    output_root = Path(
        ctx.resolve_text(str(step.params.get("output_root", "{input.output_root}")))
    )
    employee_folder_name = (
        str(step.params.get("employee_folder_name") or ctx.inputs.get("employee_folder_name") or "").strip()
        or None
    )
    emp_folder = build_adp_employee_folder(
        output_root, emp_search_id, folder_name=employee_folder_name
    )

    identity: AdpEmployeeIdentity = ctx.runtime_cache.get("adp_selected_employee") or AdpEmployeeIdentity(
        employee_search_identifier=emp_search_id
    )
    _adp_trace(ctx, f"Starting export for '{emp_search_id}' (folder='{emp_folder.name}')...")
    _verify_selected_employee_continuity(scope, identity)

    override_manifest = ctx.runtime_cache.get("adp_manifest_path")
    if override_manifest is not None:
        manifest_path = Path(override_manifest)
    else:
        manifest_path = (ctx.run_dir / "adp_manifest.json") if ctx.run_dir else (emp_folder / "adp_manifest.json")
    prior_manifest = load_adp_manifest(manifest_path)
    prior_by_id: dict[str, AdpNoteManifestEntry] = (
        {n.note_identity: n for n in prior_manifest.notes} if prior_manifest else {}
    )

    try:
        discovered_rows, enumeration_complete = _enumerate_all_notes(
            scope, page, ctx.element_timeout_ms, ctx=ctx
        )
    except Exception:
        if ctx.run_dir:
            try:
                page.screenshot(path=str(ctx.run_dir / "diag_notes_table.png"))
                (ctx.run_dir / "diag_notes_table.html").write_text(
                    scope.locator("body").evaluate("el => el.outerHTML"), encoding="utf-8"
                )
            except Exception:
                pass
        raise

    manifest = AdpRunManifest(
        run_id=ctx.run_id or "adp_run",
        employee_search_identifier=emp_search_id,
        selected_employee_identity=identity,
        output_folder=str(emp_folder),
        enumeration_complete=enumeration_complete,
        notes_discovered=len(discovered_rows) if enumeration_complete else None,
        run_status="running",
        notes=[],
    )

    if enumeration_complete and len(discovered_rows) == 0:
        manifest.run_status = RunStatus.NO_NOTES.value
        save_adp_manifest(manifest, manifest_path)
        return ActionOutcome(
            message=f"Confirmed empty notes list (0 notes) for employee '{emp_search_id}'.",
            artifacts={
                "employee_search_identifier": emp_search_id,
                "selected_employee_name": identity.employee_name or "",
                "selected_position_id": identity.position_id or "",
                "notes_discovered": "0",
                "completed_pairs": "0",
                "failed_or_incomplete_notes": "0",
                "output_folder": str(emp_folder),
                "manifest_path": str(manifest_path),
            },
            run_status_override=RunStatus.NO_NOTES.value,
        )

    # Pre-detect stem collisions across all discovered notes so repeated Subject/Created On pairs
    # receive deterministic stable suffixes on BOTH PDF and DOCX without overwriting each other.
    stem_counts: dict[str, int] = {}
    parsed_dates: dict[str, tuple[str | None, str | None]] = {}
    for row in discovered_rows:
        nid = row["note_identity"]
        subj = row["subject_raw"]
        try:
            iso_date, _ = parse_adp_created_on(row["created_on_raw"])
            parsed_dates[nid] = (iso_date, None)
            if subj:
                base_stem = f"{sanitize_adp_subject(subj).lower()}__{iso_date}"
                stem_counts[base_stem] = stem_counts.get(base_stem, 0) + 1
        except ValueError as exc:
            parsed_dates[nid] = (None, str(exc))

    # Build initial manifest entries (preserving prior verified state on resume)
    entries_by_id: dict[str, AdpNoteManifestEntry] = {}
    for row in discovered_rows:
        nid = row["note_identity"]
        iso_date, date_err = parsed_dates[nid]
        existing = prior_by_id.get(nid)
        if existing is not None:
            entry = existing.model_copy(deep=True)
            entry.page_number = row["page_number"]
            entry.row_index_on_page = row["row_index_on_page"]
            entry.subject_raw = row["subject_raw"]
            entry.created_on_raw = row["created_on_raw"]
            entry.created_by = row["created_by"]
            if iso_date:
                entry.created_on_iso = iso_date
        else:
            entry = AdpNoteManifestEntry(
                note_identity=nid,
                occurrence_index=row["occurrence_index"],
                page_number=row["page_number"],
                row_index_on_page=row["row_index_on_page"],
                subject_raw=row["subject_raw"],
                created_on_raw=row["created_on_raw"],
                created_on_iso=iso_date,
                created_by=row["created_by"],
            )

        if not row["subject_raw"].strip():
            entry.note_status = "needs_review"
            entry.pdf_status = "skipped_review"
            entry.txt_status = "skipped_review"
            entry.error = "Subject is missing; cannot derive deterministic filename."
        elif date_err or not iso_date:
            entry.note_status = "needs_review"
            entry.pdf_status = "skipped_review"
            entry.txt_status = "skipped_review"
            entry.error = date_err or "Created On date is missing or ambiguous."
        else:
            base_stem = f"{sanitize_adp_subject(row['subject_raw']).lower()}__{iso_date}"
            needs_suffix = stem_counts.get(base_stem, 0) > 1
            pdf_p, txt_p = build_adp_note_paths(
                output_root,
                emp_search_id,
                row["subject_raw"],
                iso_date,
                nid,
                force_collision_suffix=needs_suffix,
                employee_folder_name=employee_folder_name,
            )
            # Never overwrite an unrelated existing file not already owned by this note_identity
            if not needs_suffix and existing is None and (pdf_p.exists() or txt_p.exists()):
                pdf_p, txt_p = build_adp_note_paths(
                    output_root,
                    emp_search_id,
                    row["subject_raw"],
                    iso_date,
                    nid,
                    force_collision_suffix=True,
                    employee_folder_name=employee_folder_name,
                )
            entry.pdf_path = str(pdf_p)
            entry.txt_path = str(txt_p)

        manifest.notes.append(entry)
        entries_by_id[nid] = entry

    save_adp_manifest(manifest, manifest_path)

    temp_root = Path(tempfile.mkdtemp(prefix="adp_notes_"))
    try:
        current_table_page = 1
        total_discovered = len(discovered_rows)
        print(f"[running] Discovered {total_discovered} note(s) for '{emp_search_id}'. Starting sequential export...", flush=True)
        for note_pos, row in enumerate(discovered_rows, start=1):
            nid = row["note_identity"]
            entry = entries_by_id[nid]

            if entry.note_status == "needs_review":
                print(f"[running]   [{note_pos}/{total_discovered}] Skipping '{entry.subject_raw}' (needs_review: {entry.error})", flush=True)
                continue

            # Resume check: verify existing files on disk before deciding what needs work
            pdf_valid, txt_valid = _is_existing_pair_valid(entry)
            if pdf_valid and txt_valid and entry.note_status == "completed":
                print(f"[running]   [{note_pos}/{total_discovered}] Reusing verified pair for '{entry.subject_raw}' ({entry.created_on_raw})", flush=True)
                continue

            print(f"[running]   [{note_pos}/{total_discovered}] Opening '{entry.subject_raw}' ({entry.created_on_raw})...", flush=True)

            # Ensure we are on the right employee and right table page
            _verify_selected_employee_continuity(scope, identity)
            if row["page_number"] != current_table_page:
                _go_to_notes_page(scope, page, row["page_number"], ctx.element_timeout_ms)
                current_table_page = row["page_number"]

            # Bounded safe retries (1 initial + up to 2 retries)
            last_note_err: str | None = None
            for attempt in range(1, MAX_SAFE_RETRIES + 2):
                panel_open = False
                panel: Locator | None = None
                try:
                    _close_lingering_details_drawer(scope, page)
                    _verify_selected_employee_continuity(scope, identity)
                    table = _find_notes_table(scope, ctx.element_timeout_ms)
                    if table.locator("sdf-box.small-card--list-card, .small-card--list-card").count() == 0:
                        _wait_for_ag_grid_ready(table, page, min(ctx.element_timeout_ms, 8_000))

                    # Relocate live row (handles virtualized AG-Grid scroll position as well as HTML tables)
                    ag_row_idx = row.get("ag_row_index")
                    if ag_row_idx is not None:
                        vp = table.locator(".ag-body-viewport").first
                        if vp.count() > 0 and row.get("scroll_top"):
                            try:
                                vp.evaluate("(el, y) => { el.scrollTop = y; }", row["scroll_top"])
                                page.wait_for_timeout(150)
                            except Exception:
                                pass
                        live_row = table.locator(
                            f"[role='row'][row-index='{ag_row_idx}']:not(.ag-header-row):not(.ag-row-loading)"
                        ).first
                    else:
                        live_row = _get_table_data_rows(table).nth(row["row_index_on_page"])

                    live_row.scroll_into_view_if_needed(timeout=ctx.element_timeout_ms)
                    live_row.wait_for(state="visible", timeout=ctx.element_timeout_ms)
                    cells = live_row.locator(".small-card--list-card-column, td, [role='cell'], [role='gridcell']")

                    subj_cell = _get_cell_by_spec(live_row, cells, row["subj_spec"])
                    date_cell = _get_cell_by_spec(live_row, cells, row["created_on_spec"])
                    desc_cell = _get_cell_by_spec(live_row, cells, row["desc_spec"])
                    if subj_cell is None or desc_cell is None:
                        raise ActionExecutionError(f"Could not resolve Subject/Description cells for note {nid}.")

                    # Confirm live row still matches retained Subject and Created On before clicking
                    live_subj = subj_cell.inner_text().strip()
                    live_date = date_cell.inner_text().strip() if date_cell is not None else row["created_on_raw"]
                    if live_subj != entry.subject_raw or live_date != entry.created_on_raw:
                        raise ActionExecutionError(
                            f"Row metadata drift before opening note {nid}: "
                            f"expected ({entry.subject_raw!r}, {entry.created_on_raw!r}), "
                            f"found ({live_subj!r}, {live_date!r})."
                        )

                    # Click only this row's Description link (never the Actions button)
                    desc_link = (
                        _first_visible_in(live_row.locator("a.column_note, a#note-list"))
                        or _first_visible_in(desc_cell.locator("a, sdf-link, [role='link'], button"))
                    )
                    if desc_link is None:
                        desc_link = desc_cell
                    _adp_trace(ctx, f"Clicking Description link for '{entry.subject_raw}' ({entry.created_on_raw})...")
                    desc_link.click(timeout=ctx.element_timeout_ms)
                    page.wait_for_timeout(400)
                    _wait_for_adp_busy_indicator(page, timeout_ms=10_000, allow_reload_recovery=False)

                    panel = _locate_details_panel(scope, ctx.element_timeout_ms)
                    panel_open = True
                    _verify_selected_employee_continuity(scope, identity)

                    panel_subject, full_desc, desc_status, desc_locator = _read_details_panel_fields(
                        panel, page, ctx.element_timeout_ms
                    )

                    # Verify Subject continuity between retained row and opened Details panel
                    if normalize_text(panel_subject) != normalize_text(entry.subject_raw):
                        entry.note_status = "needs_review"
                        entry.pdf_status = "skipped_review"
                        entry.txt_status = "skipped_review"
                        entry.error = (
                            f"Subject mismatch between list row ('{entry.subject_raw}') "
                            f"and Details panel ('{panel_subject}'). Refused to export."
                        )
                        entry.timestamp_with_offset = _local_iso_now()
                        save_adp_manifest(manifest, manifest_path)
                        _click_details_back(panel, scope, page, ctx.element_timeout_ms)
                        panel_open = False
                        last_note_err = None
                        break

                    entry.description_extraction_status = desc_status
                    entry.description_sha256 = hashlib.sha256(full_desc.encode("utf-8")).hexdigest()
                    entry.description_length = len(full_desc)

                    # Repair/create PDF only if missing or invalid
                    pdf_target = Path(entry.pdf_path)  # type: ignore[arg-type]
                    txt_target = Path(entry.txt_path)  # type: ignore[arg-type]
                    note_tmp_dir = temp_root / short_stable_id(nid, 10)

                    if not pdf_valid:
                        pngs = capture_details_panel_screenshots(
                            panel, desc_locator, note_tmp_dir, short_stable_id(nid, 8)
                        )
                        _, page_count = build_screenshot_pdf(
                            pngs,
                            pdf_target,
                            subject_raw=entry.subject_raw,
                            created_on_raw=entry.created_on_raw,
                            employee_search_id=emp_search_id,
                            employee_name=identity.employee_name,
                            position_id=identity.position_id,
                            temp_dir=note_tmp_dir,
                        )
                        entry.pdf_status = "verified"
                        entry.pdf_page_count = page_count
                        pdf_valid = True
                        # Clean up temporary PNGs only after PDF verification succeeds
                        for png in pngs:
                            try:
                                if png.exists():
                                    png.unlink()
                            except Exception:
                                pass

                    # Repair/create UTF-8 .txt only if missing or invalid
                    if not txt_valid:
                        build_note_txt(
                            txt_target,
                            employee_search_id=emp_search_id,
                            employee_name=identity.employee_name,
                            position_id=identity.position_id,
                            subject_raw=entry.subject_raw,
                            created_on_raw=entry.created_on_raw,
                            created_on_iso=entry.created_on_iso or "",
                            created_by=entry.created_by,
                            note_identity=nid,
                            description_text=full_desc,
                            description_status=desc_status,
                            temp_dir=note_tmp_dir,
                        )
                        entry.txt_status = "verified"
                        txt_valid = True

                    # Final pair check before checkpointing & leaving this note
                    verify_screenshot_pdf(pdf_target, min_pages=max(1, entry.pdf_page_count))
                    verify_note_txt(
                        txt_target,
                        expected_subject=entry.subject_raw,
                        expected_description=full_desc,
                        description_status=desc_status,
                    )

                    entry.note_status = "completed"
                    entry.error = None
                    entry.timestamp_with_offset = _local_iso_now()
                    save_adp_manifest(manifest, manifest_path)

                    _click_details_back(panel, scope, page, ctx.element_timeout_ms)
                    panel_open = False
                    last_note_err = None
                    break

                except (SessionExpiredError, DurableRecordingError):
                    # Identity/auth loss or durable recording failure: stop immediately
                    raise
                except Exception as exc:
                    if _is_login_screen_visible(page):
                        raise SessionExpiredError("ADP session expired; login screen detected.") from exc
                    if ctx.run_dir and attempt == 1:
                        try:
                            page.screenshot(path=str(ctx.run_dir / f"diag_note_{note_pos:02d}.png"))
                            (ctx.run_dir / f"diag_note_{note_pos:02d}.html").write_text(
                                scope.locator("body").evaluate("el => el.outerHTML"), encoding="utf-8"
                            )
                        except Exception:
                            pass
                    clean_err = sanitize_error_text(str(exc), ctx.credentials)
                    last_note_err = clean_err
                    if panel_open and panel is not None:
                        try:
                            _click_details_back(panel, scope, page, min(ctx.element_timeout_ms, 8_000))
                            panel_open = False
                        except Exception:
                            _close_lingering_details_drawer(scope, page)
                            panel_open = False
                    else:
                        _close_lingering_details_drawer(scope, page)
                    if attempt <= MAX_SAFE_RETRIES:
                        continue

            if last_note_err is not None:
                entry.error = last_note_err
                if pdf_valid or txt_valid:
                    entry.note_status = "partial"
                else:
                    entry.note_status = "failed"
                if not pdf_valid:
                    entry.pdf_status = "failed"
                if not txt_valid:
                    entry.txt_status = "failed"
                if entry.description_extraction_status == "pending":
                    entry.description_extraction_status = "extraction_unresolved"
                entry.timestamp_with_offset = _local_iso_now()
                save_adp_manifest(manifest, manifest_path)

                # Continue to independent notes ONLY after confirming same-employee list is restored
                _verify_selected_employee_continuity(scope, identity)
                _find_notes_table(scope, ctx.element_timeout_ms)

    except SessionExpiredError as exc:
        clean_err = sanitize_error_text(str(exc), ctx.credentials)
        manifest.errors.append(clean_err)
        completed_so_far = sum(1 for n in manifest.notes if n.note_status == "completed")
        manifest.run_status = RunStatus.PARTIAL.value if completed_so_far > 0 else RunStatus.FAILED.value
        save_adp_manifest(manifest, manifest_path)
        if completed_so_far == 0:
            raise ActionExecutionError(clean_err) from exc
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    # Compute final verified run status
    completed_notes = [n for n in manifest.notes if n.note_status == "completed"]
    incomplete_notes = [n for n in manifest.notes if n.note_status != "completed"]
    verified_paths: list[str] = []
    for n in manifest.notes:
        if n.pdf_status == "verified" and n.pdf_path:
            verified_paths.append(n.pdf_path)
        if n.txt_status == "verified" and n.txt_path:
            verified_paths.append(n.txt_path)

    if manifest.run_status not in {RunStatus.PARTIAL.value, RunStatus.FAILED.value}:
        if enumeration_complete and len(incomplete_notes) == 0 and len(completed_notes) == len(manifest.notes):
            manifest.run_status = RunStatus.COMPLETED.value
        elif len(completed_notes) > 0 or len(verified_paths) > 0:
            manifest.run_status = RunStatus.PARTIAL.value
        else:
            manifest.run_status = RunStatus.FAILED.value

    save_adp_manifest(manifest, manifest_path)

    summary_artifacts = {
        "employee_search_identifier": emp_search_id,
        "selected_employee_name": identity.employee_name or "",
        "selected_position_id": identity.position_id or "",
        "notes_discovered": str(manifest.notes_discovered) if manifest.notes_discovered is not None else "unknown",
        "completed_pairs": str(len(completed_notes)),
        "failed_or_incomplete_notes": str(len(incomplete_notes)),
        "output_folder": str(emp_folder),
        "manifest_path": str(manifest_path),
    }

    msg = (
        f"ADP Employee Notes export for '{emp_search_id}': "
        f"{len(completed_notes)}/{manifest.notes_discovered if manifest.notes_discovered is not None else '?'} "
        f"note pair(s) completed, {len(incomplete_notes)} incomplete/failed. "
        f"Output folder: {emp_folder}"
    )

    if manifest.run_status == RunStatus.FAILED.value:
        raise ActionExecutionError(msg)

    return ActionOutcome(
        message=msg,
        output_paths=verified_paths,
        artifacts=summary_artifacts,
        run_status_override=(
            RunStatus.PARTIAL.value if manifest.run_status == RunStatus.PARTIAL.value else None
        ),
    )

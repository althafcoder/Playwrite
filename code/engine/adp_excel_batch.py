"""ADP Employee Notes Excel Batch I/O, status/name matching, atomic source updates, and reporting."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from .actions import atomic_replace_file
from .download import sanitize_windows_component

DEFAULT_ADP_EXCEL_DIR = Path(r"C:\Users\c1755\Documents\ADP_excel")
DEFAULT_ADP_OUTPUT_ROOT = Path(r"C:\Users\c1755\Documents\ADP_Employee_Notes")
DEFAULT_ADP_REPORT_DIR = Path(r"C:\Users\c1755\Documents\ADP_excel\reports")

# Standard Excel outcome remarks written to Column L ('Notes')
ADP_BATCH_NOTE_COMPLETED = "Completed"
ADP_BATCH_NOTE_NO_NOTES = "Notes not available"
ADP_BATCH_NOTE_NAME_MISMATCH = "Name mismatch"
ADP_BATCH_NOTE_NOT_FOUND = "Not found"
ADP_BATCH_NOTE_STATUS_MISMATCH = "Status mismatch"
ADP_BATCH_NOTE_AMBIGUOUS = "Ambiguous match"
ADP_BATCH_NOTE_PARTIAL = "Partial"
ADP_BATCH_NOTE_FAILED = "Failed"

OUTPUT_COLUMN_HEADERS = [
    "Web ID",
    "Web Name",
    "Portal Count",
    "Folder Count",
    "Start Time",
    "End Time",
    "Tot Secs",
    "Notes",
]

# Generational suffixes ignored during flexible employee name comparison
_GENERATIONAL_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}

# Trailing Position ID pattern inside Reference Folder Name column (e.g. 'Woll, Jeremy-EJI000700')
_TRAILING_POS_ID_RE = re.compile(r"[-_]([A-Z]{2,5}\d{4,10})\s*$", re.I)

_STATUS_CANONICAL_MAP = {
    "term": "terminated",
    "terminated": "terminated",
    "t": "terminated",
    "active": "active",
    "a": "active",
    "leave": "leave",
    "loa": "leave",
    "leave of absence": "leave",
    "on leave": "leave",
    "inactive": "inactive",
    "retired": "retired",
    "deceased": "deceased",
}


class AdpExcelBatchConfigError(RuntimeError):
    """Raised when ADP Excel workbook discovery, header validation, or output config fails."""


class AdpSourceWorkbookLockedError(RuntimeError):
    """Raised when the ADP source Excel workbook is locked (e.g. open in Microsoft Excel)."""


def _norm_header(val: Any) -> str:
    if val is None:
        return ""
    return " ".join(str(val).split()).casefold()


def normalize_adp_status(raw: str | None) -> str:
    """Normalize ADP/Excel employee status values (e.g. 'Term' <-> 'Terminated', 'Active' <-> 'Active')."""
    if not raw:
        return ""
    cleaned = " ".join(str(raw).strip().split()).casefold()
    if cleaned in _STATUS_CANONICAL_MAP:
        return _STATUS_CANONICAL_MAP[cleaned]
    if cleaned.startswith("term"):
        return "terminated"
    if cleaned.startswith("active"):
        return "active"
    if "leave" in cleaned:
        return "leave"
    return cleaned


def _core_name_tokens(value: str | None) -> set[str]:
    """Extract normalized name tokens, ignoring punctuation, generational suffixes, and single-letter initials."""
    if not value:
        return set()
    raw_tokens = re.findall(r"[a-z0-9]+", value.casefold())
    tokens = {
        tok
        for tok in raw_tokens
        if len(tok) >= 2 and tok not in _GENERATIONAL_SUFFIXES
    }
    return tokens


def verify_employee_name_match(excel_name: str | None, portal_name: str | None) -> bool:
    """Strictly verify whether the employee name from Excel matches the ADP website name.

    Handles:
    - Reversed order: 'Gilbert, John' <-> 'John Gilbert'
    - Middle names on ADP card: 'Gilbert, John' <-> 'John Cassanova Gilbert'
    - Generational suffixes: 'Joshua Fanning' <-> 'Fanning II, Joshua'

    Rejects genuine mismatches:
    - 'Scott Lawrence' vs 'Lawrence, Jeffery' -> False
    """
    if not excel_name or not excel_name.strip():
        return True
    if not portal_name or not portal_name.strip():
        return False

    norm_e = " ".join(excel_name.split()).casefold()
    norm_p = " ".join(portal_name.split()).casefold()
    if norm_e == norm_p:
        return True

    toks_e = _core_name_tokens(excel_name)
    toks_p = _core_name_tokens(portal_name)
    if not toks_e or not toks_p:
        return False

    # Every core token of the shorter name must appear in the longer name
    # (prevents 'Scott Lawrence' matching 'Lawrence, Jeffery' where 'scott' is absent).
    smaller, larger = (toks_e, toks_p) if len(toks_e) <= len(toks_p) else (toks_p, toks_e)
    return smaller.issubset(larger)


def extract_position_id_hint(folder_name_or_pos: str | None) -> str | None:
    """Extract a Position ID (e.g. 'EJI000700', 'KF7000270') from a Folder Name or Position ID cell."""
    if not folder_name_or_pos:
        return None
    text = str(folder_name_or_pos).strip()
    if not text:
        return None
    m = _TRAILING_POS_ID_RE.search(text)
    if m:
        return m.group(1).upper()
    if re.fullmatch(r"[A-Z]{2,5}\d{4,10}", text, re.I):
        return text.upper()
    return None


def build_adp_batch_folder_name(
    ass_id: str,
    employee_name: str,
    *,
    position_id: str | None = None,
    include_position_id: bool = False,
    max_len: int = 90,
) -> str:
    """Build deterministic Windows-safe '<Ass ID>_<Employee Name>[_<Position ID>]' folder name."""
    safe_id = sanitize_windows_component(ass_id.strip(), fallback="employee", max_len=32)
    # Replace commas & whitespace with single underscores for crisp Windows folder names
    cleaned_name = re.sub(r"[\s,]+", "_", employee_name.strip()).strip("_")
    pos_suffix = ""
    if include_position_id and position_id and position_id.strip():
        safe_pos = sanitize_windows_component(position_id.strip().upper(), fallback="pos", max_len=24)
        pos_suffix = f"_{safe_pos}"

    budget_name = max(12, max_len - len(safe_id) - 1 - len(pos_suffix))
    safe_name = sanitize_windows_component(cleaned_name, fallback="employee", max_len=budget_name)
    combined = f"{safe_id}_{safe_name}{pos_suffix}"
    return sanitize_windows_component(combined, fallback=safe_id, max_len=max_len)


@dataclass(frozen=True)
class AdpEmployeeInputRow:
    sheet_name: str
    row_number: int  # 1-based Excel row number
    ass_id: str
    employee_name: str
    status: str
    folder_name_ref: str | None = None
    position_id_hint: str | None = None
    is_duplicate_ass_id: bool = False
    existing_notes: str = ""

    @property
    def row_key(self) -> str:
        """Stable checkpoint key for one Excel row (distinguishes duplicate Ass IDs by row number)."""
        return f"row_{self.row_number}:{self.ass_id}"


@dataclass
class AdpEmployeeBatchResult:
    source_workbook: str
    worksheet: str
    source_row: int
    ass_id: str
    employee_name: str
    expected_status: str
    web_id: str = ""
    web_name: str = ""
    web_status: str = ""
    folder_path: str = ""
    portal_count: int | None = None
    folder_count: int | None = None
    start_time: str = ""
    end_time: str = ""
    tot_secs: float | None = None
    notes: str = ""
    status_code: str = "pending"  # completed | no_notes | name_mismatch | not_found | status_mismatch | ambiguous | partial | failed
    error: str = ""
    manifest_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_workbook": self.source_workbook,
            "worksheet": self.worksheet,
            "source_row": self.source_row,
            "ass_id": self.ass_id,
            "employee_name": self.employee_name,
            "expected_status": self.expected_status,
            "web_id": self.web_id,
            "web_name": self.web_name,
            "web_status": self.web_status,
            "folder_path": self.folder_path,
            "portal_count": self.portal_count,
            "folder_count": self.folder_count,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "tot_secs": self.tot_secs,
            "notes": self.notes,
            "status_code": self.status_code,
            "error": self.error,
            "manifest_path": self.manifest_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdpEmployeeBatchResult":
        return cls(
            source_workbook=str(data.get("source_workbook", "")),
            worksheet=str(data.get("worksheet", "")),
            source_row=int(data["source_row"]),
            ass_id=str(data.get("ass_id", "")),
            employee_name=str(data.get("employee_name", "")),
            expected_status=str(data.get("expected_status", "")),
            web_id=str(data.get("web_id", "")),
            web_name=str(data.get("web_name", "")),
            web_status=str(data.get("web_status", "")),
            folder_path=str(data.get("folder_path", "")),
            portal_count=data.get("portal_count"),
            folder_count=data.get("folder_count"),
            start_time=str(data.get("start_time", "")),
            end_time=str(data.get("end_time", "")),
            tot_secs=data.get("tot_secs"),
            notes=str(data.get("notes", "")),
            status_code=str(data.get("status_code", "pending")),
            error=str(data.get("error", "")),
            manifest_path=str(data.get("manifest_path", "")),
        )


def select_adp_workbook(
    *,
    workbook_path: Path | None = None,
    input_dir: Path = DEFAULT_ADP_EXCEL_DIR,
) -> Path:
    """Resolve the ADP Excel input workbook (explicit path or single .xlsx inside input_dir)."""
    if workbook_path is not None:
        resolved = workbook_path.expanduser().resolve()
        if not resolved.exists() or not resolved.is_file():
            raise AdpExcelBatchConfigError(f"ADP Excel workbook not found: {resolved}")
        if resolved.suffix.lower() != ".xlsx":
            raise AdpExcelBatchConfigError(f"ADP workbook must be an .xlsx file: {resolved}")
        return resolved

    resolved_dir = input_dir.expanduser().resolve()
    if not resolved_dir.exists() or not resolved_dir.is_dir():
        raise AdpExcelBatchConfigError(f"ADP Excel input directory does not exist: {resolved_dir}")

    candidates = sorted(
        p
        for p in resolved_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() == ".xlsx"
        and not p.name.startswith("~$")
        and "_backup_" not in p.stem.lower()
        and not p.stem.lower().startswith("adp_batch_report_")
    )
    if len(candidates) == 0:
        raise AdpExcelBatchConfigError(
            f"No .xlsx workbook found in {resolved_dir}. Place your ADP Excel file there or pass --workbook."
        )
    if len(candidates) > 1:
        names = ", ".join(p.name for p in candidates)
        raise AdpExcelBatchConfigError(
            f"Multiple .xlsx workbooks found in {resolved_dir}: {names}. "
            "Keep only one input workbook or pass --workbook <exact_path>."
        )
    return candidates[0].resolve()


def _find_adp_header_row(ws: Any) -> tuple[int, dict[str, int]]:
    """Locate the header row (within first 15 rows) containing Ass ID and Employee Name."""
    max_scan = min(ws.max_row or 1, 15)
    for row_idx in range(1, max_scan + 1):
        row_map: dict[str, int] = {}
        for col_idx in range(1, (ws.max_column or 1) + 1):
            norm = _norm_header(ws.cell(row=row_idx, column=col_idx).value)
            if norm:
                row_map[norm] = col_idx
        has_ass_id = any(k in row_map for k in ("ass id", "associate id", "emp id", "employee id"))
        has_emp_name = any(k in row_map for k in ("employee name", "emp name", "name"))
        if has_ass_id and has_emp_name:
            return row_idx, row_map
    raise AdpExcelBatchConfigError(
        f"Worksheet '{ws.title}' does not contain required headers 'Ass ID' and 'Employee Name'."
    )


def _lookup_col(header_map: dict[str, int], aliases: tuple[str, ...]) -> int | None:
    for alias in aliases:
        if alias in header_map:
            return header_map[alias]
    return None


def load_adp_employee_rows(
    workbook_path: Path,
    *,
    sheet_name: str | None = None,
) -> tuple[str, int, list[AdpEmployeeInputRow]]:
    """Load all nonblank employee rows from the ADP Excel workbook."""
    wb = load_workbook(filename=str(workbook_path), data_only=True)
    try:
        if sheet_name:
            if sheet_name not in wb.sheetnames:
                raise AdpExcelBatchConfigError(
                    f"Worksheet '{sheet_name}' not found in {workbook_path.name}. "
                    f"Available sheets: {', '.join(wb.sheetnames)}."
                )
            ws = wb[sheet_name]
        else:
            ws = wb.active

        header_row, header_map = _find_adp_header_row(ws)
        ass_id_col = _lookup_col(header_map, ("ass id", "associate id", "emp id", "employee id"))
        name_col = _lookup_col(header_map, ("employee name", "emp name", "name"))
        status_col = _lookup_col(header_map, ("status", "emp status", "employee status"))
        folder_col = _lookup_col(header_map, ("folder name", "folder"))
        pos_id_col = _lookup_col(header_map, ("position id", "pos id"))
        notes_col = _lookup_col(header_map, ("notes", "remarks"))

        if ass_id_col is None or name_col is None:
            raise AdpExcelBatchConfigError(
                f"Worksheet '{ws.title}' is missing 'Ass ID' or 'Employee Name' column."
            )

        raw_records: list[tuple[int, str, str, str, str | None, str | None, str]] = []
        id_counts: dict[str, int] = {}

        for r_idx in range(header_row + 1, (ws.max_row or header_row) + 1):
            raw_id = ws.cell(row=r_idx, column=ass_id_col).value
            if raw_id is None or not str(raw_id).strip():
                continue
            ass_id = str(raw_id).strip()
            raw_name = ws.cell(row=r_idx, column=name_col).value
            emp_name = str(raw_name).strip() if raw_name is not None else ""
            raw_status = ws.cell(row=r_idx, column=status_col).value if status_col else None
            status_val = str(raw_status).strip() if raw_status is not None else ""
            raw_folder = ws.cell(row=r_idx, column=folder_col).value if folder_col else None
            folder_ref = str(raw_folder).strip() if raw_folder is not None else None
            raw_pos = ws.cell(row=r_idx, column=pos_id_col).value if pos_id_col else None
            pos_hint = extract_position_id_hint(str(raw_pos)) if raw_pos is not None else None
            if not pos_hint and folder_ref:
                pos_hint = extract_position_id_hint(folder_ref)
            raw_notes = ws.cell(row=r_idx, column=notes_col).value if notes_col else None
            existing_notes = str(raw_notes).strip() if raw_notes is not None else ""

            id_key = ass_id.upper()
            id_counts[id_key] = id_counts.get(id_key, 0) + 1
            raw_records.append((r_idx, ass_id, emp_name, status_val, folder_ref, pos_hint, existing_notes))

        rows = [
            AdpEmployeeInputRow(
                sheet_name=ws.title,
                row_number=r_idx,
                ass_id=ass_id,
                employee_name=emp_name,
                status=status_val,
                folder_name_ref=folder_ref,
                position_id_hint=pos_hint,
                is_duplicate_ass_id=(id_counts[ass_id.upper()] > 1),
                existing_notes=existing_notes,
            )
            for (r_idx, ass_id, emp_name, status_val, folder_ref, pos_hint, existing_notes) in raw_records
        ]
        return ws.title, header_row, rows
    finally:
        wb.close()


def compute_adp_input_fingerprint(rows: list[AdpEmployeeInputRow]) -> str:
    payload = "|".join(f"{r.row_number}:{r.ass_id}:{r.employee_name}:{r.status}" for r in rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_adp_report_path(report_dir: Path, run_id: str) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    safe_id = sanitize_windows_component(run_id, fallback="adp_batch", max_len=80)
    return (report_dir / f"adp_batch_report_{safe_id}.xlsx").resolve()


class AdpSourceWorkbookUpdater:
    """Safely updates output columns (Web ID, Web Name, Portal Count, Folder Count, Start/End/Tot Secs, Notes)
    in the source ADP Excel workbook without ever modifying input columns (Ass ID, Employee Name, Status, Folder Name).
    """

    def __init__(self, workbook_path: Path, sheet_name: str, header_row: int) -> None:
        self.workbook_path = workbook_path.resolve()
        self.sheet_name = sheet_name
        self.header_row = header_row
        self.backup_path: Path | None = None

    def create_backup_once(self) -> Path:
        if self.backup_path is not None and self.backup_path.exists():
            return self.backup_path
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = self.workbook_path.with_name(
            f"{self.workbook_path.stem}_backup_{stamp}{self.workbook_path.suffix}"
        )
        shutil.copy2(str(self.workbook_path), str(backup))
        self.backup_path = backup
        return backup

    def apply_results(self, results: list[AdpEmployeeBatchResult]) -> None:
        if not results:
            return
        self.create_backup_once()

        try:
            wb = load_workbook(filename=str(self.workbook_path))
        except PermissionError as exc:
            raise AdpSourceWorkbookLockedError(
                f"Source workbook is locked/open in another program: {self.workbook_path}"
            ) from exc

        try:
            ws = wb[self.sheet_name]
            _, header_map = _find_adp_header_row(ws)

            # Ensure all 8 output columns exist (reuse existing columns B, D, G-L in-place!)
            col_indices: dict[str, int] = {}
            next_col = (ws.max_column or 1) + 1
            for col_name in OUTPUT_COLUMN_HEADERS:
                norm = _norm_header(col_name)
                if norm in header_map:
                    col_indices[col_name] = header_map[norm]
                else:
                    ws.cell(row=self.header_row, column=next_col, value=col_name).font = Font(bold=True)
                    col_indices[col_name] = next_col
                    header_map[norm] = next_col
                    next_col += 1

            for res in results:
                r = res.source_row
                ws.cell(row=r, column=col_indices["Web ID"], value=res.web_id or None)
                ws.cell(row=r, column=col_indices["Web Name"], value=res.web_name or None)
                ws.cell(row=r, column=col_indices["Portal Count"], value=res.portal_count)
                ws.cell(row=r, column=col_indices["Folder Count"], value=res.folder_count)
                ws.cell(row=r, column=col_indices["Start Time"], value=res.start_time or None)
                ws.cell(row=r, column=col_indices["End Time"], value=res.end_time or None)
                ws.cell(row=r, column=col_indices["Tot Secs"], value=res.tot_secs)
                ws.cell(row=r, column=col_indices["Notes"], value=res.notes or None)

            tmp_path = self.workbook_path.with_name(
                f".{self.workbook_path.stem}.tmp_{int(time.time() * 1000)}{self.workbook_path.suffix}"
            )
            wb.save(str(tmp_path))
            try:
                atomic_replace_file(tmp_path, self.workbook_path)
            except PermissionError as exc:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except Exception:
                    pass
                raise AdpSourceWorkbookLockedError(
                    f"Source workbook is currently open/locked in Excel: {self.workbook_path}"
                ) from exc
        finally:
            wb.close()


def write_adp_batch_report(
    report_path: Path,
    results: list[AdpEmployeeBatchResult],
    *,
    run_id: str,
    source_workbook: Path,
    worksheet: str,
    output_root: Path,
) -> Path:
    """Write a standalone Excel summary & per-employee report workbook."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()

    ws = wb.active
    ws.title = "Employee Results"
    headers = [
        "Source Row",
        "Ass ID",
        "Web ID",
        "Employee Name",
        "Web Name",
        "Excel Status",
        "Web Status",
        "Portal Count",
        "Folder Count",
        "Start Time",
        "End Time",
        "Tot Secs",
        "Notes",
        "Saved Folder Path",
        "Error",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    for res in results:
        ws.append(
            [
                res.source_row,
                res.ass_id,
                res.web_id,
                res.employee_name,
                res.web_name,
                res.expected_status,
                res.web_status,
                res.portal_count,
                res.folder_count,
                res.start_time,
                res.end_time,
                res.tot_secs,
                res.notes,
                res.folder_path,
                res.error,
            ]
        )

    ws_sum = wb.create_sheet("Summary")
    ws_sum.append(["Metric", "Value"])
    for cell in ws_sum[1]:
        cell.font = Font(bold=True)
    counts: dict[str, int] = {}
    for res in results:
        counts[res.status_code] = counts.get(res.status_code, 0) + 1
    ws_sum.append(["Run ID", run_id])
    ws_sum.append(["Source Workbook", str(source_workbook)])
    ws_sum.append(["Worksheet", worksheet])
    ws_sum.append(["Output Root", str(output_root)])
    ws_sum.append(["Rows Processed", len(results)])
    for code, cnt in sorted(counts.items()):
        ws_sum.append([f"Status: {code}", cnt])

    tmp_path = report_path.with_name(f"{report_path.stem}.tmp{report_path.suffix}")
    wb.save(str(tmp_path))
    wb.close()
    atomic_replace_file(tmp_path, report_path)
    return report_path

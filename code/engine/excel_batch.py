"""Excel batch input discovery, validation, atomic source updates, and report generation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

DEFAULT_BATCH_INPUT_DIR = Path(r"C:\Users\c1755\Documents\auto_excel")
DEFAULT_BATCH_DOWNLOAD_ROOT = Path(r"C:\Users\c1755\Documents\auto_excel\downloads")
DEFAULT_BATCH_REPORT_DIR = Path(r"C:\Users\c1755\Documents\auto_excel\reports")
DEFAULT_PROSPECT_COLUMN = "Prospect Name"

RESULT_COLUMNS = [
    "Status",
    "Available Loss Run Count",
    "Downloaded File Count",
    "Failed File Count",
    "Saved Folder Path",
    "Result Excel Path",
    "Error / Remarks",
    "Processed At",
    "Run ID",
]

BATCH_STATUS_COMPLETED = "Completed"
BATCH_STATUS_PARTIAL = "Partial"
BATCH_STATUS_NO_LOSS_RUNS = "No Loss Runs"
BATCH_STATUS_NOT_FOUND = "Not Found"
BATCH_STATUS_NEEDS_REVIEW = "Needs Review"
BATCH_STATUS_FAILED = "Failed"


class ExcelBatchConfigError(RuntimeError):
    """Raised when workbook selection, worksheet/header validation, or write checks fail."""


class SourceWorkbookLockedError(RuntimeError):
    """Raised when the source workbook is locked (e.g. open in Excel)."""


class SourceWorkbookConflictError(RuntimeError):
    """Raised when the source workbook's prospect input row was modified externally."""


@dataclass(frozen=True)
class ProspectInputRow:
    sheet_name: str
    row_number: int  # 1-based Excel row number
    prospect_name: str
    prospect_id: str | None = None
    quote_id: str | None = None
    formula_error: str | None = None


@dataclass
class AttachmentRecord:
    source_row: int
    requested_prospect_name: str
    matched_portal_name: str
    attachment_id: str
    original_filename: str
    file_type: str
    file_folder_path: str = ""
    saved_file_path: str = ""
    verified_size_bytes: int | None = None
    file_status: str = "Pending"  # Verified | Reused | Failed | Unclear | Pending
    error: str = ""
    completed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_row": self.source_row,
            "requested_prospect_name": self.requested_prospect_name,
            "matched_portal_name": self.matched_portal_name,
            "attachment_id": self.attachment_id,
            "original_filename": self.original_filename,
            "file_type": self.file_type,
            "file_folder_path": self.file_folder_path,
            "saved_file_path": self.saved_file_path,
            "verified_size_bytes": self.verified_size_bytes,
            "file_status": self.file_status,
            "error": self.error,
            "completed_at": self.completed_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AttachmentRecord:
        return cls(
            source_row=int(data["source_row"]),
            requested_prospect_name=str(data.get("requested_prospect_name", "")),
            matched_portal_name=str(data.get("matched_portal_name", "")),
            attachment_id=str(data.get("attachment_id", "")),
            original_filename=str(data.get("original_filename", "")),
            file_type=str(data.get("file_type", "")),
            file_folder_path=str(data.get("file_folder_path", "")),
            saved_file_path=str(data.get("saved_file_path", "")),
            verified_size_bytes=data.get("verified_size_bytes"),
            file_status=str(data.get("file_status", "Pending")),
            error=str(data.get("error", "")),
            completed_at=str(data.get("completed_at", "")),
        )


@dataclass
class ProspectBatchResult:
    source_workbook: str
    worksheet: str
    source_row: int
    requested_prospect_name: str
    matched_portal_name: str = ""
    portal_id: str = ""
    status: str = ""
    available_count: int | None = None
    downloaded_count: int = 0
    failed_count: int | None = None
    saved_folder_path: str = ""
    result_excel_path: str = ""
    error_remarks: str = ""
    processed_at: str = ""
    run_id: str = ""
    source_update_status: str = "pending"  # updated | pending_lock | conflict | skipped | pending
    attachments: list[AttachmentRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_workbook": self.source_workbook,
            "worksheet": self.worksheet,
            "source_row": self.source_row,
            "requested_prospect_name": self.requested_prospect_name,
            "matched_portal_name": self.matched_portal_name,
            "portal_id": self.portal_id,
            "status": self.status,
            "available_count": self.available_count,
            "downloaded_count": self.downloaded_count,
            "failed_count": self.failed_count,
            "saved_folder_path": self.saved_folder_path,
            "result_excel_path": self.result_excel_path,
            "error_remarks": self.error_remarks,
            "processed_at": self.processed_at,
            "run_id": self.run_id,
            "source_update_status": self.source_update_status,
            "attachments": [a.to_dict() for a in self.attachments],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProspectBatchResult:
        return cls(
            source_workbook=str(data.get("source_workbook", "")),
            worksheet=str(data.get("worksheet", "")),
            source_row=int(data["source_row"]),
            requested_prospect_name=str(data.get("requested_prospect_name", "")),
            matched_portal_name=str(data.get("matched_portal_name", "")),
            portal_id=str(data.get("portal_id", "")),
            status=str(data.get("status", "")),
            available_count=data.get("available_count"),
            downloaded_count=int(data.get("downloaded_count", 0)),
            failed_count=data.get("failed_count"),
            saved_folder_path=str(data.get("saved_folder_path", "")),
            result_excel_path=str(data.get("result_excel_path", "")),
            error_remarks=str(data.get("error_remarks", "")),
            processed_at=str(data.get("processed_at", "")),
            run_id=str(data.get("run_id", "")),
            source_update_status=str(data.get("source_update_status", "pending")),
            attachments=[AttachmentRecord.from_dict(a) for a in data.get("attachments", [])],
        )


def _norm_header(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split()).casefold()


def _is_ignored_workbook_name(name: str) -> bool:
    low = name.lower()
    if low.startswith("~$"):
        return True
    if low.startswith("iq_acord_loss_runs_"):
        return True
    if ".backup_" in low or "_backup_" in low or low.endswith(".tmp.xlsx"):
        return True
    return False


def select_input_workbook(
    *,
    workbook_path: Path | None = None,
    input_dir: Path | None = None,
) -> Path:
    """Resolve and validate the single eligible .xlsx input workbook before browser startup."""
    if workbook_path is not None:
        candidate = workbook_path.expanduser().resolve()
        if not candidate.exists():
            raise ExcelBatchConfigError(f"Input workbook not found: {candidate}")
        if not candidate.is_file():
            raise ExcelBatchConfigError(
                f"Expected an .xlsx file path, but got a directory: {candidate}. "
                "Use --input-dir for directory discovery or pass an exact .xlsx path."
            )
        if candidate.suffix.lower() != ".xlsx":
            raise ExcelBatchConfigError(
                f"Unsupported workbook format '{candidate.suffix}' for {candidate}. "
                "Only .xlsx workbooks are supported."
            )
        return candidate

    search_dir = (input_dir or DEFAULT_BATCH_INPUT_DIR).expanduser().resolve()
    if not search_dir.exists() or not search_dir.is_dir():
        raise ExcelBatchConfigError(
            f"Input directory does not exist: {search_dir}. "
            "Create it or pass --workbook <exact-path.xlsx>."
        )

    candidates: list[Path] = []
    unsupported: list[str] = []
    for child in sorted(search_dir.iterdir()):
        if not child.is_file():
            continue
        if _is_ignored_workbook_name(child.name):
            continue
        ext = child.suffix.lower()
        if ext == ".xlsx":
            candidates.append(child.resolve())
        elif ext in {".xls", ".xlsm", ".xlsb", ".csv"}:
            unsupported.append(child.name)

    if len(candidates) == 0:
        extra = (
            f" (Found unsupported file(s): {', '.join(unsupported)} — only .xlsx is supported.)"
            if unsupported
            else ""
        )
        raise ExcelBatchConfigError(
            f"No eligible .xlsx input workbook found directly inside {search_dir}.{extra} "
            "Provide an exact workbook path with --workbook <path.xlsx>."
        )

    if len(candidates) > 1:
        listed = "\n".join(f"  - {p.name}" for p in candidates)
        raise ExcelBatchConfigError(
            f"Multiple eligible .xlsx workbooks found in {search_dir}:\n{listed}\n"
            "Refusing to choose arbitrarily. Pass an exact path with --workbook <path.xlsx>."
        )

    return candidates[0]


def validate_output_directories(download_root: Path, report_dir: Path) -> None:
    """Ensure download_root and report_dir exist and are writable before browser startup."""
    for label, directory in (("download_root", download_root), ("report_dir", report_dir)):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / f".write_test_{os.getpid()}.tmp"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except Exception as exc:
            raise ExcelBatchConfigError(
                f"Output directory '{label}' ({directory}) is not writable: {exc}"
            ) from exc


def load_prospect_rows(
    workbook_path: Path,
    *,
    sheet_name: str | None = None,
    prospect_column: str = DEFAULT_PROSPECT_COLUMN,
) -> tuple[str, int, list[ProspectInputRow]]:
    """Read nonblank prospect rows from the selected worksheet.

    Returns (selected_sheet_name, header_row_index, list[ProspectInputRow]).
    """
    target_norm = _norm_header(prospect_column)
    if not target_norm:
        raise ExcelBatchConfigError("Configured prospect column name cannot be empty.")

    try:
        wb_raw = load_workbook(filename=str(workbook_path), data_only=False)
        wb_val = load_workbook(filename=str(workbook_path), data_only=True)
    except Exception as exc:
        raise ExcelBatchConfigError(f"Failed to open workbook {workbook_path}: {exc}") from exc

    try:
        if sheet_name:
            if sheet_name not in wb_raw.sheetnames:
                raise ExcelBatchConfigError(
                    f"Worksheet '{sheet_name}' not found in {workbook_path.name}. "
                    f"Available sheets: {', '.join(wb_raw.sheetnames)}."
                )
            sheets_to_check = [wb_raw[sheet_name]]
        else:
            sheets_to_check = [
                wb_raw[name] for name in wb_raw.sheetnames if wb_raw[name].sheet_state == "visible"
            ]
            if not sheets_to_check:
                raise ExcelBatchConfigError(f"Workbook {workbook_path.name} has no visible worksheets.")

        selected_sheet = None
        prospect_col_idx: int | None = None
        prospect_id_col_idx: int | None = None
        quote_id_col_idx: int | None = None
        header_row_idx = 1

        for ws in sheets_to_check:
            matching_cols: list[int] = []
            pid_cols: list[int] = []
            qid_cols: list[int] = []
            for col_idx in range(1, ws.max_column + 1):
                h_norm = _norm_header(ws.cell(row=header_row_idx, column=col_idx).value)
                if h_norm == target_norm:
                    matching_cols.append(col_idx)
                elif h_norm == "prospect id":
                    pid_cols.append(col_idx)
                elif h_norm == "quote id":
                    qid_cols.append(col_idx)

            if len(matching_cols) > 1:
                raise ExcelBatchConfigError(
                    f"Ambiguous header '{prospect_column}' in worksheet '{ws.title}' "
                    f"(found in columns {matching_cols})."
                )
            if len(matching_cols) == 1:
                selected_sheet = ws
                prospect_col_idx = matching_cols[0]
                prospect_id_col_idx = pid_cols[0] if len(pid_cols) == 1 else None
                quote_id_col_idx = qid_cols[0] if len(qid_cols) == 1 else None
                break

        if selected_sheet is None or prospect_col_idx is None:
            raise ExcelBatchConfigError(
                f"Could not find column header '{prospect_column}' in any visible worksheet of "
                f"{workbook_path.name}."
            )

        ws_val = wb_val[selected_sheet.title]
        rows: list[ProspectInputRow] = []

        for r_idx in range(header_row_idx + 1, selected_sheet.max_row + 1):
            raw_cell = selected_sheet.cell(row=r_idx, column=prospect_col_idx).value
            val_cell = ws_val.cell(row=r_idx, column=prospect_col_idx).value

            if raw_cell is None or (isinstance(raw_cell, str) and not raw_cell.strip()):
                continue

            formula_error: str | None = None
            if isinstance(raw_cell, str) and raw_cell.lstrip().startswith("="):
                if val_cell is None or (isinstance(val_cell, str) and not val_cell.strip()):
                    formula_error = (
                        f"Row {r_idx}: Prospect Name cell contains a formula ({raw_cell}) "
                        "without a usable cached value."
                    )
                    prospect_text = raw_cell.strip()
                else:
                    prospect_text = str(val_cell).strip()
            else:
                prospect_text = str(raw_cell).strip()

            if not prospect_text:
                continue

            pid_val: str | None = None
            if prospect_id_col_idx is not None:
                v = ws_val.cell(row=r_idx, column=prospect_id_col_idx).value
                if v is not None and str(v).strip():
                    pid_val = str(v).strip()

            qid_val: str | None = None
            if quote_id_col_idx is not None:
                v = ws_val.cell(row=r_idx, column=quote_id_col_idx).value
                if v is not None and str(v).strip():
                    qid_val = str(v).strip()

            rows.append(
                ProspectInputRow(
                    sheet_name=selected_sheet.title,
                    row_number=r_idx,
                    prospect_name=prospect_text,
                    prospect_id=pid_val,
                    quote_id=qid_val,
                    formula_error=formula_error,
                )
            )

        return selected_sheet.title, header_row_idx, rows
    finally:
        wb_raw.close()
        wb_val.close()


def compute_input_fingerprint(rows: list[ProspectInputRow]) -> str:
    """Stable hash of prospect input rows only (unaffected by bot-written result columns)."""
    payload = [
        {
            "sheet": r.sheet_name,
            "row": r.row_number,
            "name": r.prospect_name,
            "pid": r.prospect_id or "",
            "qid": r.quote_id or "",
        }
        for r in rows
    ]
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class SourceWorkbookUpdater:
    """Safely backs up and atomically updates result columns in the supplied source workbook."""

    def __init__(
        self,
        workbook_path: Path,
        sheet_name: str,
        prospect_column: str,
        backup_dir: Path,
    ) -> None:
        self.workbook_path = workbook_path.resolve()
        self.sheet_name = sheet_name
        self.prospect_column = prospect_column
        self.backup_dir = backup_dir.resolve()
        self.backup_path: Path | None = None
        self._pending_updates: dict[int, tuple[str, ProspectBatchResult]] = {}

    def ensure_backup(self) -> Path:
        if self.backup_path is not None and self.backup_path.exists():
            return self.backup_path
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = self.backup_dir / f"{self.workbook_path.stem}.backup_{ts}.xlsx"
        shutil.copy2(str(self.workbook_path), str(target))
        self.backup_path = target
        return target

    def update_rows(
        self,
        updates: list[tuple[int, str, ProspectBatchResult]],
    ) -> str:
        """Apply result-column updates for one or more source rows atomically.

        Returns 'updated', 'pending_lock', or 'conflict'.
        """
        if not updates:
            return "updated"

        for row_num, expected_name, res in updates:
            self._pending_updates[row_num] = (expected_name, res)

        return self.flush_pending_updates()

    @property
    def pending_row_numbers(self) -> list[int]:
        return sorted(self._pending_updates.keys())

    def flush_pending_updates(self) -> str:
        """Try to flush all pending source-workbook updates atomically."""
        if not self._pending_updates:
            return "updated"

        try:
            self.ensure_backup()
        except PermissionError:
            return "pending_lock"
        except OSError:
            return "pending_lock"

        try:
            wb = load_workbook(filename=str(self.workbook_path))
        except (PermissionError, OSError):
            return "pending_lock"

        try:
            if self.sheet_name not in wb.sheetnames:
                return "conflict"
            ws = wb[self.sheet_name]

            # Map existing headers on row 1
            header_map: dict[str, int] = {}
            for col_idx in range(1, ws.max_column + 1):
                h_norm = _norm_header(ws.cell(row=1, column=col_idx).value)
                if h_norm:
                    header_map[h_norm] = col_idx

            prospect_col_idx = header_map.get(_norm_header(self.prospect_column))
            if prospect_col_idx is None:
                return "conflict"

            # Verify every pending row still has the expected prospect name before writing
            for row_num, (expected_name, _res) in self._pending_updates.items():
                current_val = ws.cell(row=row_num, column=prospect_col_idx).value
                current_text = "" if current_val is None else str(current_val).strip()
                if current_text != expected_name.strip():
                    return "conflict"

            # Ensure all 9 result columns exist (reuse existing columns if present)
            col_indices: dict[str, int] = {}
            next_col = ws.max_column + 1
            for col_name in RESULT_COLUMNS:
                norm = _norm_header(col_name)
                if norm in header_map:
                    col_indices[col_name] = header_map[norm]
                else:
                    ws.cell(row=1, column=next_col, value=col_name)
                    ws.cell(row=1, column=next_col).font = Font(bold=True)
                    col_indices[col_name] = next_col
                    header_map[norm] = next_col
                    next_col += 1

            for row_num, (_expected_name, res) in self._pending_updates.items():
                ws.cell(row=row_num, column=col_indices["Status"], value=res.status)
                ws.cell(
                    row=row_num,
                    column=col_indices["Available Loss Run Count"],
                    value=res.available_count,
                )
                ws.cell(
                    row=row_num,
                    column=col_indices["Downloaded File Count"],
                    value=res.downloaded_count,
                )
                ws.cell(
                    row=row_num,
                    column=col_indices["Failed File Count"],
                    value=res.failed_count,
                )
                ws.cell(
                    row=row_num,
                    column=col_indices["Saved Folder Path"],
                    value=res.saved_folder_path or None,
                )
                ws.cell(
                    row=row_num,
                    column=col_indices["Result Excel Path"],
                    value=res.result_excel_path or None,
                )
                ws.cell(
                    row=row_num,
                    column=col_indices["Error / Remarks"],
                    value=res.error_remarks or None,
                )
                ws.cell(
                    row=row_num,
                    column=col_indices["Processed At"],
                    value=res.processed_at or None,
                )
                ws.cell(row=row_num, column=col_indices["Run ID"], value=res.run_id or None)

            # Save to temp workbook in same folder, then replace atomically
            fd, tmp_name = tempfile.mkstemp(
                prefix=".tmp_src_", suffix=".xlsx", dir=str(self.workbook_path.parent)
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                wb.save(str(tmp_path))
                wb.close()
                os.replace(str(tmp_path), str(self.workbook_path))
            except (PermissionError, OSError):
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except Exception:
                    pass
                return "pending_lock"

            self._pending_updates.clear()
            return "updated"
        finally:
            try:
                wb.close()
            except Exception:
                pass


def build_report_path(report_dir: Path, run_id: str, timestamp_str: str | None = None) -> Path:
    ts = timestamp_str or datetime.now().strftime("%Y%m%d_%H%M%S")
    return (report_dir / f"iq_acord_loss_runs_{ts}_{run_id}.xlsx").resolve()


def write_results_report(
    report_path: Path,
    results: list[ProspectBatchResult],
) -> Path:
    """Atomically write the separate Summary + Files Excel report workbook."""
    report_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws_summary = wb.active
    ws_summary.title = "Summary"

    summary_headers = [
        "Source Workbook",
        "Worksheet",
        "Source Row",
        "Requested Prospect Name",
        "Matched Portal Name",
        "Prospect / Quote ID",
        *RESULT_COLUMNS,
        "Source Workbook Update",
    ]
    ws_summary.append(summary_headers)
    for cell in ws_summary[1]:
        cell.font = Font(bold=True)

    for res in sorted(results, key=lambda r: r.source_row):
        row_values = [
            res.source_workbook,
            res.worksheet,
            res.source_row,
            res.requested_prospect_name,
            res.matched_portal_name,
            res.portal_id,
            res.status,
            res.available_count,
            res.downloaded_count,
            res.failed_count,
            res.saved_folder_path or None,
            res.result_excel_path or None,
            res.error_remarks or None,
            res.processed_at or None,
            res.run_id or None,
            res.source_update_status,
        ]
        ws_summary.append(row_values)
        current_row = ws_summary.max_row
        if res.saved_folder_path:
            folder_cell = ws_summary.cell(row=current_row, column=11)
            folder_cell.hyperlink = Path(res.saved_folder_path).as_uri()
            folder_cell.style = "Hyperlink"

    ws_files = wb.create_sheet(title="Files")
    files_headers = [
        "Source Row",
        "Requested Prospect Name",
        "Matched Portal Name",
        "Attachment ID",
        "Original Filename",
        "File Type / Category",
        "File Folder Path",
        "Saved File Path",
        "Verified Size (Bytes)",
        "File Status",
        "Error",
        "Completed At",
    ]
    ws_files.append(files_headers)
    for cell in ws_files[1]:
        cell.font = Font(bold=True)

    for res in sorted(results, key=lambda r: r.source_row):
        for att in res.attachments:
            ws_files.append(
                [
                    att.source_row,
                    att.requested_prospect_name,
                    att.matched_portal_name,
                    att.attachment_id,
                    att.original_filename,
                    att.file_type,
                    att.file_folder_path or None,
                    att.saved_file_path or None,
                    att.verified_size_bytes,
                    att.file_status,
                    att.error or None,
                    att.completed_at or None,
                ]
            )
            if att.saved_file_path and att.file_status in {"Verified", "Reused"}:
                file_cell = ws_files.cell(row=ws_files.max_row, column=8)
                file_cell.hyperlink = Path(att.saved_file_path).as_uri()
                file_cell.style = "Hyperlink"

    # Retain recoverable previous copy if one exists
    if report_path.exists():
        prev_path = report_path.with_suffix(".prev.xlsx")
        try:
            shutil.copy2(str(report_path), str(prev_path))
        except Exception:
            pass

    fd, tmp_name = tempfile.mkstemp(
        prefix=".tmp_rep_", suffix=".xlsx", dir=str(report_path.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(str(tmp_path))
        wb.close()
        os.replace(str(tmp_path), str(report_path))
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise
    return report_path

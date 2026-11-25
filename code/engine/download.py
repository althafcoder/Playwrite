"""Extracted Phase 1 download naming, path safety, and file validation helpers."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

# Windows reserved filenames (case-insensitive, without extension)
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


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
        raise RuntimeError(
            f"Unsafe target download path resolved outside DOWNLOAD_ROOT: {resolved_target}"
        ) from exc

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

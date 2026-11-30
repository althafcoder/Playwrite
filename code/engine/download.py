"""Download naming, path safety, deterministic batch folders, and file validation helpers."""

from __future__ import annotations

import hashlib
import os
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


def sanitize_windows_component(
    name: str,
    fallback: str = "document",
    *,
    max_len: int = 120,
) -> str:
    """Make a single Windows path component safe while preserving valid characters (like commas)."""
    cleaned = Path(name).name
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    cleaned = cleaned.strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback

    if len(cleaned) > max_len:
        p = Path(cleaned)
        suffix = p.suffix
        stem = p.stem
        keep = max(1, max_len - len(suffix))
        cleaned = f"{stem[:keep].rstrip(' .')}{suffix}"
        if not cleaned or cleaned in {".", ".."}:
            cleaned = fallback

    stem_upper = Path(cleaned).stem.upper()
    if stem_upper in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def short_stable_id(value: str, length: int = 8) -> str:
    """Return a short deterministic alphanumeric suffix from an arbitrary ID string."""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return digest[:length]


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


def build_prospect_folder_path(
    download_root: Path,
    prospect_name: str,
    *,
    collision_id: str | None = None,
    max_component_len: int = 90,
) -> Path:
    """Build <download_root>\\<safe prospect name> with optional stable ID suffix on collision."""
    base = sanitize_windows_component(
        prospect_name, fallback="prospect", max_len=max_component_len
    )
    if collision_id:
        tag = short_stable_id(collision_id, length=8)
        base = sanitize_windows_component(
            f"{base}__{tag}", fallback=f"prospect__{tag}", max_len=max_component_len
        )

    resolved_root = download_root.resolve()
    candidate = (resolved_root / base).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise RuntimeError(
            f"Unsafe prospect folder resolved outside download_root: {candidate}"
        ) from exc
    return candidate


def build_batch_attachment_path(
    prospect_folder: Path,
    suggested_filename: str,
    *,
    attachment_id: str | None = None,
    force_id_suffix: bool = False,
    max_path_len: int = 240,
) -> tuple[Path, Path]:
    """Build deterministic (<file_folder>, <file_path>) under <prospect_folder>.

    Layout:
      <prospect_folder>\\<safe stem>\\<safe filename>
    When `force_id_suffix=True` (e.g. duplicate filenames within the same prospect),
    appends a stable attachment-ID suffix to both the file folder and filename stem so
    distinct attachments never overwrite each other and crash recovery stays deterministic.
    """
    safe_full = sanitize_windows_component(suggested_filename, fallback="attachment")
    p = Path(safe_full)
    raw_stem = sanitize_windows_component(p.stem, fallback="attachment")
    suffix = p.suffix

    id_tag = f"__{short_stable_id(attachment_id, 8)}" if (force_id_suffix and attachment_id) else ""

    # Respect Windows practical MAX_PATH by bounding stem length if needed
    resolved_prospect = prospect_folder.resolve()
    base_overhead = len(str(resolved_prospect)) + 2 + len(suffix) + (2 * len(id_tag))
    # Two occurrences of stem (folder + filename)
    avail_for_two_stems = max(24, max_path_len - base_overhead)
    max_stem_len = max(12, min(90, avail_for_two_stems // 2))

    trimmed_stem = raw_stem[:max_stem_len].rstrip(" .") or "attachment"
    folder_name = sanitize_windows_component(
        f"{trimmed_stem}{id_tag}", fallback=f"attachment{id_tag}", max_len=max_stem_len + len(id_tag)
    )
    file_name = sanitize_windows_component(
        f"{trimmed_stem}{id_tag}{suffix}",
        fallback=f"attachment{id_tag}{suffix}",
        max_len=max_stem_len + len(id_tag) + len(suffix),
    )

    file_folder = (resolved_prospect / folder_name).resolve()
    file_path = (file_folder / file_name).resolve()

    try:
        file_path.relative_to(resolved_prospect)
    except ValueError as exc:
        raise RuntimeError(
            f"Unsafe attachment path resolved outside prospect folder: {file_path}"
        ) from exc

    return file_folder, file_path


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


def finalize_verified_download(temp_path: Path, final_path: Path) -> int:
    """Validate a temporary download file and atomically move it to final_path.

    Removes temp_path on validation failure so invalid/empty/HTML files never reach final_path.
    Returns the verified byte size.
    """
    try:
        validate_saved_file(temp_path)
    except Exception:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except Exception:
            pass
        raise

    final_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(str(temp_path), str(final_path))
    validate_saved_file(final_path)
    return final_path.stat().st_size

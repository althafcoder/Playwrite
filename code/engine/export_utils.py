"""Reusable, site-agnostic PDF screenshot capture, Windows-safe paths, and loop checkpoint helpers."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import Locator, Page
from pydantic import BaseModel, Field
from pypdf import PdfReader

from .actions import atomic_replace_file
from .download import sanitize_windows_component, short_stable_id


def _local_iso_now() -> str:
    return datetime.now().astimezone().isoformat()


# ---------------------------------------------------------------------------
# Generic Windows-Safe Output Path Builder
# ---------------------------------------------------------------------------


def build_safe_output_path(
    output_root: Path,
    filename: str,
    *,
    subfolder: str | None = None,
    collision_seed: str | None = None,
    force_collision_suffix: bool = False,
    max_path_len: int = 240,
) -> Path:
    """Build a Windows-safe, root-contained output path under output_root."""
    resolved_root = output_root.expanduser().resolve()
    target_dir = resolved_root
    if subfolder and subfolder.strip():
        safe_sub = sanitize_windows_component(subfolder.strip(), fallback="output", max_len=80)
        target_dir = (resolved_root / safe_sub).resolve()

    raw_p = Path(filename)
    suffix = raw_p.suffix
    suffix_tag = f"__{short_stable_id(collision_seed, 8)}" if (force_collision_suffix and collision_seed) else ""

    overhead = len(str(target_dir)) + 1 + len(suffix_tag) + len(suffix)
    max_stem = max(12, min(110, max_path_len - overhead))
    safe_stem = sanitize_windows_component(raw_p.stem, fallback="export", max_len=max_stem)
    final_name = sanitize_windows_component(
        f"{safe_stem}{suffix_tag}{suffix}",
        fallback=f"export{suffix_tag}{suffix}",
        max_len=max_stem + len(suffix_tag) + len(suffix),
    )

    candidate = (target_dir / final_name).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise RuntimeError(f"Unsafe output path resolved outside output_root: {candidate}") from exc
    return candidate


# ---------------------------------------------------------------------------
# Generic Screenshot-to-PDF Creation & Verification
# ---------------------------------------------------------------------------


def _load_caption_font(size: int = 14) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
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


def _compose_captioned_image(img: Image.Image, *, caption_lines: list[str]) -> Image.Image:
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
    """Verify pdf_path exists, has %PDF- header, opens with pypdf, and embeds images on every page."""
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


def build_captioned_screenshot_pdf(
    image_paths: list[Path],
    target_pdf_path: Path,
    *,
    caption_lines: list[str] | None = None,
    temp_dir: Path | None = None,
) -> tuple[int, int]:
    """Embed one or more PNG screenshots into a verified multi-page PDF.

    Returns (verified_byte_size, page_count).
    """
    if not image_paths:
        raise RuntimeError("Cannot build screenshot PDF without at least one captured screenshot.")

    total_pages = len(image_paths)
    composed: list[Image.Image] = []
    work_dir = temp_dir or target_pdf_path.parent
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        for idx, img_path in enumerate(image_paths, start=1):
            if not img_path.exists() or img_path.stat().st_size <= 0:
                raise RuntimeError(f"Screenshot image missing or empty: {img_path}")
            with Image.open(img_path) as raw_img:
                raw_img.load()
                if raw_img.width < 10 or raw_img.height < 10:
                    raise RuntimeError(
                        f"Captured screenshot dimensions ({raw_img.width}x{raw_img.height}) are unreadable."
                    )
                page_captions = list(caption_lines or [])
                if page_captions and total_pages > 1:
                    page_captions[-1] = f"{page_captions[-1]} | Page {idx} of {total_pages}"
                composed.append(_compose_captioned_image(raw_img, caption_lines=page_captions))

        tmp_pdf = work_dir / f"{target_pdf_path.stem}.tmp.pdf"
        if tmp_pdf.exists():
            tmp_pdf.unlink()

        first, rest = composed[0], composed[1:]
        first.save(
            str(tmp_pdf),
            format="PDF",
            save_all=True,
            append_images=rest,
            resolution=150.0,
        )

        verify_screenshot_pdf(tmp_pdf, min_pages=total_pages)
        atomic_replace_file(tmp_pdf, target_pdf_path)
        page_count = verify_screenshot_pdf(target_pdf_path, min_pages=total_pages)
        return target_pdf_path.stat().st_size, page_count
    finally:
        for im in composed:
            try:
                im.close()
            except Exception:
                pass


def capture_element_screenshots_to_pdf(
    page: Page,
    target_loc: Locator,
    target_pdf_path: Path,
    *,
    caption_lines: list[str] | None = None,
    scroll_container: Locator | None = None,
    max_scroll_pages: int = 10,
    timeout_ms: int = 30_000,
) -> tuple[int, int]:
    """Capture one or more clipped screenshots of target_loc (scrolling if tall) into a verified PDF."""
    with tempfile.TemporaryDirectory(prefix="webcore_pdf_") as tmp_str:
        tmp_dir = Path(tmp_str)
        captured_pngs: list[Path] = []

        target_loc.scroll_into_view_if_needed(timeout=timeout_ms)
        scroller = scroll_container or target_loc

        # Inspect whether scroller has vertical overflow that requires multi-page capture
        scroll_meta: dict[str, float] = {"scrollHeight": 0, "clientHeight": 0}
        try:
            scroll_meta = scroller.evaluate(
                "el => ({ scrollHeight: el.scrollHeight || 0, clientHeight: el.clientHeight || 0 })"
            )
            scroller.evaluate("el => { el.scrollTop = 0; }")
        except Exception:
            pass

        scroll_height = float(scroll_meta.get("scrollHeight", 0))
        client_height = float(scroll_meta.get("clientHeight", 0))
        is_scrollable = client_height > 40 and (scroll_height - client_height) > 25

        if not is_scrollable:
            png_path = tmp_dir / "page_1.png"
            target_loc.screenshot(path=str(png_path), timeout=timeout_ms)
            captured_pngs.append(png_path)
        else:
            step_px = max(100, int(client_height * 0.85))
            last_top = -1.0
            for idx in range(1, max(1, max_scroll_pages) + 1):
                png_path = tmp_dir / f"page_{idx}.png"
                target_loc.screenshot(path=str(png_path), timeout=timeout_ms)
                captured_pngs.append(png_path)

                metrics = scroller.evaluate(
                    "el => ({ top: el.scrollTop || 0, maxTop: Math.max(0, (el.scrollHeight || 0) - (el.clientHeight || 0)) })"
                )
                cur_top = float(metrics.get("top", 0))
                max_top = float(metrics.get("maxTop", 0))
                if cur_top >= max_top - 4 or (last_top >= 0 and abs(cur_top - last_top) < 2):
                    break
                last_top = cur_top
                next_top = min(max_top, cur_top + step_px)
                scroller.evaluate("(el, y) => { el.scrollTop = y; }", next_top)
                page.wait_for_timeout(120)

        return build_captioned_screenshot_pdf(
            captured_pngs,
            target_pdf_path,
            caption_lines=caption_lines,
            temp_dir=tmp_dir,
        )


# ---------------------------------------------------------------------------
# Generic Per-Item Loop Checkpoint Manifest (Non-Secret)
# ---------------------------------------------------------------------------


class LoopItemRecord(BaseModel):
    item_key: str
    item_index: int
    page_number: int = 1
    status: str = "pending"  # pending | completed | failed
    output_paths: list[str] = Field(default_factory=list)
    variables: dict[str, str] = Field(default_factory=dict)
    error: str | None = None
    updated_at: str = Field(default_factory=_local_iso_now)


class LoopCheckpointManifest(BaseModel):
    run_id: str
    step_id: str
    items_discovered: int = 0
    items: list[LoopItemRecord] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    updated_at: str = Field(default_factory=_local_iso_now)

    def find_item(self, item_key: str) -> LoopItemRecord | None:
        for entry in self.items:
            if entry.item_key == item_key:
                return entry
        return None

    def upsert_item(self, record: LoopItemRecord) -> None:
        record.updated_at = _local_iso_now()
        for idx, existing in enumerate(self.items):
            if existing.item_key == record.item_key:
                self.items[idx] = record
                return
        self.items.append(record)


def load_loop_manifest(manifest_path: Path) -> LoopCheckpointManifest | None:
    if not manifest_path.exists():
        return None
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    return LoopCheckpointManifest.model_validate(raw)


def save_loop_manifest(manifest: LoopCheckpointManifest, manifest_path: Path) -> Path:
    manifest.updated_at = _local_iso_now()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest_path.with_name(f"{manifest_path.name}.tmp")
    tmp_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    atomic_replace_file(tmp_path, manifest_path)
    return manifest_path

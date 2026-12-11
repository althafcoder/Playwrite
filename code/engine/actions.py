"""Shared action registry, locator helpers, and verified row/container scoping."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import (
    Download,
    Frame,
    FrameLocator,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from .browser import BrowserManager
from .download import (
    build_safe_download_path,
    sanitize_windows_component,
    short_stable_id,
    validate_saved_file,
)
from .profiles import ResolvedCredentials
from .schemas import ActionType, RowScopeSpec, TargetSpec, WorkflowStep
from .validator import substitute_data_template

# Shared loading overlay selectors preserved from Phase 1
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


class NeedsInputError(RuntimeError):
    """Raised when a target record or document is missing or ambiguous."""


class ActionExecutionError(RuntimeError):
    """Raised when an action fails or violates safety checks."""


@dataclass
class ActionOutcome:
    message: str
    output_paths: list[str] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    skipped: bool = False
    run_status_override: str | None = None
    extracted_value: str | None = None


@dataclass
class ActionContext:
    page: Page
    browser_manager: BrowserManager
    inputs: dict[str, str]
    credentials: ResolvedCredentials
    default_portal_url: str
    element_timeout_ms: int
    navigation_timeout_ms: int
    otp_timeout_ms: int
    existing_output_paths: list[str] = field(default_factory=list)
    runtime_cache: dict[str, Any] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    item_context: dict[str, Any] = field(default_factory=dict)
    extra_loader_selectors: list[str] = field(default_factory=list)
    forbidden_action_labels: list[str] = field(default_factory=list)
    allow_file_upload: bool = False
    run_id: str | None = None
    run_dir: Path | None = None

    def resolve_text(self, value: str) -> str:
        return substitute_data_template(
            value,
            self.inputs,
            self.credentials,
            default_portal_url=self.default_portal_url,
            variables=self.variables,
            item=self.item_context or None,
        )


def normalize_text(value: str) -> str:
    """Collapse internal whitespace and lowercase for reliable comparison."""
    return " ".join(value.split()).casefold()


def atomic_replace_file(src: Path, dst: Path, *, retries: int = 5) -> None:
    """Atomically replace dst with src, retrying briefly on transient Windows file locks."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            os.replace(str(src), str(dst))
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.08 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def first_visible_in(locator: Locator, max_check: int = 20) -> Locator | None:
    """Return the first visible element among matches (avoids Playwright's hidden .first trap)."""
    try:
        count = min(locator.count(), max_check)
        for idx in range(count):
            cand = locator.nth(idx)
            try:
                if cand.is_visible():
                    return cand
            except Exception:
                continue
    except Exception:
        pass
    return None


def assert_not_forbidden(
    loc: Locator,
    forbidden_labels: list[str],
    *,
    context_desc: str = "",
) -> None:
    """Refuse to interact with any control whose visible label matches a forbidden read-only label."""
    if not forbidden_labels:
        return
    normalized_forbidden = {normalize_text(lbl) for lbl in forbidden_labels if lbl and lbl.strip()}
    if not normalized_forbidden:
        return

    observed_labels: list[str] = []
    try:
        meta = loc.evaluate(
            """el => ({
                innerText: typeof el.innerText === 'string' ? el.innerText : '',
                ariaLabel: el.getAttribute ? (el.getAttribute('aria-label') || '') : '',
                title: el.getAttribute ? (el.getAttribute('title') || '') : '',
                value: (el.tagName && ['INPUT', 'BUTTON'].includes(el.tagName.toUpperCase()) && typeof el.value === 'string') ? el.value : '',
            })"""
        )
        for key in ("innerText", "ariaLabel", "title", "value"):
            val = str(meta.get(key) or "").strip()
            if val:
                observed_labels.append(val)
    except Exception:
        try:
            txt = loc.inner_text(timeout=500).strip()
            if txt:
                observed_labels.append(txt)
        except Exception:
            pass

    for label in observed_labels:
        norm = normalize_text(label)
        if norm in normalized_forbidden:
            desc = f" ({context_desc})" if context_desc else ""
            raise ActionExecutionError(
                f"Blocked by read-only safety guardrail{desc}: control label '{label}' matches "
                f"forbidden_action_labels {sorted(normalized_forbidden)}."
            )


def extract_element_text_verbatim(loc: Locator, *, pierce_shadow: bool = True) -> str:
    """Extract verbatim text/value from native inputs, Shadow DOM controls, or static elements."""
    tag = str(loc.evaluate("el => (el.tagName || '').toLowerCase()"))
    if tag in {"textarea", "input"}:
        return loc.input_value()

    extracted = loc.evaluate(
        """(el, pierceShadow) => {
            function findInnerControl(root) {
                if (!root) return null;
                if (root.querySelector) {
                    const direct = root.querySelector('textarea, input:not([type="hidden"])');
                    if (direct && typeof direct.value === 'string') return direct;
                }
                if (pierceShadow && root.shadowRoot) {
                    const found = findInnerControl(root.shadowRoot);
                    if (found) return found;
                }
                if (pierceShadow && root.querySelectorAll) {
                    for (const child of root.querySelectorAll('*')) {
                        if (child.shadowRoot) {
                            const found = findInnerControl(child.shadowRoot);
                            if (found) return found;
                        }
                    }
                }
                return null;
            }
            const inner = findInnerControl(el);
            if (inner && typeof inner.value === 'string') {
                return inner.value;
            }
            if (typeof el.value === 'string') {
                return el.value;
            }
            if (pierceShadow && el.shadowRoot) {
                const shadowText = el.shadowRoot.textContent;
                if (typeof shadowText === 'string' && shadowText.length > 0) {
                    return shadowText;
                }
            }
            return (typeof el.innerText === 'string') ? el.innerText : (el.textContent || '');
        }""",
        pierce_shadow,
    )
    if extracted is None:
        return ""
    return str(extracted)


def wait_for_loaders_to_clear(
    page: Page,
    timeout_ms: int,
    extra_selectors: list[str] | None = None,
) -> None:
    """Wait for any visible loading overlays/spinners to disappear.

    Scans child iframes only when extra_selectors are explicitly configured so enterprise
    portals with persistent aria-busy/progressbar widgets inside iframes never stall.
    """
    selectors = list(LOADING_OVERLAY_SELECTORS)
    scan_iframes = bool(extra_selectors)
    if extra_selectors:
        for sel in extra_selectors:
            if sel and sel not in selectors:
                selectors.append(sel)

    scopes: list[Page | Frame] = (
        [page] + [f for f in page.frames if f != page.main_frame]
        if scan_iframes
        else [page]
    )
    for scope in scopes:
        for selector in selectors:
            try:
                locator = scope.locator(selector)
                count = locator.count()
                for idx in range(count):
                    item = locator.nth(idx)
                    if item.is_visible():
                        item.wait_for(state="hidden", timeout=timeout_ms)
            except PlaywrightTimeoutError:
                raise
            except Exception:
                continue


def find_first_visible(
    scope: Page | Frame | FrameLocator | Locator,
    selectors: list[str],
    timeout_ms: int,
    description: str,
) -> Locator:
    """Wait until any candidate selector has a visible match and return it."""
    combined = ", ".join(selectors)
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while True:
        loc = scope.locator(combined)
        visible = first_visible_in(loc, max_check=25)
        if visible is not None:
            return visible
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)

    # Final Playwright wait on .first to produce a clean diagnostic TimeoutError
    first_match = scope.locator(combined).first
    try:
        first_match.wait_for(state="visible", timeout=200)
        return first_match
    except PlaywrightTimeoutError as exc:
        raise PlaywrightTimeoutError(
            f"Timed out waiting for {description}. Selectors checked: {combined}"
        ) from exc


def _parse_bool_param(params: dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in params or params[key] is None:
        return default
    val = params[key]
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"true", "1", "yes"}


def _find_column_meta(
    table: Locator,
    header_patterns: list[str],
    header_selector: str | None = None,
) -> tuple[int, str | None, str | None] | None:
    """Return (0-based index, col-id, aria-colindex) for the first matching table/grid column header."""
    selectors_to_try = [header_selector] if header_selector else ["thead th", "[role='columnheader']"]
    norm_patterns = [normalize_text(p) for p in header_patterns]
    for sel in selectors_to_try:
        headers = table.locator(sel)
        count = headers.count()
        if count == 0:
            continue
        for idx in range(count):
            hdr = headers.nth(idx)
            text = normalize_text(hdr.inner_text())
            for pattern in norm_patterns:
                if pattern in text:
                    col_id = hdr.get_attribute("col-id")
                    aria_colindex = hdr.get_attribute("aria-colindex")
                    return (idx, col_id, aria_colindex)
    return None


def find_column_index(table: Locator, header_patterns: list[str]) -> int | None:
    """Return the 0-based index of a table or ARIA/AG-Grid column matching any header pattern."""
    meta = _find_column_meta(table, header_patterns)
    return meta[0] if meta is not None else None


def _resolve_cell_for_column(
    row: Locator,
    cells: Locator,
    col_meta: tuple[int, str | None, str | None],
) -> Locator | None:
    """Resolve the cell in row matching (index, col-id, aria-colindex), handling AG-Grid col-id."""
    col_idx, col_id, aria_colindex = col_meta
    if col_id:
        escaped_id = col_id.replace('"', '\\"')
        by_col_id = row.locator(f'[col-id="{escaped_id}"]')
        if by_col_id.count() > 0:
            return by_col_id.first
    if aria_colindex:
        escaped_idx = aria_colindex.replace('"', '\\"')
        by_aria = row.locator(f'[aria-colindex="{escaped_idx}"]')
        if by_aria.count() > 0:
            return by_aria.first
    if cells.count() > col_idx:
        return cells.nth(col_idx)
    return None


def _resolve_row_scope(
    page_or_frame: Page | Frame | FrameLocator,
    spec: RowScopeSpec,
    ctx: ActionContext,
    timeout_ms: int,
) -> Locator:
    """Find a unique verified HTML table or ARIA/AG-Grid row (and optional action cell)."""
    tables = page_or_frame.locator(spec.table_selector)
    table_count = tables.count()
    target_table: Locator | None = None

    if spec.table_headers_any:
        wanted_headers = [normalize_text(h) for h in spec.table_headers_any]
        for idx in range(table_count):
            candidate = tables.nth(idx)
            if not candidate.is_visible():
                continue
            header_text_parts: list[str] = []
            if spec.header_selector:
                header_text_parts = candidate.locator(spec.header_selector).all_inner_texts()
            else:
                thead = candidate.locator("thead")
                if thead.count() > 0:
                    header_text_parts.append(thead.inner_text())
                aria_hdrs = candidate.locator("[role='columnheader']")
                if aria_hdrs.count() > 0:
                    header_text_parts.extend(aria_hdrs.all_inner_texts())
            header_text = normalize_text(" ".join(header_text_parts))
            if any(h in header_text for h in wanted_headers):
                target_table = candidate
                break

    if target_table is None:
        visible_tbl = first_visible_in(tables, max_check=10)
        target_table = visible_tbl if visible_tbl is not None else tables.first
        target_table.wait_for(state="visible", timeout=timeout_ms)

    # Detect HTML <table> vs ARIA / AG-Grid container
    try:
        tbl_tag = str(target_table.evaluate("el => (el.tagName || '').toLowerCase()"))
    except Exception:
        tbl_tag = "table"
    is_html_table = tbl_tag == "table" and target_table.locator("tbody tr").count() > 0

    row_sel = spec.row_selector or ("tbody tr" if is_html_table else "[role='row']")
    cell_sel = spec.cell_selector or ("td" if is_html_table else "[role='gridcell'], [role='cell']")

    match_value = ctx.resolve_text(spec.match_value)
    match_norm = normalize_text(match_value)

    match_col_meta = (
        _find_column_meta(target_table, spec.match_column_headers, spec.header_selector)
        if spec.match_column_headers
        else None
    )
    exclude_col_meta = (
        _find_column_meta(target_table, spec.exclude_column_headers, spec.header_selector)
        if spec.exclude_column_headers
        else None
    )
    exclude_norms = [normalize_text(v) for v in spec.exclude_values]

    rows = target_table.locator(row_sel)
    row_count = rows.count()
    matched_rows: list[tuple[int, Locator, str]] = []

    for idx in range(row_count):
        row = rows.nth(idx)
        if not row.is_visible():
            continue
        # Skip ARIA header rows that contain columnheader elements
        if not is_html_table and row.locator("[role='columnheader']").count() > 0:
            continue
        cells = row.locator(cell_sel)
        if cells.count() == 0:
            continue

        if exclude_col_meta is not None and exclude_norms:
            excl_cell = _resolve_cell_for_column(row, cells, exclude_col_meta)
            if excl_cell is not None:
                excl_text = normalize_text(excl_cell.inner_text())
                if any(ev in excl_text for ev in exclude_norms):
                    continue

        is_match = False
        if match_col_meta is not None:
            match_cell = _resolve_cell_for_column(row, cells, match_col_meta)
            if match_cell is not None:
                cell_norm = normalize_text(match_cell.inner_text())
                is_match = (cell_norm == match_norm) if spec.match_mode == "exact" else (match_norm in cell_norm)
        elif spec.fallback_any_cell or match_col_meta is None:
            for c_idx in range(cells.count()):
                cell_norm = normalize_text(cells.nth(c_idx).inner_text())
                if (cell_norm == match_norm) if spec.match_mode == "exact" else (match_norm in cell_norm):
                    is_match = True
                    break

        if is_match:
            summary = " | ".join(c.strip() for c in cells.all_inner_texts() if c.strip())
            matched_rows.append((idx, row, summary))

    if len(matched_rows) == 0:
        raise NeedsInputError(
            f"No visible table row matched '{match_value}' (mode={spec.match_mode}). "
            "Refusing to select an arbitrary row."
        )

    if len(matched_rows) > 1:
        choices = "\n".join(f"  - Row {i + 1}: {desc}" for i, _, desc in matched_rows)
        raise NeedsInputError(
            f"Multiple table rows matched '{match_value}'. Refusing to guess:\n{choices}"
        )

    _, matched_row, _ = matched_rows[0]
    if spec.action_column_headers:
        action_col_meta = _find_column_meta(target_table, spec.action_column_headers, spec.header_selector)
        if action_col_meta is not None:
            cells = matched_row.locator(cell_sel)
            action_cell = _resolve_cell_for_column(matched_row, cells, action_col_meta)
            if action_cell is not None:
                return action_cell
    return matched_row


def _build_raw_locator(
    scope: Page | Frame | FrameLocator | Locator,
    target: TargetSpec,
    ctx: ActionContext,
) -> Locator:
    """Build a raw (un-waited) Playwright Locator inside scope for a TargetSpec."""
    if target.selectors:
        return scope.locator(", ".join(target.selectors))
    if target.role:
        if target.name_regex:
            return scope.get_by_role(target.role, name=re.compile(target.name_regex, re.I))
        if target.name:
            return scope.get_by_role(target.role, name=ctx.resolve_text(target.name))
        return scope.get_by_role(target.role)
    if target.text_regex:
        return scope.get_by_text(re.compile(target.text_regex, re.I))
    if target.text:
        return scope.get_by_text(ctx.resolve_text(target.text))
    if target.placeholder:
        return scope.get_by_placeholder(ctx.resolve_text(target.placeholder))
    if target.label:
        return scope.get_by_label(ctx.resolve_text(target.label))
    raise ActionExecutionError(f"Target '{target.description}' has no usable locator.")


def _find_in_base_scope_now(
    base_scope: Page | Frame | FrameLocator,
    target: TargetSpec,
    ctx: ActionContext,
    timeout_ms: int,
) -> Locator | None:
    """Attempt an immediate (non-polling) resolution inside one page/frame scope."""
    scope: Page | Frame | FrameLocator | Locator = base_scope
    if target.row_scope is not None:
        scope = _resolve_row_scope(base_scope, target.row_scope, ctx, timeout_ms)
    elif target.container_selector:
        container_raw = base_scope.locator(target.container_selector)
        visible_container = first_visible_in(container_raw, max_check=10)
        if visible_container is not None:
            scope = visible_container
        elif container_raw.count() > 0:
            scope = container_raw.first

    raw = _build_raw_locator(scope, target, ctx)
    if target.visible_only:
        return first_visible_in(raw, max_check=25)
    try:
        if raw.count() > 0:
            return raw.first
    except Exception:
        pass
    return None


def resolve_locator(
    page: Page,
    target: TargetSpec,
    ctx: ActionContext,
    timeout_ms: int,
) -> Locator:
    """Resolve a TargetSpec into a Playwright Locator, respecting frames, containers, rows, and visibility."""
    if target.unresolved:
        raise ActionExecutionError(
            f"Target '{target.description}' is marked unresolved and cannot be executed."
        )

    deadline = time.monotonic() + (max(timeout_ms, 50) / 1000.0)

    # Frame-targeted or multi-frame search
    if target.frame_selector:
        frame_scope = page.frame_locator(target.frame_selector)
        while True:
            try:
                found = _find_in_base_scope_now(frame_scope, target, ctx, timeout_ms)
                if found is not None:
                    return found
            except NeedsInputError:
                raise
            except Exception:
                pass
            if time.monotonic() >= deadline:
                break
            page.wait_for_timeout(100)
        raise PlaywrightTimeoutError(
            f"Timed out after {timeout_ms}ms waiting for '{target.description}' "
            f"inside frame '{target.frame_selector}'."
        )

    if target.search_all_frames:
        while True:
            # Prefer child frames first, then main page
            scopes: list[Page | Frame] = [f for f in page.frames if f != page.main_frame] + [page]
            for sc in scopes:
                try:
                    found = _find_in_base_scope_now(sc, target, ctx, timeout_ms)
                    if found is not None:
                        return found
                except NeedsInputError:
                    raise
                except Exception:
                    continue
            if time.monotonic() >= deadline:
                break
            page.wait_for_timeout(100)
        raise PlaywrightTimeoutError(
            f"Timed out after {timeout_ms}ms waiting for '{target.description}' "
            f"across {len(page.frames)} frame(s)."
        )

    # Default main-page resolution with visible-first preference
    while True:
        try:
            found = _find_in_base_scope_now(page, target, ctx, timeout_ms)
            if found is not None:
                return found
        except NeedsInputError:
            raise
        except Exception:
            pass
        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(100)

    # Final fallback wait to preserve crisp Playwright timeout diagnostics
    scope: Page | Locator = page
    if target.row_scope is not None:
        scope = _resolve_row_scope(page, target.row_scope, ctx, timeout_ms)
    elif target.container_selector:
        container = page.locator(target.container_selector)
        if container.count() > 0:
            scope = container.first
    raw = _build_raw_locator(scope, target, ctx).first
    raw.wait_for(state="visible" if target.visible_only else "attached", timeout=200)
    return raw


def is_target_visible_now(page: Page, target: TargetSpec, ctx: ActionContext) -> bool:
    """Non-throwing immediate visibility check used for idempotency, conditionals, and OTP detection."""
    try:
        loc = resolve_locator(page, target, ctx, timeout_ms=400)
        return loc.is_visible()
    except Exception:
        return False


def verify_expected_result(step: WorkflowStep, ctx: ActionContext, output_paths: list[str]) -> None:
    """Verify the step's ExpectedResult before allowing the graph to advance."""
    exp = step.expected_result
    if exp.wait_for_loaders:
        wait_for_loaders_to_clear(ctx.page, step.timeout_ms, ctx.extra_loader_selectors)

    if exp.url_contains:
        expected_sub = ctx.resolve_text(exp.url_contains)
        if expected_sub.lower() not in ctx.page.url.lower():
            raise ActionExecutionError(
                f"Expected URL to contain '{expected_sub}', but current URL is '{ctx.page.url}'."
            )

    if exp.target is not None:
        resolve_locator(ctx.page, exp.target, ctx, timeout_ms=step.timeout_ms)

    if exp.file_saved:
        if not output_paths:
            raise ActionExecutionError(
                f"Step '{step.id}' expected a saved file, but no output path was produced."
            )
        for p in output_paths:
            validate_saved_file(Path(p))


# ---------------------------------------------------------------------------
# Generic Built-In Action Handlers
# ---------------------------------------------------------------------------

DEFAULT_USERNAME_SELECTORS = [
    "input[autocomplete='username']",
    "input[type='email']",
    "input[name='USER']",
    "input[name*='user' i]:not([type='hidden'])",
    "input[id*='user' i]:not([type='hidden'])",
    "input[name*='email' i]:not([type='hidden'])",
    "input[id*='email' i]:not([type='hidden'])",
    "input[placeholder*='user' i]",
    "input[placeholder*='email' i]",
]

DEFAULT_PASSWORD_SELECTORS = [
    "input[type='password']",
    "input[autocomplete='current-password']",
    "input[name='PASSWORD']",
    "input[name*='pass' i]:not([type='hidden'])",
    "input[id*='pass' i]:not([type='hidden'])",
]

DEFAULT_NEXT_BUTTON_RE = re.compile(r"^\s*(next|continue)\s*$", re.I)
DEFAULT_SUBMIT_BUTTON_RE = re.compile(r"^\s*(sign\s*in|log\s*in|submit)\s*$", re.I)


def _action_navigate(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    raw_url = str(step.params["url"])
    url = ctx.resolve_text(raw_url)
    ctx.browser_manager.assert_url_allowed(url)
    ctx.page.goto(url, wait_until="domcontentloaded", timeout=step.timeout_ms)
    wait_for_loaders_to_clear(ctx.page, step.timeout_ms, ctx.extra_loader_selectors)
    ctx.browser_manager.assert_url_allowed(ctx.page.url)
    return ActionOutcome(message=f"Navigated to {url}")


def _action_fill(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None
    raw_value = str(step.params["value"])
    value = ctx.resolve_text(raw_value)
    clear_first = _parse_bool_param(step.params, "clear_first", False)
    type_delay_ms = int(step.params.get("type_delay_ms", 0) or 0)
    press_enter = _parse_bool_param(step.params, "press_enter", False)
    press_key_after = step.params.get("press_key_after")

    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    tag = str(loc.evaluate("el => (el.tagName || '').toLowerCase()"))
    if tag not in {"input", "textarea"} and not loc.evaluate("el => !!el.isContentEditable"):
        inner = first_visible_in(loc.locator("input:not([type='hidden']), textarea"), max_check=5)
        if inner is not None:
            loc = inner

    loc.click(timeout=step.timeout_ms)
    if clear_first:
        try:
            loc.press("Control+A", timeout=step.timeout_ms)
            loc.press("Backspace", timeout=step.timeout_ms)
        except Exception:
            pass
        try:
            loc.fill("", timeout=step.timeout_ms)
        except Exception:
            pass

    if type_delay_ms > 0:
        if not clear_first:
            try:
                loc.fill("", timeout=step.timeout_ms)
            except Exception:
                pass
        loc.press_sequentially(value, delay=type_delay_ms, timeout=step.timeout_ms)
    else:
        loc.fill(value, timeout=step.timeout_ms)

    if isinstance(press_key_after, str) and press_key_after.strip():
        loc.press(ctx.resolve_text(press_key_after.strip()), timeout=step.timeout_ms)
    elif press_enter:
        loc.press("Enter", timeout=step.timeout_ms)

    return ActionOutcome(message=f"Filled '{step.target.description}'")


def _action_click(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None
    double_click = _parse_bool_param(step.params, "double_click", False)
    force = _parse_bool_param(step.params, "force", False)
    scroll_into_view = _parse_bool_param(step.params, "scroll_into_view", False)
    button = str(step.params.get("button", "left")).strip().lower()

    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    assert_not_forbidden(loc, ctx.forbidden_action_labels, context_desc=step.target.description)
    if scroll_into_view:
        loc.scroll_into_view_if_needed(timeout=step.timeout_ms)
    if double_click:
        loc.dblclick(timeout=step.timeout_ms, force=force, button=button)  # type: ignore[arg-type]
        return ActionOutcome(message=f"Double-clicked '{step.target.description}'")
    loc.click(timeout=step.timeout_ms, force=force, button=button)  # type: ignore[arg-type]
    return ActionOutcome(message=f"Clicked '{step.target.description}'")


def _action_press_key(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Press a keyboard key or shortcut (e.g. Enter, Escape, Tab, ArrowDown, Control+A)."""
    key = ctx.resolve_text(str(step.params["key"])).strip()
    count = int(step.params.get("count", 1) or 1)
    delay_ms = int(step.params.get("delay_ms", 0) or 0)

    if step.target is not None:
        loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
        for i in range(count):
            loc.press(key, timeout=step.timeout_ms)
            if delay_ms > 0 and i + 1 < count:
                ctx.page.wait_for_timeout(delay_ms)
        return ActionOutcome(message=f"Pressed '{key}' (x{count}) on '{step.target.description}'")

    for i in range(count):
        ctx.page.keyboard.press(key)
        if delay_ms > 0 and i + 1 < count:
            ctx.page.wait_for_timeout(delay_ms)
    return ActionOutcome(message=f"Pressed '{key}' (x{count}) on active page")


def _action_hover(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Hover over an element to reveal menus, tooltips, or hidden row actions."""
    assert step.target is not None
    force = _parse_bool_param(step.params, "force", False)
    wait_after_ms = int(step.params.get("wait_after_ms", 0) or 0)

    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    try:
        loc.scroll_into_view_if_needed(timeout=step.timeout_ms)
    except Exception:
        pass
    loc.hover(timeout=step.timeout_ms, force=force)
    if wait_after_ms > 0:
        ctx.page.wait_for_timeout(wait_after_ms)
    return ActionOutcome(message=f"Hovered over '{step.target.description}'")


def _action_handle_dialog(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Accept or dismiss a browser alert/confirm/prompt dialog.

    - With target: arms a one-shot dialog listener, clicks target (avoiding sync Playwright deadlock),
      and verifies the dialog was handled (unless must_appear=false).
    - Without target: pre-arms a one-shot dialog listener for the next step.
    """
    decision = str(step.params.get("decision", "accept")).strip().lower()
    raw_prompt = step.params.get("prompt_text")
    prompt_text = ctx.resolve_text(str(raw_prompt)) if raw_prompt is not None else None
    must_appear = _parse_bool_param(step.params, "must_appear", True)

    captured: dict[str, Any] = {"seen": False, "message": "", "type": ""}

    def _on_dialog(dialog: Any) -> None:
        captured["seen"] = True
        captured["message"] = dialog.message or ""
        captured["type"] = dialog.type or ""
        if decision == "accept":
            if prompt_text is not None and dialog.type == "prompt":
                dialog.accept(prompt_text)
            else:
                dialog.accept()
        else:
            dialog.dismiss()
        if step.save_as:
            ctx.variables[step.save_as] = captured["message"]
        ctx.runtime_cache["last_dialog_message"] = captured["message"]

    ctx.page.once("dialog", _on_dialog)

    if step.target is None:
        return ActionOutcome(message=f"Armed one-shot dialog handler (decision={decision}).")

    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    assert_not_forbidden(loc, ctx.forbidden_action_labels, context_desc=step.target.description)
    loc.click(timeout=step.timeout_ms)

    if not captured["seen"]:
        wait_limit_ms = step.timeout_ms if must_appear else int(step.params.get("wait_ms", 300) or 300)
        deadline = time.monotonic() + (wait_limit_ms / 1000.0)
        while not captured["seen"] and time.monotonic() < deadline:
            ctx.page.wait_for_timeout(50)

    if not captured["seen"]:
        try:
            ctx.page.remove_listener("dialog", _on_dialog)
        except Exception:
            pass
        if must_appear:
            raise ActionExecutionError(
                f"Expected a browser dialog after clicking '{step.target.description}', but none appeared."
            )
        return ActionOutcome(
            message=f"No dialog appeared after clicking '{step.target.description}' (must_appear=false).",
            skipped=True,
        )

    return ActionOutcome(
        message=f"Handled {captured['type'] or 'browser'} dialog ({decision}): {captured['message']!r}",
        extracted_value=captured["message"],
    )


def _action_go_back(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Navigate back one entry in browser history with domain and loader checks."""
    ctx.page.go_back(wait_until="domcontentloaded", timeout=step.timeout_ms)
    wait_for_loaders_to_clear(ctx.page, step.timeout_ms, ctx.extra_loader_selectors)
    if ctx.page.url and ctx.page.url != "about:blank":
        ctx.browser_manager.assert_url_allowed(ctx.page.url)
    return ActionOutcome(message=f"Navigated back to {ctx.page.url}")


def _action_close_tab(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Close the current browser tab and switch focus to another open tab in the context."""
    switch_to = str(step.params.get("switch_to", "latest")).strip().lower()
    open_pages = [p for p in ctx.page.context.pages if not p.is_closed()]
    remaining = [p for p in open_pages if p != ctx.page]
    if not remaining:
        raise ActionExecutionError(
            "Cannot close the last remaining open browser tab."
        )

    closed_url = ctx.page.url
    ctx.page.close()
    next_page = remaining[0] if switch_to == "main" else remaining[-1]
    if next_page.url and next_page.url != "about:blank":
        ctx.browser_manager.assert_url_allowed(next_page.url)
    next_page.bring_to_front()
    ctx.page = next_page
    return ActionOutcome(message=f"Closed tab ({closed_url}) and switched to {next_page.url}")


def _action_upload_file(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Upload one or more local files (requires bot.allow_file_upload=true)."""
    if not ctx.allow_file_upload:
        raise ActionExecutionError(
            f"Step '{step.id}' (upload_file) blocked: bot.allow_file_upload is false."
        )
    assert step.target is not None

    raw_paths: list[str] = []
    if isinstance(step.params.get("file_path"), str) and step.params["file_path"].strip():
        raw_paths.append(step.params["file_path"])
    if isinstance(step.params.get("file_paths"), list):
        for item in step.params["file_paths"]:
            if isinstance(item, str) and item.strip():
                raw_paths.append(item)

    if not raw_paths:
        raise ActionExecutionError(f"Step '{step.id}' (upload_file) has no file_path or file_paths.")

    resolved_files: list[str] = []
    for raw in raw_paths:
        resolved_str = ctx.resolve_text(raw).strip()
        if ".." in Path(resolved_str).parts:
            raise ActionExecutionError(f"Unsafe upload path containing '..': {resolved_str}")
        file_obj = Path(resolved_str).expanduser().resolve()
        if not file_obj.exists() or not file_obj.is_file():
            raise ActionExecutionError(f"Upload file not found: {file_obj}")
        resolved_files.append(str(file_obj))

    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    assert_not_forbidden(loc, ctx.forbidden_action_labels, context_desc=step.target.description)

    tag = str(loc.evaluate("el => (el.tagName || '').toLowerCase()"))
    input_type = str(loc.evaluate("el => (el.getAttribute && (el.getAttribute('type') || '')).toLowerCase()"))
    files_arg: str | list[str] = resolved_files[0] if len(resolved_files) == 1 else resolved_files

    if tag == "input" and input_type == "file":
        loc.set_input_files(files_arg, timeout=step.timeout_ms)
    else:
        with ctx.page.expect_file_chooser(timeout=step.timeout_ms) as fc_info:
            loc.click(timeout=step.timeout_ms)
        fc_info.value.set_files(files_arg)

    return ActionOutcome(
        message=f"Uploaded {len(resolved_files)} file(s) via '{step.target.description}'",
        artifacts={"uploaded_files": "; ".join(resolved_files)},
    )


def _action_wait_for(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None
    resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    return ActionOutcome(message=f"Observed '{step.target.description}'")


def _action_verify(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None
    resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    return ActionOutcome(message=f"Verified '{step.target.description}'")


def _action_wait_for_manual_otp(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    indicator = step.expected_result.target or step.target
    assert indicator is not None
    resolve_locator(ctx.page, indicator, ctx, timeout_ms=step.timeout_ms)
    wait_for_loaders_to_clear(ctx.page, ctx.navigation_timeout_ms, ctx.extra_loader_selectors)
    return ActionOutcome(message="Authenticated session confirmed after manual OTP.")


def _action_download(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None

    # Idempotency guard: if a previously verified download already exists for this run, do not re-download
    for existing in ctx.existing_output_paths:
        existing_path = Path(existing)
        if existing_path.exists() and existing_path.is_file() and existing_path.stat().st_size > 0:
            validate_saved_file(existing_path)
            return ActionOutcome(
                message=f"Reused already-verified download: {existing_path}",
                output_paths=[str(existing_path.resolve())],
                skipped=True,
            )

    dl_root_str = ctx.resolve_text(
        str(step.params.get("download_root", "{input.download_root}"))
    )
    download_root = Path(dl_root_str)

    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    assert_not_forbidden(loc, ctx.forbidden_action_labels, context_desc=step.target.description)
    with ctx.page.expect_download(timeout=step.timeout_ms) as download_info:
        loc.click(timeout=ctx.element_timeout_ms)

    download: Download = download_info.value
    suggested_filename = (download.suggested_filename or "").strip()
    if not suggested_filename:
        raise ActionExecutionError("Download completed without a suggested filename.")

    target_path = build_safe_download_path(download_root, suggested_filename)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    download.save_as(str(target_path))

    failure_reason = download.failure()
    if failure_reason:
        raise ActionExecutionError(f"Browser reported download failure: {failure_reason}")

    validate_saved_file(target_path)
    return ActionOutcome(
        message=f"Downloaded '{suggested_filename}' to {target_path.resolve()}",
        output_paths=[str(target_path.resolve())],
        artifacts={"original_filename": suggested_filename, "saved_path": str(target_path.resolve())},
    )


def _action_login(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Generic 1-step or 2-step login handler using resolved profile credentials (never logged)."""
    page = ctx.page
    params = step.params

    # Optional already-authenticated check inside params (in addition to step.skip_if_visible)
    auth_selectors = params.get("authenticated_selectors")
    if isinstance(auth_selectors, list) and auth_selectors:
        if first_visible_in(page.locator(", ".join(str(s) for s in auth_selectors)), max_check=8) is not None:
            return ActionOutcome(message="Already authenticated; skipped login.", skipped=True)
    auth_text = params.get("authenticated_text")
    if isinstance(auth_text, str) and auth_text.strip():
        if first_visible_in(page.get_by_text(re.compile(auth_text, re.I)), max_check=8) is not None:
            return ActionOutcome(message="Already authenticated; skipped login.", skipped=True)

    user_selectors = [str(s) for s in (params.get("username_selectors") or DEFAULT_USERNAME_SELECTORS)]
    pass_selectors = [str(s) for s in (params.get("password_selectors") or DEFAULT_PASSWORD_SELECTORS)]
    next_re = re.compile(str(params.get("next_button_regex") or DEFAULT_NEXT_BUTTON_RE.pattern), re.I)
    submit_re = re.compile(str(params.get("submit_button_regex") or DEFAULT_SUBMIT_BUTTON_RE.pattern), re.I)

    username_val = ctx.resolve_text(str(params.get("username", "{profile.username}")))
    password_val = ctx.resolve_text(str(params.get("password", "{profile.password}")))

    user_input = find_first_visible(page, user_selectors, step.timeout_ms, "login username input")
    user_input.click(timeout=step.timeout_ms)
    user_input.fill(username_val, timeout=step.timeout_ms)

    # Optional "Remember user ID / Remember me" checkbox
    remember_me = str(params.get("remember_me", "false")).strip().lower() in {"true", "1", "yes"}
    if remember_me:
        rem_selectors = [
            str(s)
            for s in (
                params.get("remember_me_selectors")
                or [
                    "input[type='checkbox'][id*='remember' i]",
                    "input[type='checkbox'][name*='remember' i]",
                    "input[type='checkbox']",
                ]
            )
        ]
        rem_box = first_visible_in(page.locator(", ".join(rem_selectors)), max_check=8)
        if rem_box is not None:
            try:
                if not rem_box.is_checked():
                    rem_box.check(timeout=step.timeout_ms)
            except Exception:
                rem_box.click(timeout=step.timeout_ms)

    # Determine whether password input is already visible (1-step) or requires clicking Next (2-step)
    pass_input = first_visible_in(page.locator(", ".join(pass_selectors)), max_check=10)
    if pass_input is None:
        next_btn = first_visible_in(page.get_by_role("button", name=next_re), max_check=8)
        if next_btn is None:
            next_btn = first_visible_in(
                page.locator("button[type='submit'], input[type='submit']"), max_check=8
            )
        if next_btn is None:
            raise ActionExecutionError("2-step login required, but no Next/Continue button was visible.")
        next_btn.click(timeout=step.timeout_ms)
        wait_for_loaders_to_clear(page, step.timeout_ms, ctx.extra_loader_selectors)
        pass_input = find_first_visible(page, pass_selectors, step.timeout_ms, "login password input")

    pass_input.click(timeout=step.timeout_ms)
    pass_input.fill(password_val, timeout=step.timeout_ms)

    submit_btn: Locator | None = None
    if step.target is not None:
        submit_btn = resolve_locator(page, step.target, ctx, timeout_ms=step.timeout_ms)
    else:
        submit_btn = first_visible_in(page.get_by_role("button", name=submit_re), max_check=8)
        if submit_btn is None:
            submit_btn = first_visible_in(
                page.locator("button[type='submit'], input[type='submit']"), max_check=8
            )
    if submit_btn is None:
        raise ActionExecutionError("Login submit button was not found.")
    submit_btn.click(timeout=step.timeout_ms)
    return ActionOutcome(message="Submitted login credentials.")


def _action_select_option(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Select an option from a native <select> or a custom ARIA/menu dropdown."""
    assert step.target is not None
    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    tag = str(loc.evaluate("el => (el.tagName || '').toLowerCase()"))

    label_val = ctx.resolve_text(str(step.params["label"])) if "label" in step.params else None
    opt_val = ctx.resolve_text(str(step.params["value"])) if "value" in step.params else None
    index_val = int(step.params["index"]) if "index" in step.params else None

    if tag == "select":
        if label_val is not None:
            loc.select_option(label=label_val, timeout=step.timeout_ms)
            return ActionOutcome(message=f"Selected option label '{label_val}' in '{step.target.description}'")
        if opt_val is not None:
            loc.select_option(value=opt_val, timeout=step.timeout_ms)
            return ActionOutcome(message=f"Selected option value '{opt_val}' in '{step.target.description}'")
        assert index_val is not None
        loc.select_option(index=index_val, timeout=step.timeout_ms)
        return ActionOutcome(message=f"Selected option index {index_val} in '{step.target.description}'")

    # Custom dropdown: click trigger, then click matching option
    assert_not_forbidden(loc, ctx.forbidden_action_labels, context_desc=step.target.description)
    loc.click(timeout=step.timeout_ms)
    wanted_text = label_val if label_val is not None else (opt_val or "")
    if not wanted_text:
        raise ActionExecutionError(
            f"Custom dropdown '{step.target.description}' requires 'label' or 'value'."
        )

    option_selectors = [
        str(s)
        for s in (
            step.params.get("option_selectors")
            or ["[role='option']", "[role='menuitem']", "li", "button"]
        )
    ]
    exact_re = re.compile(rf"^\s*{re.escape(wanted_text)}\s*$", re.I)

    # Search in the same frame/page where the trigger lives
    option_scope: Page | Frame = loc.page
    if step.target.search_all_frames:
        candidate_scopes: list[Page | Frame] = [f for f in ctx.page.frames if f != ctx.page.main_frame] + [ctx.page]
    else:
        candidate_scopes = [option_scope]

    deadline = time.monotonic() + (step.timeout_ms / 1000.0)
    chosen: Locator | None = None
    while time.monotonic() < deadline and chosen is None:
        for sc in candidate_scopes:
            try:
                cand = first_visible_in(
                    sc.locator(", ".join(option_selectors)).filter(has_text=exact_re),
                    max_check=25,
                )
                if cand is not None:
                    chosen = cand
                    break
            except Exception:
                continue
        if chosen is None:
            time.sleep(0.1)

    if chosen is None:
        raise ActionExecutionError(
            f"Option '{wanted_text}' was not found after opening '{step.target.description}'."
        )
    assert_not_forbidden(chosen, ctx.forbidden_action_labels, context_desc=f"option '{wanted_text}'")
    chosen.click(timeout=step.timeout_ms)
    return ActionOutcome(message=f"Selected custom dropdown option '{wanted_text}'.")


def _action_check(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Idempotently check or uncheck a checkbox/radio control (native or ARIA)."""
    assert step.target is not None
    desired = str(step.params.get("checked", "true")).strip().lower() not in {"false", "0", "no"}
    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    assert_not_forbidden(loc, ctx.forbidden_action_labels, context_desc=step.target.description)

    tag = str(loc.evaluate("el => (el.tagName || '').toLowerCase()"))
    if tag == "input":
        current = loc.is_checked()
        if current == desired:
            return ActionOutcome(
                message=f"'{step.target.description}' already {'checked' if desired else 'unchecked'}.",
                skipped=True,
            )
        if desired:
            loc.check(timeout=step.timeout_ms)
        else:
            loc.uncheck(timeout=step.timeout_ms)
        return ActionOutcome(
            message=f"{'Checked' if desired else 'Unchecked'} '{step.target.description}'."
        )

    aria_checked = (loc.get_attribute("aria-checked") or "").strip().lower()
    if (desired and aria_checked == "true") or (not desired and aria_checked == "false"):
        return ActionOutcome(
            message=f"'{step.target.description}' already {'checked' if desired else 'unchecked'}.",
            skipped=True,
        )
    loc.click(timeout=step.timeout_ms)
    return ActionOutcome(message=f"Toggled '{step.target.description}' to checked={desired}.")


def _action_extract_text(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Extract verbatim text/value from an element (including inputs/textareas and Shadow DOM)."""
    assert step.target is not None
    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    text = extract_element_text_verbatim(loc, pierce_shadow=step.target.pierce_shadow)

    if str(step.params.get("strip", "false")).strip().lower() in {"true", "1", "yes"}:
        text = text.strip()

    regex_pat = step.params.get("regex")
    if isinstance(regex_pat, str) and regex_pat:
        m = re.search(regex_pat, text)
        if not m:
            raise ActionExecutionError(
                f"Extracted text from '{step.target.description}' did not match regex '{regex_pat}'."
            )
        text = m.group(1) if m.groups() else m.group(0)

    date_fmt = step.params.get("date_parse_format")
    if isinstance(date_fmt, str) and date_fmt:
        try:
            parsed_dt = datetime.strptime(text.strip(), date_fmt)
            text = parsed_dt.strftime("%Y-%m-%d")
        except ValueError as exc:
            raise ActionExecutionError(
                f"Failed to parse extracted date '{text.strip()}' with format '{date_fmt}': {exc}"
            ) from exc

    allow_blank = str(step.params.get("allow_blank", "true")).strip().lower() not in {"false", "0", "no"}
    if not allow_blank and not text.strip():
        raise ActionExecutionError(
            f"Extracted text from '{step.target.description}' was unexpectedly blank."
        )

    if step.save_as:
        ctx.variables[step.save_as] = text

    return ActionOutcome(
        message=f"Extracted {len(text)} char(s) from '{step.target.description}'"
        + (f" into {{var.{step.save_as}}}" if step.save_as else ""),
        extracted_value=text,
    )


def _action_write_file(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Atomically write a verified UTF-8 text file with Windows-safe naming and root containment."""
    params = step.params
    content = ctx.resolve_text(str(params.get("content", "")))
    allow_empty = str(params.get("allow_empty", "false")).strip().lower() in {"true", "1", "yes"}
    collision_policy = str(params.get("collision_policy", "overwrite")).strip().lower()

    if params.get("output_root") and params.get("filename"):
        root = Path(ctx.resolve_text(str(params["output_root"]))).expanduser().resolve()
        target_dir = root
        if params.get("subfolder"):
            raw_sub = ctx.resolve_text(str(params["subfolder"]))
            safe_sub = sanitize_windows_component(raw_sub, fallback="output", max_len=80)
            target_dir = (root / safe_sub).resolve()
        raw_filename = ctx.resolve_text(str(params["filename"]))
        safe_name = sanitize_windows_component(raw_filename, fallback="output.txt", max_len=120)
        target_path = (target_dir / safe_name).resolve()
        try:
            target_path.relative_to(root)
        except ValueError as exc:
            raise ActionExecutionError(
                f"Unsafe output path resolved outside output_root: {target_path}"
            ) from exc
    else:
        raw_path = ctx.resolve_text(str(params["path"]))
        if ".." in Path(raw_path).parts:
            raise ActionExecutionError(f"Unsafe output path containing '..': {raw_path}")
        target_path = Path(raw_path).expanduser().resolve()

    if target_path.exists():
        if collision_policy == "skip_if_exists":
            return ActionOutcome(
                message=f"File already exists; skipped writing: {target_path}",
                output_paths=[str(target_path)],
                skipped=True,
            )
        if collision_policy == "suffix":
            seed = ctx.resolve_text(str(params.get("collision_seed", content[:64] or str(time.time()))))
            tag = short_stable_id(seed, 8)
            target_path = target_path.with_name(f"{target_path.stem}__{tag}{target_path.suffix}")

    if not allow_empty and not content:
        raise ActionExecutionError(f"Refusing to write empty file to {target_path} (allow_empty=false).")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    atomic_replace_file(tmp_path, target_path)

    # Read-back verification
    written = target_path.read_text(encoding="utf-8")
    if written.replace("\r\n", "\n") != content.replace("\r\n", "\n"):
        raise ActionExecutionError(f"Read-back verification failed for {target_path}.")

    return ActionOutcome(
        message=f"Wrote verified UTF-8 file ({target_path.stat().st_size} bytes) to {target_path}",
        output_paths=[str(target_path)],
    )


def _action_scroll(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Scroll the page or a targeted scrollable container."""
    direction = str(step.params.get("direction", "into_view")).strip().lower()
    delta_y = int(step.params.get("delta_y", 600))

    if step.target is not None:
        loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
        if direction == "into_view":
            loc.scroll_into_view_if_needed(timeout=step.timeout_ms)
        elif direction == "top":
            loc.evaluate("el => { el.scrollTop = 0; }")
        elif direction == "bottom":
            loc.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        elif direction == "down":
            loc.evaluate("(el, dy) => { el.scrollTop += dy; }", delta_y)
        elif direction == "up":
            loc.evaluate("(el, dy) => { el.scrollTop = Math.max(0, el.scrollTop - dy); }", delta_y)
        return ActionOutcome(message=f"Scrolled '{step.target.description}' ({direction}).")

    if direction == "top":
        ctx.page.evaluate("() => window.scrollTo(0, 0)")
    elif direction == "bottom":
        ctx.page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    elif direction == "down":
        ctx.page.evaluate("dy => window.scrollBy(0, dy)", delta_y)
    elif direction == "up":
        ctx.page.evaluate("dy => window.scrollBy(0, -dy)", delta_y)
    return ActionOutcome(message=f"Scrolled page ({direction}).")


def _action_switch_tab(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Switch active ctx.page between tabs in the isolated browser context."""
    mode = str(step.params.get("mode", "latest")).strip().lower()
    deadline = time.monotonic() + (step.timeout_ms / 1000.0)
    target_page: Page | None = None

    while True:
        pages = [p for p in ctx.page.context.pages if not p.is_closed()]
        if pages:
            if mode == "main":
                target_page = pages[0]
            elif mode == "latest":
                if len(pages) > 1 or pages[-1] != ctx.page:
                    target_page = pages[-1]
                elif time.monotonic() >= deadline:
                    target_page = pages[-1]
            elif mode == "index":
                idx = int(step.params.get("index", 0))
                if 0 <= idx < len(pages):
                    target_page = pages[idx]
            elif mode == "url_contains":
                needle = ctx.resolve_text(str(step.params.get("url_contains", ""))).lower()
                for p in reversed(pages):
                    if needle in p.url.lower():
                        target_page = p
                        break

        if target_page is not None:
            break
        if time.monotonic() >= deadline:
            if mode == "index":
                idx = int(step.params.get("index", 0))
                raise ActionExecutionError(f"Tab index {idx} out of range (open tabs: {len(pages)}).")
            if mode == "url_contains":
                needle = ctx.resolve_text(str(step.params.get("url_contains", "")))
                raise ActionExecutionError(f"No open tab URL matched '{needle}'.")
            raise ActionExecutionError("No open browser tabs available to switch to.")
        ctx.page.wait_for_timeout(100)

    target_page.wait_for_load_state("domcontentloaded", timeout=step.timeout_ms)
    if target_page.url and target_page.url != "about:blank":
        ctx.browser_manager.assert_url_allowed(target_page.url)
    target_page.bring_to_front()
    ctx.page = target_page
    return ActionOutcome(message=f"Switched active tab ({mode}) to {target_page.url}")


def _action_capture_pdf(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Capture clipped screenshot(s) of a target element/panel into a verified multi-page PDF."""
    from .export_utils import build_safe_output_path, capture_element_screenshots_to_pdf

    assert step.target is not None
    params = step.params

    if params.get("output_root") and params.get("filename"):
        root = Path(ctx.resolve_text(str(params["output_root"])))
        subfolder = ctx.resolve_text(str(params["subfolder"])) if params.get("subfolder") else None
        filename = ctx.resolve_text(str(params["filename"]))
        if not filename.lower().endswith(".pdf"):
            filename = f"{filename}.pdf"
        collision_seed = (
            ctx.resolve_text(str(params["collision_seed"])) if params.get("collision_seed") else None
        )
        force_suffix = str(params.get("collision_policy", "overwrite")).strip().lower() == "suffix"
        target_pdf = build_safe_output_path(
            root,
            filename,
            subfolder=subfolder,
            collision_seed=collision_seed,
            force_collision_suffix=force_suffix and (root / (subfolder or "") / filename).exists(),
        )
    else:
        raw_path = ctx.resolve_text(str(params["path"]))
        if ".." in Path(raw_path).parts:
            raise ActionExecutionError(f"Unsafe PDF output path containing '..': {raw_path}")
        target_pdf = Path(raw_path).expanduser().resolve()

    if target_pdf.exists() and str(params.get("collision_policy", "overwrite")).strip().lower() == "skip_if_exists":
        return ActionOutcome(
            message=f"PDF already exists; skipped capture: {target_pdf}",
            output_paths=[str(target_pdf)],
            skipped=True,
        )

    target_loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)

    scroll_loc: Locator | None = None
    scroll_sel = params.get("scroll_container_selector")
    if isinstance(scroll_sel, str) and scroll_sel.strip():
        cand = first_visible_in(target_loc.locator(scroll_sel), max_check=5)
        if cand is not None:
            scroll_loc = cand

    raw_captions = params.get("caption_lines")
    caption_lines: list[str] = []
    if isinstance(raw_captions, list):
        caption_lines = [ctx.resolve_text(str(line)) for line in raw_captions if str(line).strip()]

    max_scroll_pages = int(params.get("max_scroll_pages", 10))
    byte_size, page_count = capture_element_screenshots_to_pdf(
        ctx.page,
        target_loc,
        target_pdf,
        caption_lines=caption_lines or None,
        scroll_container=scroll_loc,
        max_scroll_pages=max_scroll_pages,
        timeout_ms=step.timeout_ms,
    )
    return ActionOutcome(
        message=f"Captured verified {page_count}-page PDF ({byte_size} bytes) to {target_pdf}",
        output_paths=[str(target_pdf)],
        artifacts={"pdf_path": str(target_pdf), "pdf_pages": str(page_count)},
    )


def _resolve_loop_base_scope(
    page: Page,
    loop_spec: Any,
) -> Page | Frame | FrameLocator:
    if loop_spec.frame_selector:
        return page.frame_locator(loop_spec.frame_selector)
    if loop_spec.search_all_frames:
        scopes: list[Page | Frame] = [f for f in page.frames if f != page.main_frame] + [page]
        for sc in scopes:
            try:
                if first_visible_in(sc.locator(loop_spec.item_selector), max_check=5) is not None:
                    return sc
            except Exception:
                continue
    return page


def _execute_sub_step(sub_step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Execute one sub-step inside a for_each loop with conditionals, retries, and verification."""
    if sub_step.skip_if_visible is not None and is_target_visible_now(
        ctx.page, sub_step.skip_if_visible, ctx
    ):
        return ActionOutcome(
            message=f"Skipped '{sub_step.id}' (skip_if_visible matched).",
            skipped=True,
        )
    if sub_step.only_if_visible is not None and not is_target_visible_now(
        ctx.page, sub_step.only_if_visible, ctx
    ):
        return ActionOutcome(
            message=f"Skipped '{sub_step.id}' (only_if_visible not visible).",
            skipped=True,
        )

    if sub_step.adapter:
        from .adapters import ADAPTER_REGISTRY

        handler = ADAPTER_REGISTRY[sub_step.adapter]
    else:
        handler = ACTION_REGISTRY[sub_step.action]

    max_attempts = 1 + max(0, sub_step.max_retries)
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            outcome = handler(sub_step, ctx)
            verify_expected_result(sub_step, ctx, outcome.output_paths)
            return outcome
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
    assert last_exc is not None
    raise last_exc


def _action_for_each(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    """Iterate across table rows/cards with pagination/scrolling and durable per-item checkpointing."""
    from .export_utils import (
        LoopCheckpointManifest,
        LoopItemRecord,
        load_loop_manifest,
        save_loop_manifest,
    )
    from .schemas import RunStatus

    assert step.loop is not None
    loop = step.loop

    if loop.checkpoint_file:
        manifest_path = Path(ctx.resolve_text(loop.checkpoint_file)).expanduser().resolve()
    elif ctx.run_dir is not None:
        manifest_path = (ctx.run_dir / f"{step.id}_manifest.json").resolve()
    else:
        manifest_path = (Path.cwd() / f"{step.id}_manifest.json").resolve()

    manifest = load_loop_manifest(manifest_path) or LoopCheckpointManifest(
        run_id=ctx.run_id or "adhoc",
        step_id=step.id,
    )

    all_output_paths: list[str] = []
    seen_this_run: set[str] = set()
    raw_key_counts: dict[str, int] = {}
    total_discovered = 0
    completed_count = 0
    failed_count = 0
    outer_variables = dict(ctx.variables)

    try:
        for page_num in range(1, loop.pagination.max_pages + 1):
            wait_for_loaders_to_clear(ctx.page, step.timeout_ms, ctx.extra_loader_selectors)
            base_scope = _resolve_loop_base_scope(ctx.page, loop)
            list_scope: Page | Frame | FrameLocator | Locator = base_scope
            if loop.container_selector:
                cont = base_scope.locator(loop.container_selector)
                vis_cont = first_visible_in(cont, max_check=5)
                if vis_cont is not None:
                    list_scope = vis_cont

            items_loc = list_scope.locator(loop.item_selector)
            dom_count = items_loc.count()

            # Snapshot visible items on this page
            page_entries: list[tuple[int, str, str | None, str]] = []
            for dom_idx in range(dom_count):
                el = items_loc.nth(dom_idx)
                try:
                    if not el.is_visible():
                        continue
                except Exception:
                    continue

                attr_val: str | None = None
                raw_key = ""
                if loop.key_attribute:
                    try:
                        attr_val = el.get_attribute(loop.key_attribute)
                        raw_key = (attr_val or "").strip()
                    except Exception:
                        raw_key = ""
                elif loop.key_selector:
                    try:
                        raw_key = el.locator(loop.key_selector).first.inner_text(timeout=2000).strip()
                    except Exception:
                        raw_key = ""

                try:
                    item_text = el.inner_text(timeout=2000).strip()
                except Exception:
                    item_text = ""

                if not raw_key:
                    raw_key = normalize_text(item_text)[:120] or f"page{page_num}_row{dom_idx}"

                page_entries.append((dom_idx, raw_key, attr_val, item_text))

            new_items_on_page = 0
            for dom_idx, raw_key, attr_val, item_text in page_entries:
                if total_discovered >= loop.max_items:
                    break

                # For scroll_container virtualization, raw_key with key_attribute/key_selector stays stable
                if loop.pagination.mode == "scroll_container" and raw_key in seen_this_run:
                    continue

                occ = raw_key_counts.get(raw_key, 0) + 1
                raw_key_counts[raw_key] = occ
                item_key = raw_key if occ == 1 else f"{raw_key}__{occ}"
                if item_key in seen_this_run:
                    continue

                seen_this_run.add(item_key)
                total_discovered += 1
                new_items_on_page += 1
                manifest.items_discovered = total_discovered

                # Resume/idempotency check: skip already-completed item if all saved outputs exist & are non-empty
                existing_rec = manifest.find_item(item_key)
                if (
                    existing_rec is not None
                    and existing_rec.status == "completed"
                    and existing_rec.output_paths
                    and all(
                        Path(p).exists() and Path(p).is_file() and Path(p).stat().st_size > 0
                        for p in existing_rec.output_paths
                    )
                ):
                    for p in existing_rec.output_paths:
                        if p not in all_output_paths:
                            all_output_paths.append(p)
                    completed_count += 1
                    continue

                # Reset per-item variable namespace from outer_variables
                ctx.variables = dict(outer_variables)
                ctx.item_context = {
                    "index": str(total_discovered),
                    "page": str(page_num),
                    "key": item_key,
                    "safe_key": sanitize_windows_component(
                        item_key, fallback=f"item_{total_discovered}", max_len=64
                    ),
                    "text": item_text,
                }

                item_outputs: list[str] = []
                try:
                    # Re-resolve item freshly (in case prior item's drawer/back re-rendered the DOM)
                    base_scope = _resolve_loop_base_scope(ctx.page, loop)
                    list_scope = base_scope
                    if loop.container_selector:
                        vis_cont = first_visible_in(base_scope.locator(loop.container_selector), max_check=5)
                        if vis_cont is not None:
                            list_scope = vis_cont

                    current_item_el: Locator | None = None
                    if loop.key_attribute and attr_val is not None:
                        escaped_attr = attr_val.replace('"', '\\"')
                        cand = list_scope.locator(
                            f'{loop.item_selector}[{loop.key_attribute}="{escaped_attr}"]'
                        )
                        current_item_el = first_visible_in(cand, max_check=5)
                    if current_item_el is None:
                        current_item_el = list_scope.locator(loop.item_selector).nth(dom_idx)

                    if loop.click_selector:
                        click_target = first_visible_in(
                            current_item_el.locator(loop.click_selector), max_check=5
                        )
                        if click_target is None:
                            click_target = current_item_el.locator(loop.click_selector).first
                        assert_not_forbidden(
                            click_target,
                            ctx.forbidden_action_labels,
                            context_desc=f"{step.id} item '{item_key}'",
                        )
                        click_target.scroll_into_view_if_needed(timeout=step.timeout_ms)
                        click_target.click(timeout=step.timeout_ms)
                        wait_for_loaders_to_clear(ctx.page, step.timeout_ms, ctx.extra_loader_selectors)

                    for sub_step in step.sub_steps:
                        sub_out = _execute_sub_step(sub_step, ctx)
                        for p in sub_out.output_paths:
                            if p not in item_outputs:
                                item_outputs.append(p)
                            if p not in all_output_paths:
                                all_output_paths.append(p)

                    item_vars = {
                        k: v for k, v in ctx.variables.items() if k not in outer_variables or outer_variables[k] != v
                    }
                    manifest.upsert_item(
                        LoopItemRecord(
                            item_key=item_key,
                            item_index=total_discovered,
                            page_number=page_num,
                            status="completed",
                            output_paths=item_outputs,
                            variables=item_vars,
                        )
                    )
                    save_loop_manifest(manifest, manifest_path)
                    completed_count += 1

                except Exception as exc:
                    err_text = str(exc)
                    manifest.upsert_item(
                        LoopItemRecord(
                            item_key=item_key,
                            item_index=total_discovered,
                            page_number=page_num,
                            status="failed",
                            output_paths=item_outputs,
                            error=err_text,
                        )
                    )
                    manifest.errors.append(f"Item '{item_key}': {err_text}")
                    save_loop_manifest(manifest, manifest_path)
                    failed_count += 1
                    if not loop.continue_on_item_error:
                        raise

            if total_discovered >= loop.max_items:
                break

            # Advance pagination
            if loop.pagination.mode == "none":
                break

            if loop.pagination.mode == "next_button":
                assert loop.pagination.next_button is not None
                try:
                    next_btn = resolve_locator(
                        ctx.page, loop.pagination.next_button, ctx, timeout_ms=1500
                    )
                except Exception:
                    break
                disabled_attr = (next_btn.get_attribute("aria-disabled") or "").strip().lower()
                if not next_btn.is_enabled() or disabled_attr == "true":
                    break
                assert_not_forbidden(
                    next_btn, ctx.forbidden_action_labels, context_desc="pagination next button"
                )
                next_btn.click(timeout=step.timeout_ms)
                wait_for_loaders_to_clear(ctx.page, step.timeout_ms, ctx.extra_loader_selectors)
                ctx.page.wait_for_timeout(150)

            elif loop.pagination.mode == "scroll_container":
                scroller_loc: Locator | None = None
                if loop.pagination.scroll_container is not None:
                    scroller_loc = resolve_locator(
                        ctx.page, loop.pagination.scroll_container, ctx, timeout_ms=step.timeout_ms
                    )
                elif loop.container_selector:
                    base_scope = _resolve_loop_base_scope(ctx.page, loop)
                    scroller_loc = first_visible_in(base_scope.locator(loop.container_selector), max_check=5)

                if scroller_loc is not None:
                    before = scroller_loc.evaluate(
                        "el => ({ top: el.scrollTop || 0, maxTop: Math.max(0, (el.scrollHeight || 0) - (el.clientHeight || 0)), ch: el.clientHeight || 400 })"
                    )
                    if float(before["top"]) >= float(before["maxTop"]) - 4:
                        break
                    step_px = max(120, int(float(before["ch"]) * 0.8))
                    scroller_loc.evaluate("(el, dy) => { el.scrollTop += dy; }", step_px)
                else:
                    before_y = float(ctx.page.evaluate("() => window.scrollY || 0"))
                    max_y = float(
                        ctx.page.evaluate(
                            "() => Math.max(0, document.documentElement.scrollHeight - window.innerHeight)"
                        )
                    )
                    if before_y >= max_y - 4:
                        break
                    ctx.page.evaluate("() => window.scrollBy(0, Math.max(300, window.innerHeight * 0.8))")
                ctx.page.wait_for_timeout(200)
                if new_items_on_page == 0 and page_num > 1:
                    break
    finally:
        ctx.item_context = {}
        ctx.variables = dict(outer_variables)

    save_loop_manifest(manifest, manifest_path)

    artifacts = {
        "items_discovered": str(total_discovered),
        "items_completed": str(completed_count),
        "items_failed": str(failed_count),
        "manifest_path": str(manifest_path),
    }

    if total_discovered == 0:
        override = None if loop.on_empty_status == "completed" else loop.on_empty_status
        return ActionOutcome(
            message=f"Loop '{step.id}' discovered 0 items.",
            output_paths=[],
            artifacts=artifacts,
            run_status_override=override,
        )

    if failed_count > 0:
        return ActionOutcome(
            message=(
                f"Loop '{step.id}' finished with partial results: "
                f"{completed_count}/{total_discovered} completed, {failed_count} failed."
            ),
            output_paths=all_output_paths,
            artifacts=artifacts,
            run_status_override=RunStatus.PARTIAL.value,
        )

    return ActionOutcome(
        message=f"Loop '{step.id}' completed all {completed_count}/{total_discovered} item(s).",
        output_paths=all_output_paths,
        artifacts=artifacts,
    )


ACTION_REGISTRY: dict[ActionType, Callable[[WorkflowStep, ActionContext], ActionOutcome]] = {
    ActionType.NAVIGATE: _action_navigate,
    ActionType.FILL: _action_fill,
    ActionType.CLICK: _action_click,
    ActionType.WAIT_FOR: _action_wait_for,
    ActionType.WAIT_FOR_MANUAL_OTP: _action_wait_for_manual_otp,
    ActionType.DOWNLOAD: _action_download,
    ActionType.VERIFY: _action_verify,
    ActionType.LOGIN: _action_login,
    ActionType.SELECT_OPTION: _action_select_option,
    ActionType.CHECK: _action_check,
    ActionType.EXTRACT_TEXT: _action_extract_text,
    ActionType.WRITE_FILE: _action_write_file,
    ActionType.SCROLL: _action_scroll,
    ActionType.SWITCH_TAB: _action_switch_tab,
    ActionType.CAPTURE_PDF: _action_capture_pdf,
    ActionType.FOR_EACH: _action_for_each,
    ActionType.PRESS_KEY: _action_press_key,
    ActionType.HOVER: _action_hover,
    ActionType.HANDLE_DIALOG: _action_handle_dialog,
    ActionType.GO_BACK: _action_go_back,
    ActionType.CLOSE_TAB: _action_close_tab,
    ActionType.UPLOAD_FILE: _action_upload_file,
}

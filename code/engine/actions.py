"""Shared action registry, locator helpers, and verified row/container scoping."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import (
    Download,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from .browser import BrowserManager
from .download import build_safe_download_path, validate_saved_file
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

    def resolve_text(self, value: str) -> str:
        return substitute_data_template(
            value,
            self.inputs,
            self.credentials,
            default_portal_url=self.default_portal_url,
        )


def normalize_text(value: str) -> str:
    """Collapse internal whitespace and lowercase for reliable comparison."""
    return " ".join(value.split()).casefold()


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
            f"Timed out waiting for {description}. Selectors checked: {combined}"
        ) from exc
    return first_match


def find_column_index(table: Locator, header_patterns: list[str]) -> int | None:
    """Return the 0-based index of a table column matching any header pattern."""
    headers = table.locator("thead th")
    count = headers.count()
    norm_patterns = [normalize_text(p) for p in header_patterns]
    for idx in range(count):
        text = normalize_text(headers.nth(idx).inner_text())
        for pattern in norm_patterns:
            if pattern in text:
                return idx
    return None


def _resolve_row_scope(page: Page, spec: RowScopeSpec, ctx: ActionContext, timeout_ms: int) -> Locator:
    """Find a unique verified table row (and optional action cell) matching RowScopeSpec."""
    tables = page.locator(spec.table_selector)
    table_count = tables.count()
    target_table: Locator | None = None

    if spec.table_headers_any:
        wanted_headers = [normalize_text(h) for h in spec.table_headers_any]
        for idx in range(table_count):
            candidate = tables.nth(idx)
            if not candidate.is_visible():
                continue
            thead = candidate.locator("thead")
            header_text = normalize_text(thead.inner_text()) if thead.count() > 0 else ""
            if any(h in header_text for h in wanted_headers):
                target_table = candidate
                break

    if target_table is None:
        target_table = tables.first
        target_table.wait_for(state="visible", timeout=timeout_ms)

    match_value = ctx.resolve_text(spec.match_value)
    match_norm = normalize_text(match_value)

    match_col_idx = (
        find_column_index(target_table, spec.match_column_headers)
        if spec.match_column_headers
        else None
    )
    exclude_col_idx = (
        find_column_index(target_table, spec.exclude_column_headers)
        if spec.exclude_column_headers
        else None
    )
    exclude_norms = [normalize_text(v) for v in spec.exclude_values]

    rows = target_table.locator("tbody tr")
    row_count = rows.count()
    matched_rows: list[tuple[int, Locator, str]] = []

    for idx in range(row_count):
        row = rows.nth(idx)
        if not row.is_visible():
            continue
        cells = row.locator("td")
        if cells.count() == 0:
            continue

        if exclude_col_idx is not None and cells.count() > exclude_col_idx and exclude_norms:
            excl_text = normalize_text(cells.nth(exclude_col_idx).inner_text())
            if any(ev in excl_text for ev in exclude_norms):
                continue

        is_match = False
        if match_col_idx is not None and cells.count() > match_col_idx:
            cell_norm = normalize_text(cells.nth(match_col_idx).inner_text())
            is_match = (cell_norm == match_norm) if spec.match_mode == "exact" else (match_norm in cell_norm)
        elif spec.fallback_any_cell or match_col_idx is None:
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
        action_col_idx = find_column_index(target_table, spec.action_column_headers)
        if action_col_idx is not None:
            cells = matched_row.locator("td")
            if cells.count() > action_col_idx:
                return cells.nth(action_col_idx)
    return matched_row


def resolve_locator(
    page: Page,
    target: TargetSpec,
    ctx: ActionContext,
    timeout_ms: int,
) -> Locator:
    """Resolve a TargetSpec into a Playwright Locator, respecting container and row scoping."""
    if target.unresolved:
        raise ActionExecutionError(
            f"Target '{target.description}' is marked unresolved and cannot be executed."
        )

    scope: Page | Locator = page
    if target.row_scope is not None:
        scope = _resolve_row_scope(page, target.row_scope, ctx, timeout_ms)
    elif target.container_selector:
        container = page.locator(target.container_selector)
        if container.count() > 0:
            scope = container

    if target.selectors:
        return find_first_visible(scope, target.selectors, timeout_ms, target.description)

    if target.role:
        if target.name_regex:
            loc = scope.get_by_role(target.role, name=re.compile(target.name_regex, re.I)).first
        elif target.name:
            loc = scope.get_by_role(target.role, name=ctx.resolve_text(target.name)).first
        else:
            loc = scope.get_by_role(target.role).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        return loc

    if target.text_regex:
        loc = scope.get_by_text(re.compile(target.text_regex, re.I)).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        return loc

    if target.text:
        loc = scope.get_by_text(ctx.resolve_text(target.text)).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        return loc

    if target.placeholder:
        loc = scope.get_by_placeholder(ctx.resolve_text(target.placeholder)).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        return loc

    if target.label:
        loc = scope.get_by_label(ctx.resolve_text(target.label)).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        return loc

    raise ActionExecutionError(f"Target '{target.description}' has no usable locator.")


def is_target_visible_now(page: Page, target: TargetSpec, ctx: ActionContext) -> bool:
    """Non-throwing immediate visibility check used for idempotency and OTP detection."""
    try:
        loc = resolve_locator(page, target, ctx, timeout_ms=500)
        return loc.is_visible()
    except Exception:
        return False


def verify_expected_result(step: WorkflowStep, ctx: ActionContext, output_paths: list[str]) -> None:
    """Verify the step's ExpectedResult before allowing the graph to advance."""
    exp = step.expected_result
    if exp.wait_for_loaders:
        wait_for_loaders_to_clear(ctx.page, step.timeout_ms)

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


def _action_navigate(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    raw_url = str(step.params["url"])
    url = ctx.resolve_text(raw_url)
    ctx.browser_manager.assert_url_allowed(url)
    ctx.page.goto(url, wait_until="domcontentloaded", timeout=step.timeout_ms)
    wait_for_loaders_to_clear(ctx.page, step.timeout_ms)
    ctx.browser_manager.assert_url_allowed(ctx.page.url)
    return ActionOutcome(message=f"Navigated to {url}")


def _action_fill(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None
    raw_value = str(step.params["value"])
    value = ctx.resolve_text(raw_value)
    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    loc.click(timeout=step.timeout_ms)
    loc.fill(value, timeout=step.timeout_ms)
    return ActionOutcome(message=f"Filled '{step.target.description}'")


def _action_click(step: WorkflowStep, ctx: ActionContext) -> ActionOutcome:
    assert step.target is not None
    loc = resolve_locator(ctx.page, step.target, ctx, timeout_ms=step.timeout_ms)
    loc.click(timeout=step.timeout_ms)
    return ActionOutcome(message=f"Clicked '{step.target.description}'")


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
    wait_for_loaders_to_clear(ctx.page, ctx.navigation_timeout_ms)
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


ACTION_REGISTRY: dict[ActionType, Callable[[WorkflowStep, ActionContext], ActionOutcome]] = {
    ActionType.NAVIGATE: _action_navigate,
    ActionType.FILL: _action_fill,
    ActionType.CLICK: _action_click,
    ActionType.WAIT_FOR: _action_wait_for,
    ActionType.WAIT_FOR_MANUAL_OTP: _action_wait_for_manual_otp,
    ActionType.DOWNLOAD: _action_download,
    ActionType.VERIFY: _action_verify,
}

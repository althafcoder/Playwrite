"""Live non-secret DOM, iframe, Shadow DOM, and accessibility discovery helper.

Captures structured observation bundles under instructions/<bot_id>/observations/
so the AI workflow builder (builder.py) can produce verified JSON workflows for
complex websites without manual DevTools selector hunting.

Security guarantees:
- Never records input values (passwords, emails, form values are never read).
- Strips URL query parameters that may contain tokens/session IDs.
- Read-only inspection only: never clicks, fills, submits, or modifies page state.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Frame, Page

from .browser import BrowserManager
from .download import sanitize_windows_component
from .paths import BROWSER_PROFILES_DIR, get_instructions_dir
from .validator import load_bot

_INSPECT_FRAME_JS = """(maxElements) => {
    function isVisible(el) {
        if (!el || el.nodeType !== 1) return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
            return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    }

    function buildSelector(el) {
        if (el.id) return '#' + CSS.escape(el.id);
        const testId = el.getAttribute('data-testid') || el.getAttribute('data-test-id') || el.getAttribute('data-ref');
        if (testId) {
            const attr = el.hasAttribute('data-testid') ? 'data-testid' : (el.hasAttribute('data-test-id') ? 'data-test-id' : 'data-ref');
            return `${el.tagName.toLowerCase()}[${attr}="${testId.replace(/"/g, '\\\\"')}"]`;
        }
        const name = el.getAttribute('name');
        if (name) return `${el.tagName.toLowerCase()}[name="${name.replace(/"/g, '\\\\"')}"]`;
        const aria = el.getAttribute('aria-label');
        if (aria) return `${el.tagName.toLowerCase()}[aria-label="${aria.replace(/"/g, '\\\\"')}"]`;
        const cls = (typeof el.className === 'string' ? el.className : '')
            .trim().split(/\\s+/).filter(c => c && c.length <= 40).slice(0, 2);
        if (cls.length > 0) return el.tagName.toLowerCase() + '.' + cls.map(c => CSS.escape(c)).join('.');
        return el.tagName.toLowerCase();
    }

    const INTERACTIVE_SEL = [
        'a', 'button', 'input', 'select', 'textarea',
        '[role="button"]', '[role="link"]', '[role="tab"]', '[role="menuitem"]',
        '[role="option"]', '[role="combobox"]', '[role="checkbox"]', '[role="radio"]',
        '[role="textbox"]'
    ].join(',');

    const elements = [];
    const shadowHosts = [];
    const tables = [];
    const dialogsAndDrawers = [];
    const listAndCardContainers = [];
    const readableFields = [];
    const loaders = new Set();

    function collectFromRoot(root, inShadow, shadowHostTag) {
        if (!root || !root.querySelectorAll) return;

        // Interactive elements (strictly non-secret: never read .value)
        for (const el of root.querySelectorAll(INTERACTIVE_SEL)) {
            if (elements.length >= maxElements) break;
            if (!isVisible(el)) continue;
            const tag = (el.tagName || '').toLowerCase();
            const typeAttr = (el.getAttribute('type') || '').toLowerCase();
            if (tag === 'input' && typeAttr === 'hidden') continue;

            // Never read input/textarea values; only read visible label/text for non-input elements
            let text = '';
            if (tag !== 'input' && tag !== 'textarea') {
                text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
            }
            elements.push({
                tag,
                type: typeAttr || null,
                role: el.getAttribute('role') || null,
                id: el.id || null,
                name: el.getAttribute('name') || null,
                aria_label: el.getAttribute('aria-label') || null,
                placeholder: el.getAttribute('placeholder') || null,
                text: text || null,
                suggested_selector: buildSelector(el),
                in_shadow_dom: inShadow,
                shadow_host_tag: shadowHostTag || null,
            });
        }

        // Tables & ARIA / AG-Grid containers (including col-id metadata for row_scope)
        for (const tbl of root.querySelectorAll('table, [role="grid"], [role="table"], wfn-grid')) {
            if (!isVisible(tbl)) continue;
            const headerEls = Array.from(tbl.querySelectorAll('thead th, [role="columnheader"]')).slice(0, 25);
            const headers = headerEls
                .map(h => (h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim())
                .filter(Boolean);
            const columns = headerEls.map(h => ({
                text: (h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim(),
                col_id: h.getAttribute('col-id') || null,
                aria_colindex: h.getAttribute('aria-colindex') || null,
            })).filter(c => c.text || c.col_id);
            const rowCount = tbl.querySelectorAll('tbody tr, [role="row"]').length;
            tables.push({
                tag: (tbl.tagName || '').toLowerCase(),
                role: tbl.getAttribute('role') || null,
                suggested_selector: buildSelector(tbl),
                headers,
                columns,
                row_count: rowCount,
                in_shadow_dom: inShadow,
            });
        }

        // Dialogs, modals, and slide-over drawers (useful for capture_pdf & container_selector)
        const DIALOG_SEL = '[role="dialog"], [role="alertdialog"], .modal, [class*="drawer" i], [class*="slide-over" i], [class*="panel" i]';
        for (const dlg of root.querySelectorAll(DIALOG_SEL)) {
            if (dialogsAndDrawers.length >= 15) break;
            if (!isVisible(dlg)) continue;
            const headingEl = dlg.querySelector('h1, h2, h3, h4, [role="heading"]');
            const heading = headingEl
                ? (headingEl.innerText || headingEl.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80)
                : null;
            dialogsAndDrawers.push({
                tag: (dlg.tagName || '').toLowerCase(),
                role: dlg.getAttribute('role') || null,
                heading,
                suggested_selector: buildSelector(dlg),
                in_shadow_dom: inShadow,
            });
        }

        // Repeated card / list containers (useful for for_each loop.item_selector)
        const ITEM_CAND_SEL = '[role="listitem"], [class*="card" i], [class*="list-item" i], [class*="note-row" i], li';
        const groupedItems = new Map();
        for (const item of root.querySelectorAll(ITEM_CAND_SEL)) {
            if (!isVisible(item)) continue;
            const sel = buildSelector(item);
            if (!sel || sel === 'li' || sel === 'div') continue;
            const parentSel = item.parentElement ? buildSelector(item.parentElement) : null;
            const key = `${parentSel || ''}||${sel}`;
            const cur = groupedItems.get(key) || { container_selector: parentSel, item_selector: sel, count: 0, in_shadow_dom: inShadow };
            cur.count += 1;
            groupedItems.set(key, cur);
        }
        for (const entry of groupedItems.values()) {
            if (listAndCardContainers.length >= 15) break;
            if (entry.count >= 2) {
                listAndCardContainers.push(entry);
            }
        }

        // Structural headings & labeled readable containers (never read input/textarea .value)
        for (const hdr of root.querySelectorAll('h1, h2, h3, [role="heading"], [contenteditable="true"]')) {
            if (readableFields.length >= 30) break;
            if (!isVisible(hdr)) continue;
            const tag = (hdr.tagName || '').toLowerCase();
            const isEditable = hdr.getAttribute('contenteditable') === 'true';
            readableFields.push({
                tag,
                role: hdr.getAttribute('role') || null,
                aria_label: hdr.getAttribute('aria-label') || null,
                text: isEditable ? null : (hdr.innerText || hdr.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80),
                suggested_selector: buildSelector(hdr),
                in_shadow_dom: inShadow,
            });
        }

        // Potential loading overlays/spinners
        for (const ldr of root.querySelectorAll('[role="progressbar"], [aria-busy], [id*="busy" i], [class*="spinner" i], [class*="loading" i]')) {
            loaders.add(buildSelector(ldr));
        }

        // Traverse open Shadow DOM hosts
        for (const node of root.querySelectorAll('*')) {
            if (node.shadowRoot) {
                const hostTag = (node.tagName || '').toLowerCase();
                shadowHosts.push({
                    tag: hostTag,
                    id: node.id || null,
                    suggested_selector: buildSelector(node),
                });
                collectFromRoot(node.shadowRoot, true, hostTag);
            }
        }
    }

    collectFromRoot(document, false, null);

    return {
        interactive_elements: elements,
        tables,
        dialogs_and_drawers: dialogsAndDrawers,
        list_and_card_containers: listAndCardContainers,
        readable_fields: readableFields,
        shadow_hosts: shadowHosts.slice(0, 40),
        detected_loaders: Array.from(loaders).slice(0, 20),
    };
}"""


def _sanitize_url_for_observation(raw_url: str) -> str:
    """Remove query string values (which may hold tokens/secrets) while preserving host/path/hash."""
    if not raw_url:
        return ""
    try:
        parts = urlsplit(raw_url)
        clean_query = "REDACTED" if parts.query else ""
        return urlunsplit((parts.scheme, parts.netloc, parts.path, clean_query, parts.fragment))
    except Exception:
        return raw_url.split("?", 1)[0]


def _inspect_single_frame(frame: Frame, *, is_main: bool, max_elements: int) -> dict[str, Any]:
    try:
        data = frame.evaluate(_INSPECT_FRAME_JS, max_elements)
    except Exception as exc:
        data = {
            "interactive_elements": [],
            "tables": [],
            "dialogs_and_drawers": [],
            "list_and_card_containers": [],
            "readable_fields": [],
            "shadow_hosts": [],
            "detected_loaders": [],
            "inspection_error": str(exc),
        }
    return {
        "name": frame.name or ("main" if is_main else "unnamed_iframe"),
        "url": _sanitize_url_for_observation(frame.url),
        "is_main": is_main,
        **data,
    }


def capture_page_observation(
    page: Page,
    *,
    screen_name: str,
    screenshot_path: Path | None = None,
    max_elements_per_frame: int = 200,
) -> dict[str, Any]:
    """Capture a non-secret structural DOM, frame, Shadow DOM, and table snapshot of the active page."""
    frames_data: list[dict[str, Any]] = []
    for frame in page.frames:
        frames_data.append(
            _inspect_single_frame(
                frame,
                is_main=(frame == page.main_frame),
                max_elements=max_elements_per_frame,
            )
        )

    title = ""
    try:
        title = page.title()
    except Exception:
        pass

    screenshot_rel: str | None = None
    if screenshot_path is not None:
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshot_path), full_page=False)
        screenshot_rel = screenshot_path.name

    return {
        "schema_version": "1.0",
        "screen_name": screen_name,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "url": _sanitize_url_for_observation(page.url),
        "title": title,
        "frame_count": len(frames_data),
        "has_iframes": len(frames_data) > 1,
        "screenshot": screenshot_rel,
        "frames": frames_data,
    }


def save_observation_bundle(
    bot_id: str,
    screen_name: str,
    page: Page,
    *,
    instructions_root: Path | None = None,
    include_screenshot: bool = True,
) -> tuple[Path, Path | None]:
    """Persist a non-secret observation JSON (+ optional PNG) under instructions/<bot_id>/observations/."""
    instr_dir = (instructions_root / bot_id) if instructions_root else get_instructions_dir(bot_id)
    obs_dir = instr_dir / "observations"
    obs_dir.mkdir(parents=True, exist_ok=True)

    existing_count = len(list(obs_dir.glob("*.json")))
    safe_name = sanitize_windows_component(
        screen_name.strip().replace(" ", "_"), fallback="screen", max_len=60
    )
    stem = f"{existing_count + 1:02d}_{safe_name}"
    json_path = obs_dir / f"{stem}.json"
    png_path = (obs_dir / f"{stem}.png") if include_screenshot else None

    obs = capture_page_observation(page, screen_name=screen_name, screenshot_path=png_path)
    json_path.write_text(json.dumps(obs, indent=2), encoding="utf-8")
    return json_path, png_path


def inspect_bot_interactive(
    bot_id: str,
    *,
    bots_dir: Path | None = None,
    instructions_root: Path | None = None,
) -> list[Path]:
    """Launch a visible browser for bot_id so the operator can capture live DOM observations per screen."""
    bot = load_bot(bot_id, bots_dir=bots_dir)
    user_data_dir = (BROWSER_PROFILES_DIR / bot.account_profile) if bot.persist_session else None

    bm = BrowserManager(
        headless=False,
        element_timeout_ms=bot.timeouts.element_timeout_ms,
        navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
        allowed_domains=bot.allowed_domains,
        user_data_dir=user_data_dir,
    )
    saved: list[Path] = []
    try:
        page = bm.start()
        bm.assert_url_allowed(bot.website)
        page.goto(bot.website, wait_until="domcontentloaded", timeout=bot.timeouts.navigation_timeout_ms)

        print(f"\nLive DOM Inspector started for '{bot.bot_id}' ({bot.website}).")
        print("Navigate manually in the open browser (complete login/MFA if needed).")
        print("Type a screen name and press Enter to capture DOM + screenshot, or 'q' to finish.\n")

        while True:
            try:
                label = input("Screen name to capture (or 'q' to quit): ").strip()
            except EOFError:
                break
            if label.lower() in {"q", "quit", "exit", "done"}:
                break
            screen_name = label or f"screen_{len(saved) + 1}"
            active_pages = [p for p in page.context.pages if not p.is_closed()]
            current = active_pages[-1] if active_pages else page
            json_path, png_path = save_observation_bundle(
                bot.bot_id,
                screen_name,
                current,
                instructions_root=instructions_root,
            )
            saved.append(json_path)
            print(f"  Captured: {json_path.name}" + (f" + {png_path.name}" if png_path else ""))
    finally:
        bm.close()

    return saved

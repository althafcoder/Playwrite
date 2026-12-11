"""Unit and end-to-end Playwright tests for universal Playwright UI primitives & ARIA/AG-Grid row_scope."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = PROJECT_ROOT / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.runner import run_bot
from engine.schemas import (
    ActionType,
    BotDefinition,
    ExpectedResult,
    RowScopeSpec,
    RunStatus,
    TargetSpec,
    WorkflowDefinition,
    WorkflowStatus,
    WorkflowStep,
)
from engine.validator import validate_workflow


def _sample_bot(**overrides: Any) -> BotDefinition:
    base = {
        "bot_id": "ui_primitives_bot",
        "name": "UI Primitives Bot",
        "website": "http://127.0.0.1:9999/",
        "allowed_domains": ["127.0.0.1"],
        "workflow_file": "workflow.v1.json",
        "account_profile": "demo_default",
        "default_inputs": {},
        "headless": True,
    }
    base.update(overrides)
    return BotDefinition.model_validate(base)


# ---------------------------------------------------------------------------
# 1. Validation Tests
# ---------------------------------------------------------------------------


def test_validator_enforces_new_primitive_contracts_and_upload_guardrail() -> None:
    bot = _sample_bot(allow_file_upload=False)

    bad_wf = WorkflowDefinition(
        bot_id=bot.bot_id,
        version="1.0.0",
        status=WorkflowStatus.READY,
        steps=[
            WorkflowStep(
                id="bad_press",
                name="Bad Press",
                action=ActionType.PRESS_KEY,
                params={"count": 99},
                expected_result=ExpectedResult(description="ok"),
            ),
            WorkflowStep(
                id="bad_dialog",
                name="Bad Dialog",
                action=ActionType.HANDLE_DIALOG,
                params={"decision": "ignore"},
                expected_result=ExpectedResult(description="ok"),
            ),
            WorkflowStep(
                id="bad_click",
                name="Bad Click",
                action=ActionType.CLICK,
                params={"button": "invalid_btn"},
                target=TargetSpec(description="btn", selectors=["#btn"]),
                expected_result=ExpectedResult(description="ok"),
            ),
            WorkflowStep(
                id="bad_fill_delay",
                name="Bad Fill Delay",
                action=ActionType.FILL,
                params={"value": "abc", "type_delay_ms": 5000},
                target=TargetSpec(description="input", selectors=["#inp"]),
                expected_result=ExpectedResult(description="ok"),
            ),
            WorkflowStep(
                id="bad_close_tab",
                name="Bad Close Tab",
                action=ActionType.CLOSE_TAB,
                params={"switch_to": "first"},
                expected_result=ExpectedResult(description="ok"),
            ),
            WorkflowStep(
                id="blocked_upload",
                name="Blocked Upload",
                action=ActionType.UPLOAD_FILE,
                params={"file_path": r"C:\tmp\demo.txt"},
                target=TargetSpec(description="file input", selectors=["#file"]),
                expected_result=ExpectedResult(description="ok"),
            ),
        ],
    )
    res = validate_workflow(bot, bad_wf, require_ready=True)
    assert not res.valid
    joined = "\n".join(res.errors).lower()
    assert "requires a non-empty string 'key'" in joined
    assert "count must be between 1 and 50" in joined
    assert "invalid decision 'ignore'" in joined
    assert "invalid button 'invalid_btn'" in joined
    assert "type_delay_ms must be between 0 and 1000" in joined
    assert "invalid switch_to 'first'" in joined
    assert "bot.allow_file_upload is false" in joined

    # When allow_file_upload=True, a valid upload_file step passes validation
    upload_bot = _sample_bot(allow_file_upload=True)
    ok_upload_wf = WorkflowDefinition(
        bot_id=upload_bot.bot_id,
        version="1.0.0",
        status=WorkflowStatus.READY,
        steps=[
            WorkflowStep(
                id="ok_upload",
                name="Upload File",
                action=ActionType.UPLOAD_FILE,
                params={"file_path": r"C:\tmp\demo.txt"},
                target=TargetSpec(description="file input", selectors=["#file"]),
                expected_result=ExpectedResult(description="ok"),
            )
        ],
    )
    res_ok = validate_workflow(upload_bot, ok_upload_wf, require_ready=True)
    assert res_ok.valid, res_ok.errors


# ---------------------------------------------------------------------------
# 2. Live Playwright End-to-End Fixture Server
# ---------------------------------------------------------------------------


_FIXTURE_MAIN_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Universal Primitives Portal</title>
<style>
  .hidden { display: none; }
  .hover-menu { position: relative; display: inline-block; padding: 8px; background: #eee; }
  .hover-dropdown { display: none; padding: 6px; background: #ddd; }
  .hover-menu:hover .hover-dropdown { display: block; }
  .ag-grid { border: 1px solid #888; margin-top: 12px; }
  .ag-row { display: flex; gap: 16px; padding: 6px; border-bottom: 1px solid #ccc; }
</style>
</head>
<body>
  <h1 id="main-heading">Universal Primitives Portal</h1>

  <!-- Debounced search input requiring keystrokes + Enter -->
  <input id="search-box" value="STALE_TEXT" />
  <div id="search-status">idle</div>

  <!-- Hover menu revealing action button -->
  <div id="hover-trigger" class="hover-menu">
    Hover Actions
    <div class="hover-dropdown">
      <button id="hover-item-btn" type="button">Hover Reveal Action</button>
    </div>
  </div>
  <div id="hover-status">none</div>

  <!-- Double-click and right-click buttons -->
  <button id="dbl-btn" type="button">Double Click Me</button>
  <button id="ctx-btn" type="button">Right Click Me</button>
  <div id="click-status">none</div>

  <!-- Modal dismissed by Escape key -->
  <button id="open-modal-btn" type="button">Open Modal</button>
  <div id="demo-modal" class="hidden">Modal Content (Press Escape)</div>

  <!-- ARIA / AG-Grid table with col-id attributes -->
  <div id="people-grid" class="ag-grid" role="grid">
    <div class="ag-row" role="row">
      <div role="columnheader" col-id="empId" aria-colindex="1">Employee ID</div>
      <div role="columnheader" col-id="status" aria-colindex="2">Status</div>
      <div role="columnheader" col-id="actions" aria-colindex="3">Actions</div>
    </div>
    <div class="ag-row" role="row">
      <div role="gridcell" col-id="empId" aria-colindex="1">EMP-42</div>
      <div role="gridcell" col-id="status" aria-colindex="2">Terminated</div>
      <div role="gridcell" col-id="actions" aria-colindex="3">
        <button class="open-row-btn" data-row="terminated">Open</button>
      </div>
    </div>
    <div class="ag-row" role="row">
      <div role="gridcell" col-id="empId" aria-colindex="1">EMP-42</div>
      <div role="gridcell" col-id="status" aria-colindex="2">Active</div>
      <div role="gridcell" col-id="actions" aria-colindex="3">
        <button class="open-row-btn" data-row="active">Open</button>
      </div>
    </div>
  </div>
  <div id="grid-status">none</div>

  <!-- Dialog triggers -->
  <button id="confirm-btn" type="button">Trigger Confirm</button>
  <button id="prompt-btn" type="button">Trigger Prompt</button>
  <button id="no-dialog-btn" type="button">No Dialog Button</button>
  <div id="dialog-status">none</div>

  <!-- Navigation and new tab links -->
  <a id="subpage-link" href="/subpage">Go To Subpage</a>
  <a id="newtab-link" href="/subpage" target="_blank">Open Subpage Tab</a>

  <!-- File uploads: direct input + custom chooser button -->
  <input id="direct-file-input" type="file" />
  <button id="custom-upload-btn" type="button">Choose File via Button</button>
  <input id="hidden-file-input" type="file" class="hidden" />
  <div id="upload-status">none</div>

<script>
  let keystrokeCount = 0;
  const searchBox = document.getElementById('search-box');
  searchBox.addEventListener('keydown', (e) => {
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) keystrokeCount += 1;
    if (e.key === 'Enter') {
      document.getElementById('search-status').textContent =
        'searched:' + searchBox.value + ':keys=' + keystrokeCount;
    }
  });

  document.getElementById('hover-item-btn').addEventListener('click', () => {
    document.getElementById('hover-status').textContent = 'hover-clicked';
  });

  document.getElementById('dbl-btn').addEventListener('dblclick', () => {
    document.getElementById('click-status').textContent = 'dblclicked';
  });

  document.getElementById('ctx-btn').addEventListener('contextmenu', (e) => {
    e.preventDefault();
    document.getElementById('click-status').textContent = 'rightclicked';
  });

  document.getElementById('open-modal-btn').addEventListener('click', () => {
    document.getElementById('demo-modal').classList.remove('hidden');
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      document.getElementById('demo-modal').classList.add('hidden');
    }
  });

  for (const btn of document.querySelectorAll('.open-row-btn')) {
    btn.addEventListener('click', () => {
      document.getElementById('grid-status').textContent = 'opened:' + btn.getAttribute('data-row');
    });
  }

  document.getElementById('confirm-btn').addEventListener('click', () => {
    const ok = window.confirm('Confirm export for EMP-42?');
    document.getElementById('dialog-status').textContent = ok ? 'confirm:accepted' : 'confirm:dismissed';
  });

  document.getElementById('prompt-btn').addEventListener('click', () => {
    const val = window.prompt('Enter reason code:');
    document.getElementById('dialog-status').textContent = 'prompt:' + (val || '');
  });

  document.getElementById('direct-file-input').addEventListener('change', (e) => {
    const f = e.target.files[0];
    document.getElementById('upload-status').textContent = 'direct:' + (f ? f.name : '');
  });

  document.getElementById('custom-upload-btn').addEventListener('click', () => {
    document.getElementById('hidden-file-input').click();
  });
  document.getElementById('hidden-file-input').addEventListener('change', (e) => {
    const f = e.target.files[0];
    document.getElementById('upload-status').textContent = 'chooser:' + (f ? f.name : '');
  });
</script>
</body>
</html>
"""

_FIXTURE_SUBPAGE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Subpage</title></head>
<body><h2 id="subpage-heading">Subpage Detail</h2></body></html>
"""


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/subpage"):
            body = _FIXTURE_SUBPAGE_HTML.encode("utf-8")
        else:
            body = _FIXTURE_MAIN_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def test_universal_playwright_ui_primitives_end_to_end(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        upload_a = tmp_path / "sample_direct.txt"
        upload_a.write_text("hello direct upload", encoding="utf-8")
        upload_b = tmp_path / "sample_chooser.txt"
        upload_b.write_text("hello chooser upload", encoding="utf-8")

        bots_dir = tmp_path / "bots"
        bot_dir = bots_dir / "ui_primitives_bot"
        bot_dir.mkdir(parents=True)

        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir(parents=True)
        (profiles_dir / "profiles.local.json").write_text(
            json.dumps(
                {
                    "profiles": {
                        "demo_default": {
                            "profile_id": "demo_default",
                            "description": "Local test profile",
                            "username_env": "DEMO_TEST_USER",
                            "password_env": "DEMO_TEST_PASS",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        env_path = tmp_path / ".env"
        env_path.write_text("DEMO_TEST_USER=u\nDEMO_TEST_PASS=p\n", encoding="utf-8")

        base_url = f"http://127.0.0.1:{port}"
        bot_cfg = {
            "bot_id": "ui_primitives_bot",
            "name": "UI Primitives E2E",
            "website": base_url,
            "allowed_domains": ["127.0.0.1"],
            "workflow_file": "workflow.v1.json",
            "account_profile": "demo_default",
            "default_inputs": {
                "direct_file": str(upload_a),
                "chooser_file": str(upload_b),
            },
            "headless": True,
            "allow_file_upload": True,
            "timeouts": {
                "element_timeout_ms": 8000,
                "navigation_timeout_ms": 10000,
                "otp_timeout_ms": 15000,
            },
        }
        (bot_dir / "bot.json").write_text(json.dumps(bot_cfg, indent=2), encoding="utf-8")

        wf = WorkflowDefinition(
            bot_id="ui_primitives_bot",
            version="1.0.0",
            status=WorkflowStatus.READY,
            required_inputs=["direct_file", "chooser_file"],
            steps=[
                WorkflowStep(
                    id="open_main",
                    name="Open Main",
                    action=ActionType.NAVIGATE,
                    params={"url": base_url},
                    expected_result=ExpectedResult(
                        description="Heading visible",
                        target=TargetSpec(description="Main heading", selectors=["#main-heading"]),
                    ),
                ),
                # 1. Debounced fill with clear_first + type_delay_ms + press_enter
                WorkflowStep(
                    id="debounced_search",
                    name="Debounced Search Fill",
                    action=ActionType.FILL,
                    params={
                        "value": "EMP-42",
                        "clear_first": True,
                        "type_delay_ms": 10,
                        "press_enter": True,
                    },
                    target=TargetSpec(description="Search box", selectors=["#search-box"]),
                    timeout_ms=8000,
                    expected_result=ExpectedResult(
                        description="Keystrokes and Enter fired",
                        target=TargetSpec(
                            description="Search result status",
                            text="searched:EMP-42:keys=6",
                        ),
                        wait_for_loaders=False,
                    ),
                ),
                # 2. Hover menu reveal + click
                WorkflowStep(
                    id="hover_menu",
                    name="Hover Menu",
                    action=ActionType.HOVER,
                    params={"wait_after_ms": 50},
                    target=TargetSpec(description="Hover trigger", selectors=["#hover-trigger"]),
                    expected_result=ExpectedResult(
                        description="Dropdown button visible",
                        target=TargetSpec(description="Hover item", selectors=["#hover-item-btn"]),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="click_hover_item",
                    name="Click Hover Item",
                    action=ActionType.CLICK,
                    target=TargetSpec(description="Hover item", selectors=["#hover-item-btn"]),
                    expected_result=ExpectedResult(
                        description="Hover action fired",
                        target=TargetSpec(description="Hover status", text="hover-clicked"),
                        wait_for_loaders=False,
                    ),
                ),
                # 3. Double click & right click
                WorkflowStep(
                    id="double_click_btn",
                    name="Double Click Button",
                    action=ActionType.CLICK,
                    params={"double_click": True, "scroll_into_view": True},
                    target=TargetSpec(description="Double-click button", selectors=["#dbl-btn"]),
                    expected_result=ExpectedResult(
                        description="Double click status",
                        target=TargetSpec(description="Click status", text="dblclicked"),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="right_click_btn",
                    name="Right Click Button",
                    action=ActionType.CLICK,
                    params={"button": "right"},
                    target=TargetSpec(description="Right-click button", selectors=["#ctx-btn"]),
                    expected_result=ExpectedResult(
                        description="Right click status",
                        target=TargetSpec(description="Click status", text="rightclicked"),
                        wait_for_loaders=False,
                    ),
                ),
                # 4. press_key (Escape closes modal)
                WorkflowStep(
                    id="open_modal",
                    name="Open Modal",
                    action=ActionType.CLICK,
                    target=TargetSpec(description="Open Modal", selectors=["#open-modal-btn"]),
                    expected_result=ExpectedResult(
                        description="Modal visible",
                        target=TargetSpec(description="Modal", selectors=["#demo-modal"]),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="press_escape",
                    name="Press Escape",
                    action=ActionType.PRESS_KEY,
                    params={"key": "Escape", "count": 1},
                    expected_result=ExpectedResult(description="Escape dispatched", wait_for_loaders=False),
                ),
                # 5. ARIA / AG-Grid row_scope (match EMP-42, exclude Terminated, click Actions column)
                WorkflowStep(
                    id="click_ag_grid_active_row",
                    name="Click Active EMP-42 Row in AG-Grid",
                    action=ActionType.CLICK,
                    target=TargetSpec(
                        description="Active row Open button",
                        selectors=["button.open-row-btn"],
                        row_scope=RowScopeSpec(
                            table_headers_any=["Employee ID", "Status"],
                            match_column_headers=["Employee ID"],
                            match_value="EMP-42",
                            match_mode="exact",
                            exclude_column_headers=["Status"],
                            exclude_values=["Terminated"],
                            action_column_headers=["Actions"],
                        ),
                    ),
                    expected_result=ExpectedResult(
                        description="Active row opened",
                        target=TargetSpec(description="Grid status", text="opened:active"),
                        wait_for_loaders=False,
                    ),
                ),
                # 6. handle_dialog: confirm (accept + save_as), prompt (prompt_text), and optional no-dialog
                WorkflowStep(
                    id="accept_confirm",
                    name="Accept Confirm Dialog",
                    action=ActionType.HANDLE_DIALOG,
                    params={"decision": "accept"},
                    save_as="confirm_msg",
                    target=TargetSpec(description="Confirm button", selectors=["#confirm-btn"]),
                    expected_result=ExpectedResult(
                        description="Confirm accepted",
                        target=TargetSpec(description="Dialog status", text="confirm:accepted"),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="answer_prompt",
                    name="Answer Prompt Dialog",
                    action=ActionType.HANDLE_DIALOG,
                    params={"decision": "accept", "prompt_text": "AUD-99"},
                    target=TargetSpec(description="Prompt button", selectors=["#prompt-btn"]),
                    expected_result=ExpectedResult(
                        description="Prompt answered",
                        target=TargetSpec(description="Dialog status", text="prompt:AUD-99"),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="optional_dialog",
                    name="Optional Dialog Skips Cleanly",
                    action=ActionType.HANDLE_DIALOG,
                    params={"decision": "accept", "must_appear": False, "wait_ms": 150},
                    target=TargetSpec(description="No dialog button", selectors=["#no-dialog-btn"]),
                    expected_result=ExpectedResult(description="No dialog OK", wait_for_loaders=False),
                ),
                # 7. Upload file: direct <input type="file"> and custom file-chooser button
                WorkflowStep(
                    id="upload_direct",
                    name="Upload Direct File Input",
                    action=ActionType.UPLOAD_FILE,
                    params={"file_path": "{input.direct_file}"},
                    target=TargetSpec(description="Direct file input", selectors=["#direct-file-input"]),
                    expected_result=ExpectedResult(
                        description="Direct upload reflected",
                        target=TargetSpec(description="Upload status", text="direct:sample_direct.txt"),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="upload_chooser",
                    name="Upload via Custom Chooser Button",
                    action=ActionType.UPLOAD_FILE,
                    params={"file_path": "{input.chooser_file}"},
                    target=TargetSpec(description="Custom upload button", selectors=["#custom-upload-btn"]),
                    expected_result=ExpectedResult(
                        description="Chooser upload reflected",
                        target=TargetSpec(description="Upload status", text="chooser:sample_chooser.txt"),
                        wait_for_loaders=False,
                    ),
                ),
                # 8. Navigate to subpage -> go_back -> open new tab -> switch_tab -> close_tab
                WorkflowStep(
                    id="go_subpage",
                    name="Open Subpage",
                    action=ActionType.CLICK,
                    target=TargetSpec(description="Subpage link", selectors=["#subpage-link"]),
                    expected_result=ExpectedResult(
                        description="Subpage loaded",
                        target=TargetSpec(description="Subpage heading", selectors=["#subpage-heading"]),
                        url_contains="/subpage",
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="back_to_main",
                    name="Go Back to Main",
                    action=ActionType.GO_BACK,
                    expected_result=ExpectedResult(
                        description="Back on main page",
                        target=TargetSpec(description="Main heading", selectors=["#main-heading"]),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="open_new_tab",
                    name="Open Subpage in New Tab",
                    action=ActionType.CLICK,
                    target=TargetSpec(description="New tab link", selectors=["#newtab-link"]),
                    expected_result=ExpectedResult(description="Tab opened", wait_for_loaders=False),
                ),
                WorkflowStep(
                    id="switch_to_new_tab",
                    name="Switch to New Tab",
                    action=ActionType.SWITCH_TAB,
                    params={"mode": "url_contains", "url_contains": "/subpage"},
                    expected_result=ExpectedResult(
                        description="Subpage visible in new tab",
                        target=TargetSpec(description="Subpage heading", selectors=["#subpage-heading"]),
                        wait_for_loaders=False,
                    ),
                ),
                WorkflowStep(
                    id="close_subpage_tab",
                    name="Close Subpage Tab",
                    action=ActionType.CLOSE_TAB,
                    params={"switch_to": "main"},
                    expected_result=ExpectedResult(
                        description="Back on main tab",
                        target=TargetSpec(description="Main heading", selectors=["#main-heading"]),
                        wait_for_loaders=False,
                    ),
                ),
            ],
        )
        (bot_dir / "workflow.v1.json").write_text(wf.model_dump_json(indent=2), encoding="utf-8")

        record = run_bot(
            "ui_primitives_bot",
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_path=env_path,
            checkpoint_db_path=tmp_path / "checkpoints.sqlite",
            runs_dir=tmp_path / "runs",
            headless_override=True,
        )

        assert record.status == RunStatus.COMPLETED, f"Run failed: {record.error}"
        assert record.variables.get("confirm_msg") == "Confirm export for EMP-42?"
        assert len(record.completed_step_ids) == len(wf.steps)
    finally:
        server.shutdown()
        server.server_close()


def test_inspector_captures_ag_grid_col_ids_cards_and_dialogs_without_secrets() -> None:
    from engine.inspector import capture_page_observation
    from playwright.sync_api import sync_playwright

    html = """<!doctype html>
    <html><body>
      <h2>Employee Notes</h2>
      <input id="secret-pwd" type="password" value="TOP_SECRET_123" />
      <div role="grid" id="emp-grid">
        <div role="row">
          <div role="columnheader" col-id="empId" aria-colindex="1">Employee ID</div>
          <div role="columnheader" col-id="status" aria-colindex="2">Status</div>
        </div>
        <div role="row">
          <div role="gridcell" col-id="empId">14ZOX2C1E</div>
          <div role="gridcell" col-id="status">Active</div>
        </div>
      </div>
      <div class="notes-list">
        <div class="note-card">Note 1</div>
        <div class="note-card">Note 2</div>
      </div>
      <div role="dialog" class="details-drawer">
        <h3>Note Details</h3>
        <textarea id="desc-box">PRIVATE_TEXTAREA_VAL</textarea>
      </div>
    </body></html>"""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html)
            obs = capture_page_observation(page, screen_name="notes_screen")
        finally:
            browser.close()

    dumped = json.dumps(obs)
    assert "TOP_SECRET_123" not in dumped
    assert "PRIVATE_TEXTAREA_VAL" not in dumped

    frame0 = obs["frames"][0]
    assert frame0["tables"] and frame0["tables"][0]["columns"][0]["col_id"] == "empId"
    assert any(d["heading"] == "Note Details" for d in frame0["dialogs_and_drawers"])
    assert any(c["item_selector"] == "div.note-card" and c["count"] == 2 for c in frame0["list_and_card_containers"])
    assert any(r["text"] == "Employee Notes" for r in frame0["readable_fields"])


"""Unit and end-to-end Playwright tests for the upgraded generic complex-website engine."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfReader

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = PROJECT_ROOT / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.export_utils import load_loop_manifest, verify_screenshot_pdf
from engine.runner import resume_run, run_bot
from engine.schemas import (
    ActionType,
    BotDefinition,
    ExpectedResult,
    RunStatus,
    TargetSpec,
    WorkflowDefinition,
    WorkflowStatus,
    WorkflowStep,
)
from engine.validator import validate_workflow


# ---------------------------------------------------------------------------
# Phase 1: Validation Tests
# ---------------------------------------------------------------------------


def _sample_bot(**overrides: Any) -> BotDefinition:
    base = {
        "bot_id": "complex_test_bot",
        "name": "Complex Test Bot",
        "website": "http://127.0.0.1:9999/",
        "allowed_domains": ["127.0.0.1"],
        "workflow_file": "workflow.v1.json",
        "account_profile": "demo_default",
        "default_inputs": {"output_root": r"C:\tmp\out"},
        "headless": True,
        "loader_selectors": ["#customBusyOverlay"],
        "forbidden_action_labels": ["Delete", "Save"],
    }
    base.update(overrides)
    return BotDefinition.model_validate(base)


def test_validator_checks_var_declaration_order_and_item_scope() -> None:
    bot = _sample_bot()

    # Using {var.note_body} before any step sets save_as="note_body" must fail validation
    bad_var_wf = WorkflowDefinition(
        bot_id=bot.bot_id,
        version="1.0.0",
        status=WorkflowStatus.READY,
        steps=[
            WorkflowStep(
                id="write_too_early",
                name="Write Too Early",
                action=ActionType.WRITE_FILE,
                params={
                    "output_root": "{input.output_root}",
                    "filename": "out.txt",
                    "content": "{var.note_body}",
                },
                expected_result=ExpectedResult(description="Saved"),
            )
        ],
    )
    res = validate_workflow(bot, bad_var_wf, require_ready=True)
    assert not res.valid
    assert any("undeclared variable" in e.lower() for e in res.errors)

    # Using {item.index} outside a for_each loop must fail validation
    bad_item_wf = WorkflowDefinition(
        bot_id=bot.bot_id,
        version="1.0.0",
        status=WorkflowStatus.READY,
        steps=[
            WorkflowStep(
                id="write_item_outside",
                name="Write Item Outside Loop",
                action=ActionType.WRITE_FILE,
                params={
                    "output_root": "{input.output_root}",
                    "filename": "item_{item.index}.txt",
                    "content": "hello",
                },
                expected_result=ExpectedResult(description="Saved"),
            )
        ],
    )
    res2 = validate_workflow(bot, bad_item_wf, require_ready=True)
    assert not res2.valid
    assert any("outside a for_each loop" in e.lower() for e in res2.errors)

    # Declaring save_as on step 1 and referencing {var.note_body} on step 2 must pass
    good_wf = WorkflowDefinition(
        bot_id=bot.bot_id,
        version="1.0.0",
        status=WorkflowStatus.READY,
        steps=[
            WorkflowStep(
                id="extract_body",
                name="Extract Body",
                action=ActionType.EXTRACT_TEXT,
                save_as="note_body",
                target=TargetSpec(
                    description="Body box",
                    selectors=["#body-box"],
                    search_all_frames=True,
                ),
                expected_result=ExpectedResult(description="Extracted"),
            ),
            WorkflowStep(
                id="write_body",
                name="Write Body",
                action=ActionType.WRITE_FILE,
                params={
                    "output_root": "{input.output_root}",
                    "filename": "out.txt",
                    "content": "{var.note_body}",
                },
                expected_result=ExpectedResult(description="Saved", file_saved=True),
            ),
        ],
    )
    res3 = validate_workflow(bot, good_wf, require_ready=True)
    assert res3.valid, res3.errors


# ---------------------------------------------------------------------------
# Phase 1: Synthetic Complex Enterprise Portal Server (Iframes, Shadow DOM, 2-Step Login)
# ---------------------------------------------------------------------------


_MAIN_PORTAL_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Complex Enterprise Portal</title>
<style>
  .hidden { display: none !important; }
  #customBusyOverlay { position: fixed; inset: 0; background: rgba(0,0,0,0.2); z-index: 9999; }
</style>
</head>
<body>
  <div id="customBusyOverlay" class="hidden">Loading...</div>

  <div id="login-step1">
    <h1>Enterprise Login</h1>
    <input id="login-user" name="USER" autocomplete="username" />
    <label><input id="remember-uid" type="checkbox" /> Remember user ID</label>
    <button id="next-btn" type="button">Next</button>
  </div>

  <div id="login-step2" class="hidden">
    <h1>Enter Password</h1>
    <input id="login-pass" type="password" autocomplete="current-password" />
    <button id="signin-btn" type="button">Sign In</button>
  </div>

  <div id="app-shell" class="hidden">
    <nav id="top-nav"><span>Workspace Home</span></nav>
    <div id="optional-banner">
      <button id="dismiss-banner-btn" type="button">Use this filter</button>
    </div>
    <!-- Hidden duplicate button to verify visible-first locator resolution -->
    <button class="open-frame-btn hidden" type="button">Open Workspace</button>
    <button class="open-frame-btn" type="button" onclick="showFrame()">Open Workspace</button>
    <a id="open-tab-link" href="/tab-detail" target="_blank">Open Detail Tab</a>

    <div id="danger-zone">
      <button id="delete-record-btn" type="button">Delete</button>
    </div>

    <iframe id="notes-iframe" src="/frame" style="width: 100%; height: 420px; border: 1px solid #ccc;" class="hidden"></iframe>
  </div>

<script>
  document.getElementById('next-btn').addEventListener('click', () => {
    document.getElementById('login-step1').classList.add('hidden');
    document.getElementById('login-step2').classList.remove('hidden');
  });
  document.getElementById('signin-btn').addEventListener('click', () => {
    const busy = document.getElementById('customBusyOverlay');
    busy.classList.remove('hidden');
    document.getElementById('login-step2').classList.add('hidden');
    setTimeout(() => {
      busy.classList.add('hidden');
      document.getElementById('app-shell').classList.remove('hidden');
    }, 150);
  });
  document.getElementById('dismiss-banner-btn').addEventListener('click', () => {
    document.getElementById('optional-banner').classList.add('hidden');
  });
  function showFrame() {
    document.getElementById('notes-iframe').classList.remove('hidden');
  }
</script>
</body>
</html>
"""

_IFRAME_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Embedded Frame</title></head>
<body>
  <h2>Employee Record Frame</h2>
  <label for="filter-select">Filter</label>
  <select id="filter-select">
    <option value="active">Active Only</option>
    <option value="all">All Employees</option>
  </select>

  <label><input id="include-archived" type="checkbox" /> Include Archived</label>

  <div id="created-on-field">03/20/2026</div>
  <x-shadow-textarea id="shadow-desc"></x-shadow-textarea>

<script>
  class XShadowTextarea extends HTMLElement {
    connectedCallback() {
      const root = this.attachShadow({ mode: 'open' });
      const ta = document.createElement('textarea');
      ta.id = 'inner-ta';
      ta.value = "Line 1: Verbatim Shadow DOM text — Café 100%!\\nLine 2: Exact preserved line.";
      root.appendChild(ta);
    }
  }
  customElements.define('x-shadow-textarea', XShadowTextarea);
</script>
</body>
</html>
"""

_TAB_DETAIL_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Detail Tab</title></head>
<body>
  <h1 id="tab-heading">Secondary Tab Detail</h1>
  <div id="tab-code">TAB-CODE-7742</div>
</body>
</html>
"""


class _ComplexPortalServer:
    def __init__(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/frame":
                    body = _IFRAME_HTML.encode("utf-8")
                elif self.path == "/tab-detail":
                    body = _TAB_DETAIL_HTML.encode("utf-8")
                else:
                    body = _MAIN_PORTAL_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_ComplexPortalServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


def _write_temp_bot(tmp_path: Path, bot_data: dict[str, Any], wf_data: dict[str, Any]) -> tuple[Path, Path]:
    bots_dir = tmp_path / "bots"
    bot_dir = bots_dir / bot_data["bot_id"]
    bot_dir.mkdir(parents=True)
    (bot_dir / "bot.json").write_text(json.dumps(bot_data, indent=2), encoding="utf-8")
    (bot_dir / bot_data["workflow_file"]).write_text(json.dumps(wf_data, indent=2), encoding="utf-8")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    (profiles_dir / "profiles.local.json").write_text(
        json.dumps(
            {
                "profiles": {
                    bot_data["account_profile"]: {
                        "profile_id": bot_data["account_profile"],
                        "description": "Test profile",
                        "portal_url_env": "TEST_PORTAL_URL",
                        "username_env": "TEST_USERNAME",
                        "password_env": "TEST_PASSWORD",
                        "allowed_bots": [bot_data["bot_id"]],
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return bots_dir, profiles_dir


def test_phase1_pure_json_workflow_on_complex_portal(tmp_path: Path) -> None:
    """Runs 100% pure JSON (zero adapters) across 2-step login, custom loader, iframe, Shadow DOM, tabs, and write_file."""
    out_root = tmp_path / "exports"
    runs_dir = tmp_path / "runs"
    ckpt_db = tmp_path / "checkpoints.sqlite"

    with _ComplexPortalServer() as srv:
        bot_data = {
            "bot_id": "complex_phase1_bot",
            "name": "Complex Phase 1 Pure JSON Bot",
            "website": f"{srv.base_url}/",
            "allowed_domains": ["127.0.0.1"],
            "workflow_file": "workflow.v1.json",
            "account_profile": "demo_default",
            "default_inputs": {"output_root": str(out_root)},
            "headless": True,
            "loader_selectors": ["#customBusyOverlay"],
            "forbidden_action_labels": ["Delete", "Save"],
            "timeouts": {"element_timeout_ms": 8000, "navigation_timeout_ms": 15000, "otp_timeout_ms": 15000},
        }
        wf_data = {
            "schema_version": "1.0",
            "bot_id": "complex_phase1_bot",
            "version": "1.0.0",
            "status": "ready",
            "required_inputs": ["output_root"],
            "steps": [
                {
                    "id": "open_portal",
                    "name": "Open Portal",
                    "action": "navigate",
                    "params": {"url": "{profile.portal_url}"},
                    "expected_result": {"description": "Login visible", "wait_for_loaders": True},
                },
                {
                    "id": "login_2step",
                    "name": "2-Step Login",
                    "action": "login",
                    "params": {"remember_me": "true"},
                    "skip_if_visible": {"description": "Workspace nav", "text": "Workspace Home"},
                    "expected_result": {
                        "description": "Workspace Home visible after loader clears",
                        "target": {"description": "Workspace nav", "text": "Workspace Home"},
                        "wait_for_loaders": True,
                    },
                },
                {
                    "id": "skip_already_logged_in",
                    "name": "Skip Second Login",
                    "action": "login",
                    "skip_if_visible": {"description": "Workspace nav", "text": "Workspace Home"},
                    "expected_result": {"description": "Skipped"},
                },
                {
                    "id": "dismiss_optional_banner",
                    "name": "Dismiss Optional Filter Banner",
                    "action": "click",
                    "only_if_visible": {"description": "Optional banner button", "selectors": ["#dismiss-banner-btn"]},
                    "target": {"description": "Optional banner button", "selectors": ["#dismiss-banner-btn"]},
                    "expected_result": {"description": "Banner dismissed"},
                },
                {
                    "id": "dismiss_nonexistent_optional",
                    "name": "Skip Non-Visible Optional Modal",
                    "action": "click",
                    "only_if_visible": {"description": "Missing modal", "selectors": ["#does-not-exist"]},
                    "target": {"description": "Missing modal", "selectors": ["#does-not-exist"]},
                    "expected_result": {"description": "Skipped cleanly"},
                },
                {
                    "id": "open_frame",
                    "name": "Click Visible Open Workspace Button",
                    "action": "click",
                    "target": {"description": "Visible open frame button", "selectors": [".open-frame-btn"]},
                    "expected_result": {
                        "description": "Iframe heading visible",
                        "target": {
                            "description": "Iframe heading",
                            "text": "Employee Record Frame",
                            "search_all_frames": True,
                        },
                    },
                },
                {
                    "id": "select_filter_in_iframe",
                    "name": "Select All Employees in Iframe",
                    "action": "select_option",
                    "params": {"label": "All Employees"},
                    "target": {
                        "description": "Filter select inside iframe",
                        "selectors": ["#filter-select"],
                        "search_all_frames": True,
                    },
                    "expected_result": {"description": "Filter selected"},
                },
                {
                    "id": "check_archived_in_iframe",
                    "name": "Check Include Archived",
                    "action": "check",
                    "params": {"checked": True},
                    "target": {
                        "description": "Archived checkbox",
                        "selectors": ["#include-archived"],
                        "search_all_frames": True,
                    },
                    "expected_result": {"description": "Checkbox checked"},
                },
                {
                    "id": "extract_date_in_iframe",
                    "name": "Extract and Parse Created On Date",
                    "action": "extract_text",
                    "save_as": "created_iso",
                    "params": {"strip": True, "date_parse_format": "%m/%d/%Y"},
                    "target": {
                        "description": "Created On date",
                        "selectors": ["#created-on-field"],
                        "search_all_frames": True,
                    },
                    "expected_result": {"description": "Date parsed"},
                },
                {
                    "id": "extract_shadow_textarea",
                    "name": "Extract Verbatim Shadow DOM Textarea",
                    "action": "extract_text",
                    "save_as": "shadow_body",
                    "target": {
                        "description": "Shadow DOM textarea",
                        "selectors": ["#shadow-desc"],
                        "search_all_frames": True,
                        "pierce_shadow": True,
                    },
                    "expected_result": {"description": "Shadow DOM extracted"},
                },
                {
                    "id": "open_secondary_tab",
                    "name": "Open Secondary Detail Tab",
                    "action": "click",
                    "target": {"description": "Open Detail Tab link", "selectors": ["#open-tab-link"]},
                    "expected_result": {"description": "Tab opened"},
                },
                {
                    "id": "switch_to_detail_tab",
                    "name": "Switch To Detail Tab",
                    "action": "switch_tab",
                    "params": {"mode": "latest"},
                    "expected_result": {
                        "description": "Detail tab heading visible",
                        "target": {"description": "Tab heading", "selectors": ["#tab-heading"]},
                    },
                },
                {
                    "id": "extract_tab_code",
                    "name": "Extract Code From Secondary Tab",
                    "action": "extract_text",
                    "save_as": "tab_code",
                    "params": {"strip": True},
                    "target": {"description": "Tab code", "selectors": ["#tab-code"]},
                    "expected_result": {"description": "Tab code extracted"},
                },
                {
                    "id": "write_verified_txt",
                    "name": "Write Combined Export File",
                    "action": "write_file",
                    "params": {
                        "output_root": "{input.output_root}",
                        "subfolder": "{var.tab_code}",
                        "filename": "note__{var.created_iso}.txt",
                        "content": "Date: {var.created_iso}\nCode: {var.tab_code}\n---\n{var.shadow_body}",
                    },
                    "expected_result": {"description": "Export saved", "file_saved": True},
                },
            ],
        }

        bots_dir, profiles_dir = _write_temp_bot(tmp_path, bot_data, wf_data)
        record = run_bot(
            "complex_phase1_bot",
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            runs_dir=runs_dir,
            checkpoint_db_path=ckpt_db,
            env_override={
                "TEST_PORTAL_URL": f"{srv.base_url}/",
                "TEST_USERNAME": "alice@example.com",
                "TEST_PASSWORD": "SuperSecretPassword!",
            },
            log=lambda _m: None,
        )

    assert record.status == RunStatus.COMPLETED, record.error
    assert record.variables["created_iso"] == "2026-03-20"
    assert record.variables["tab_code"] == "TAB-CODE-7742"
    assert "Verbatim Shadow DOM text — Café 100%!" in record.variables["shadow_body"]

    # Check skipped steps
    by_id = {s.step_id: s for s in record.step_history}
    assert by_id["skip_already_logged_in"].status.value == "skipped"
    assert by_id["dismiss_nonexistent_optional"].status.value == "skipped"
    assert by_id["dismiss_optional_banner"].status.value == "succeeded"

    # Check written file content & Windows-safe layout
    expected_file = out_root / "TAB-CODE-7742" / "note__2026-03-20.txt"
    assert expected_file.exists()
    content = expected_file.read_text(encoding="utf-8")
    assert "Date: 2026-03-20" in content
    assert "Line 2: Exact preserved line." in content


def test_phase1_forbidden_action_label_blocks_destructive_click(tmp_path: Path) -> None:
    """Read-only safety guardrail must block clicking any button matching forbidden_action_labels."""
    out_root = tmp_path / "exports"
    runs_dir = tmp_path / "runs"
    ckpt_db = tmp_path / "checkpoints.sqlite"

    with _ComplexPortalServer() as srv:
        bot_data = {
            "bot_id": "safety_guard_bot",
            "name": "Safety Guard Bot",
            "website": f"{srv.base_url}/",
            "allowed_domains": ["127.0.0.1"],
            "workflow_file": "workflow.v1.json",
            "account_profile": "demo_default",
            "default_inputs": {"output_root": str(out_root)},
            "headless": True,
            "forbidden_action_labels": ["Delete", "Save"],
            "timeouts": {"element_timeout_ms": 6000, "navigation_timeout_ms": 12000, "otp_timeout_ms": 12000},
        }
        wf_data = {
            "schema_version": "1.0",
            "bot_id": "safety_guard_bot",
            "version": "1.0.0",
            "status": "ready",
            "steps": [
                {
                    "id": "open_portal",
                    "name": "Open Portal",
                    "action": "navigate",
                    "params": {"url": "{profile.portal_url}"},
                    "expected_result": {"description": "Loaded"},
                },
                {
                    "id": "login_2step",
                    "name": "Login",
                    "action": "login",
                    "expected_result": {
                        "description": "Logged in",
                        "target": {"description": "Nav", "text": "Workspace Home"},
                        "wait_for_loaders": True,
                    },
                },
                {
                    "id": "try_delete",
                    "name": "Attempt Forbidden Delete",
                    "action": "click",
                    "target": {"description": "Delete button", "selectors": ["#delete-record-btn"]},
                    "expected_result": {"description": "Should never succeed"},
                },
            ],
        }
        bots_dir, profiles_dir = _write_temp_bot(tmp_path, bot_data, wf_data)
        record = run_bot(
            "safety_guard_bot",
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            runs_dir=runs_dir,
            checkpoint_db_path=ckpt_db,
            env_override={
                "TEST_PORTAL_URL": f"{srv.base_url}/",
                "TEST_USERNAME": "alice@example.com",
                "TEST_PASSWORD": "SuperSecretPassword!",
            },
            log=lambda _m: None,
        )

    assert record.status == RunStatus.FAILED
    assert record.error is not None
    assert "read-only safety guardrail" in record.error.lower()
    assert "delete" in record.error.lower()


# ---------------------------------------------------------------------------
# Phase 2: Paginated Complex Portal + Pure-JSON For-Each Loop, PDF/TXT & Resume
# ---------------------------------------------------------------------------


def _build_paginated_portal_html(items: list[dict[str, str]], *, fail_item_id: str | None = None) -> str:
    items_json = json.dumps(items)
    fail_json = json.dumps(fail_item_id)
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Paginated Records Portal</title>
<style>
  .hidden {{ display: none !important; }}
  .record-card {{ border: 1px solid #999; padding: 10px; margin: 6px 0; }}
  #details-drawer {{
    border: 2px solid #334; background: #fff; padding: 16px; width: 520px;
    max-height: 220px; overflow-y: auto;
  }}
</style>
</head>
<body>
  <div id="list-view">
    <h1>Employee Records</h1>
    <div id="records-container"></div>
    <div id="pager">
      <span id="page-label"></span>
      <button id="next-page" type="button">Next Page</button>
    </div>
  </div>

  <div id="details-drawer" class="hidden">
    <a id="drawer-back" href="#">Back</a>
    <h2 id="drawer-title">Details</h2>
    <div>Subject: <span id="drawer-subject"></span></div>
    <div>Created On: <span id="drawer-date"></span></div>
    <x-detail-body id="drawer-body"></x-detail-body>
    <div id="drawer-spacer" style="height: 360px; padding-top: 20px;">Scrollable footer verification area</div>
  </div>

<script>
  const ALL_ITEMS = {items_json};
  const FAIL_ID = {fail_json};
  const PAGE_SIZE = 3;
  let currentPage = 1;

  class XDetailBody extends HTMLElement {{
    constructor() {{
      super();
      this._root = this.attachShadow({{ mode: 'open' }});
      this._ta = document.createElement('textarea');
      this._ta.style.width = '460px';
      this._ta.style.height = '120px';
      this._root.appendChild(this._ta);
    }}
    set value(v) {{ this._ta.value = v; }}
    get value() {{ return this._ta.value; }}
  }}
  customElements.define('x-detail-body', XDetailBody);

  function renderPage() {{
    const cont = document.getElementById('records-container');
    cont.innerHTML = '';
    const totalPages = Math.max(1, Math.ceil(ALL_ITEMS.length / PAGE_SIZE));
    const slice = ALL_ITEMS.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE);
    slice.forEach((item) => {{
      const card = document.createElement('div');
      card.className = 'record-card';
      card.setAttribute('data-rec-id', item.id);
      const link = document.createElement('a');
      link.className = 'open-record';
      link.href = '#';
      link.textContent = item.subject + ' (' + item.date + ')';
      link.addEventListener('click', (ev) => {{
        ev.preventDefault();
        fetch('/opened/' + encodeURIComponent(item.id)).catch(() => {{}});
        if (FAIL_ID && item.id === FAIL_ID) {{
          // Simulate broken drawer that never opens for this item
          return;
        }}
        document.getElementById('list-view').classList.add('hidden');
        document.getElementById('details-drawer').classList.remove('hidden');
        document.getElementById('drawer-subject').textContent = item.subject;
        document.getElementById('drawer-date').textContent = item.date;
        document.getElementById('drawer-body').value = item.body;
      }});
      card.appendChild(link);
      cont.appendChild(card);
    }});
    document.getElementById('page-label').textContent = 'Page ' + currentPage + ' of ' + totalPages;
    document.getElementById('next-page').disabled = (currentPage >= totalPages);
  }}

  document.getElementById('drawer-back').addEventListener('click', (ev) => {{
    ev.preventDefault();
    document.getElementById('details-drawer').classList.add('hidden');
    document.getElementById('list-view').classList.remove('hidden');
  }});

  document.getElementById('next-page').addEventListener('click', () => {{
    currentPage += 1;
    renderPage();
  }});

  renderPage();
</script>
</body>
</html>
"""


class _PaginatedPortalServer:
    def __init__(self, items: list[dict[str, str]], *, fail_item_id: str | None = None) -> None:
        self.items = items
        self.fail_item_id = fail_item_id
        self.opened_ids: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/opened/"):
                    outer.opened_ids.append(self.path[len("/opened/") :])
                    self.send_response(204)
                    self.end_headers()
                    return
                body = _build_paginated_portal_html(
                    outer.items, fail_item_id=outer.fail_item_id
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_PaginatedPortalServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


def _make_phase2_workflow(bot_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "bot_id": bot_id,
        "version": "1.0.0",
        "status": "ready",
        "required_inputs": ["output_root"],
        "steps": [
            {
                "id": "open_list",
                "name": "Open Records List",
                "action": "navigate",
                "params": {"url": "{profile.portal_url}"},
                "expected_result": {
                    "description": "Records heading visible",
                    "target": {"description": "Heading", "text": "Employee Records"},
                },
            },
            {
                "id": "export_all_records",
                "name": "Loop All Paginated Records (PDF + TXT)",
                "action": "for_each",
                "loop": {
                    "item_selector": ".record-card",
                    "container_selector": "#records-container",
                    "click_selector": "a.open-record",
                    "key_attribute": "data-rec-id",
                    "pagination": {
                        "mode": "next_button",
                        "next_button": {"description": "Next page button", "selectors": ["#next-page"]},
                        "max_pages": 10,
                    },
                    "on_empty_status": "no_notes",
                    "continue_on_item_error": True,
                },
                "sub_steps": [
                    {
                        "id": "extract_subject",
                        "name": "Extract Subject",
                        "action": "extract_text",
                        "save_as": "rec_subject",
                        "params": {"strip": True},
                        "target": {"description": "Drawer subject", "selectors": ["#drawer-subject"]},
                        "expected_result": {"description": "Subject extracted", "wait_for_loaders": False},
                        "timeout_ms": 2000,
                    },
                    {
                        "id": "extract_date_iso",
                        "name": "Extract Date ISO",
                        "action": "extract_text",
                        "save_as": "rec_date_iso",
                        "params": {"strip": True, "date_parse_format": "%m/%d/%Y"},
                        "target": {"description": "Drawer date", "selectors": ["#drawer-date"]},
                        "expected_result": {"description": "Date parsed", "wait_for_loaders": False},
                        "timeout_ms": 2000,
                    },
                    {
                        "id": "extract_body",
                        "name": "Extract Shadow DOM Body",
                        "action": "extract_text",
                        "save_as": "rec_body",
                        "target": {
                            "description": "Shadow body",
                            "selectors": ["#drawer-body"],
                            "pierce_shadow": True,
                        },
                        "expected_result": {"description": "Body extracted", "wait_for_loaders": False},
                        "timeout_ms": 2000,
                    },
                    {
                        "id": "capture_drawer_pdf",
                        "name": "Capture Tall Drawer Screenshot PDF",
                        "action": "capture_pdf",
                        "params": {
                            "output_root": "{input.output_root}",
                            "subfolder": "EMP001",
                            "filename": "{item.safe_key}__{var.rec_date_iso}.pdf",
                            "caption_lines": [
                                "Record: {item.key} | Subject: {var.rec_subject}",
                                "Created On: {var.rec_date_iso}",
                            ],
                            "max_scroll_pages": 4,
                        },
                        "target": {"description": "Details drawer", "selectors": ["#details-drawer"]},
                        "expected_result": {
                            "description": "Verified PDF saved",
                            "file_saved": True,
                            "wait_for_loaders": False,
                        },
                        "timeout_ms": 10000,
                    },
                    {
                        "id": "write_record_txt",
                        "name": "Write Verbatim TXT",
                        "action": "write_file",
                        "params": {
                            "output_root": "{input.output_root}",
                            "subfolder": "EMP001",
                            "filename": "{item.safe_key}__{var.rec_date_iso}.txt",
                            "content": "Subject: {var.rec_subject}\nDate: {var.rec_date_iso}\n---\n{var.rec_body}",
                        },
                        "expected_result": {
                            "description": "Verified TXT saved",
                            "file_saved": True,
                            "wait_for_loaders": False,
                        },
                        "timeout_ms": 5000,
                    },
                    {
                        "id": "click_back",
                        "name": "Close Drawer via Back",
                        "action": "click",
                        "target": {"description": "Drawer Back link", "selectors": ["#drawer-back"]},
                        "expected_result": {
                            "description": "List view restored",
                            "target": {"description": "Records heading", "text": "Employee Records"},
                            "wait_for_loaders": False,
                        },
                        "timeout_ms": 5000,
                    },
                ],
                "expected_result": {"description": "All items exported", "wait_for_loaders": False},
                "timeout_ms": 60000,
            },
        ],
    }


def test_phase2_paginated_for_each_pdf_txt_and_checkpoint_resume(tmp_path: Path) -> None:
    """Proves pure-JSON paginated loop, multi-page screenshot PDFs, verbatim TXT, partial failure, and checkpoint resume."""
    items = [
        {"id": f"rec-{i}", "subject": f"Policy Note {i}", "date": f"04/0{i}/2026", "body": f"Verbatim body for record {i} — line 1\nLine 2 end."}
        for i in range(1, 6)
    ]
    out_root = tmp_path / "exports"
    runs_dir = tmp_path / "runs"
    ckpt_db = tmp_path / "checkpoints.sqlite"

    with _PaginatedPortalServer(items, fail_item_id="rec-3") as srv:
        bot_data = {
            "bot_id": "paginated_pure_json_bot",
            "name": "Paginated Pure JSON Bot",
            "website": f"{srv.base_url}/",
            "allowed_domains": ["127.0.0.1"],
            "workflow_file": "workflow.v1.json",
            "account_profile": "phase2_prof",
            "default_inputs": {"output_root": str(out_root)},
            "headless": True,
            "timeouts": {"element_timeout_ms": 5000, "navigation_timeout_ms": 10000, "otp_timeout_ms": 10000},
        }
        wf_data = _make_phase2_workflow("paginated_pure_json_bot")
        bots_dir, profiles_dir = _write_temp_bot(tmp_path, bot_data, wf_data)

        env_ov = {
            "TEST_PORTAL_URL": f"{srv.base_url}/",
            "TEST_USERNAME": "u",
            "TEST_PASSWORD": "p",
        }

        # Run 1: rec-3 fails to open drawer -> RunStatus.PARTIAL with 4/5 completed
        rec1 = run_bot(
            "paginated_pure_json_bot",
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            runs_dir=runs_dir,
            checkpoint_db_path=ckpt_db,
            env_override=env_ov,
            log=lambda _m: None,
        )
        assert rec1.status == RunStatus.PARTIAL
        assert rec1.artifacts["items_discovered"] == "5"
        assert rec1.artifacts["items_completed"] == "4"
        assert rec1.artifacts["items_failed"] == "1"

        manifest_path = Path(rec1.artifacts["manifest_path"])
        manifest1 = load_loop_manifest(manifest_path)
        assert manifest1 is not None
        assert manifest1.find_item("rec-3").status == "failed"  # type: ignore[union-attr]

        # Verify PDF & TXT for rec-1 (multi-page scrolled drawer PDF!)
        pdf1 = out_root / "EMP001" / "rec-1__2026-04-01.pdf"
        txt1 = out_root / "EMP001" / "rec-1__2026-04-01.txt"
        assert pdf1.exists() and txt1.exists()
        pages1 = verify_screenshot_pdf(pdf1, min_pages=2)
        assert pages1 >= 2
        assert "Verbatim body for record 1" in txt1.read_text(encoding="utf-8")

        # Run 2: clear fault and resume -> already-completed items must NOT be reopened; rec-3 repaired!
        srv.fail_item_id = None
        srv.opened_ids.clear()
        rec2 = resume_run(
            rec1.run_id,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            runs_dir=runs_dir,
            checkpoint_db_path=ckpt_db,
            env_override=env_ov,
            log=lambda _m: None,
        )
        assert rec2.status == RunStatus.COMPLETED, rec2.error
        assert rec2.artifacts["items_completed"] == "5"
        assert rec2.artifacts["items_failed"] == "0"
        # Only rec-3 was opened during resume!
        assert srv.opened_ids == ["rec-3"]

        pdf3 = out_root / "EMP001" / "rec-3__2026-04-03.pdf"
        txt3 = out_root / "EMP001" / "rec-3__2026-04-03.txt"
        assert pdf3.exists() and txt3.exists()
        assert verify_screenshot_pdf(pdf3, min_pages=2) >= 2
        assert "Verbatim body for record 3" in txt3.read_text(encoding="utf-8")


def test_phase2_for_each_empty_list_returns_no_notes(tmp_path: Path) -> None:
    """An empty list with on_empty_status='no_notes' cleanly finishes as RunStatus.NO_NOTES."""
    out_root = tmp_path / "exports"
    runs_dir = tmp_path / "runs"
    ckpt_db = tmp_path / "checkpoints.sqlite"

    with _PaginatedPortalServer([]) as srv:
        bot_data = {
            "bot_id": "empty_list_bot",
            "name": "Empty List Bot",
            "website": f"{srv.base_url}/",
            "allowed_domains": ["127.0.0.1"],
            "workflow_file": "workflow.v1.json",
            "account_profile": "phase2_empty_prof",
            "default_inputs": {"output_root": str(out_root)},
            "headless": True,
            "timeouts": {"element_timeout_ms": 5000, "navigation_timeout_ms": 10000, "otp_timeout_ms": 10000},
        }
        wf_data = _make_phase2_workflow("empty_list_bot")
        bots_dir, profiles_dir = _write_temp_bot(tmp_path, bot_data, wf_data)

        record = run_bot(
            "empty_list_bot",
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            runs_dir=runs_dir,
            checkpoint_db_path=ckpt_db,
            env_override={
                "TEST_PORTAL_URL": f"{srv.base_url}/",
                "TEST_USERNAME": "u",
                "TEST_PASSWORD": "p",
            },
            log=lambda _m: None,
        )
    assert record.status == RunStatus.NO_NOTES
    assert record.artifacts["items_discovered"] == "0"


# ---------------------------------------------------------------------------
# Phase 3: Live DOM Inspector (Iframes, Shadow DOM, Secret Redaction)
# ---------------------------------------------------------------------------


def test_phase3_inspector_captures_iframes_shadow_dom_and_redacts_secrets(tmp_path: Path) -> None:
    """Inspector must capture iframe + Shadow DOM controls and NEVER leak secret input values or query tokens."""
    from playwright.sync_api import sync_playwright
    from engine.inspector import save_observation_bundle

    instr_root = tmp_path / "instructions"
    secret_pw = "UltraSecretPass_998877!"
    secret_user = "hidden.user@corp.example"
    secret_token = "SECRET_QUERY_TOKEN_XYZ"

    with _ComplexPortalServer() as srv:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            page.goto(f"{srv.base_url}/?token={secret_token}", wait_until="domcontentloaded")

            # Type sensitive credentials into inputs, then capture login screen
            page.fill("#login-user", secret_user)
            json_login, png_login = save_observation_bundle(
                "inspected_bot", "login_step1", page, instructions_root=instr_root
            )
            assert png_login is not None and png_login.exists()

            # Complete 2-step login & open iframe containing Shadow DOM
            page.click("#next-btn")
            page.fill("#login-pass", secret_pw)
            page.click("#signin-btn")
            page.get_by_text("Workspace Home").wait_for(state="visible", timeout=5000)
            page.locator(".open-frame-btn:visible").click()
            page.frame_locator("#notes-iframe").get_by_text("Employee Record Frame").wait_for(
                state="visible", timeout=5000
            )

            json_ws, png_ws = save_observation_bundle(
                "inspected_bot", "workspace_iframe", page, instructions_root=instr_root
            )
            browser.close()

    login_raw = json_login.read_text(encoding="utf-8")
    assert secret_user not in login_raw
    assert secret_pw not in login_raw
    assert secret_token not in login_raw

    ws_raw = json_ws.read_text(encoding="utf-8")
    assert secret_pw not in ws_raw
    assert secret_token not in ws_raw

    ws_data = json.loads(ws_raw)
    assert ws_data["has_iframes"] is True
    assert ws_data["frame_count"] >= 2

    # Verify Shadow DOM host + inner textarea detected inside the child iframe
    all_shadow_hosts = [h["tag"] for f in ws_data["frames"] for h in f.get("shadow_hosts", [])]
    assert "x-shadow-textarea" in all_shadow_hosts
    shadow_elements = [
        el
        for f in ws_data["frames"]
        for el in f.get("interactive_elements", [])
        if el.get("in_shadow_dom")
    ]
    assert any(el.get("tag") == "textarea" for el in shadow_elements)

    # Verify custom loader detected
    all_loaders = [l for f in ws_data["frames"] for l in f.get("detected_loaders", [])]
    assert any("customBusyOverlay" in l for l in all_loaders)

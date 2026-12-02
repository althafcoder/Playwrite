"""Focused unit and local mock-ADP Playwright acceptance tests for adp_employee_notes_single."""

from __future__ import annotations

import functools
import http.server
import json
import socketserver
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pypdf import PdfReader

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = PROJECT_ROOT / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.adp_notes import (
    build_adp_note_paths,
    build_note_txt,
    build_screenshot_pdf,
    load_adp_manifest,
    parse_adp_created_on,
    verify_note_txt,
    verify_screenshot_pdf,
)
from engine.profiles import load_profiles
from engine.runner import resume_run, run_bot
from engine.schemas import BotDefinition, RunStatus, TimeoutSettings, WorkflowDefinition, WorkflowStatus
from engine.validator import list_bots, load_bot, load_workflow, validate_workflow


# ---------------------------------------------------------------------------
# 1. Unit Tests: Date Parsing, Naming, PDF/DOCX Verification, & Validation
# ---------------------------------------------------------------------------


def test_parse_adp_created_on_strict_mm_dd_yyyy():
    iso, raw = parse_adp_created_on("03/20/2026")
    assert iso == "2026-03-20"
    assert raw == "03/20/2026"

    iso2, _ = parse_adp_created_on("3/5/2026")
    assert iso2 == "2026-03-05"

    for bad in ("", "   ", None, "2026-03-20", "20/03/2026", "02/30/2026", "March 20, 2026"):
        with pytest.raises(ValueError):
            parse_adp_created_on(bad)


def test_output_naming_rules_collisions_and_windows_safety(tmp_path: Path):
    pdf1, txt1 = build_adp_note_paths(
        tmp_path, "14ZOX2C1E", "Early out", "2026-03-20", "portal:n1"
    )
    assert pdf1.parent.name == "14ZOX2C1E"
    assert pdf1.name == "Early_out__2026-03-20.pdf"
    assert txt1.name == "Early_out__2026-03-20.txt"
    assert pdf1.stem == txt1.stem

    # Collision suffix: same subject/date, different note identities -> distinct matching pairs
    pdf_a, txt_a = build_adp_note_paths(
        tmp_path, "14ZOX2C1E", "Early out", "2026-03-20", "portal:n1", force_collision_suffix=True
    )
    pdf_b, txt_b = build_adp_note_paths(
        tmp_path, "14ZOX2C1E", "Early out", "2026-03-20", "portal:n2", force_collision_suffix=True
    )
    assert pdf_a.stem == txt_a.stem
    assert pdf_b.stem == txt_b.stem
    assert pdf_a.stem != pdf_b.stem

    # Windows reserved name & invalid characters
    pdf_res, txt_res = build_adp_note_paths(
        tmp_path, "14ZOX2C1E", "CON", "2026-03-20", "portal:n3"
    )
    assert pdf_res.stem == txt_res.stem
    assert pdf_res.resolve().relative_to(tmp_path.resolve())

    # Very long subject stays within practical Windows MAX_PATH
    long_subj = "Extremely Long Subject " * 20
    pdf_long, txt_long = build_adp_note_paths(
        tmp_path, "14ZOX2C1E", long_subj, "2026-03-20", "portal:n4", max_path_len=240
    )
    assert len(str(txt_long)) <= 245
    assert pdf_long.stem == txt_long.stem


def test_screenshot_pdf_rejects_renamed_png_and_verifies_real_pdf(tmp_path: Path):
    img_path = tmp_path / "panel.png"
    Image.new("RGB", (400, 300), color=(230, 240, 250)).save(str(img_path), format="PNG")

    # Renaming a PNG to .pdf must fail verification
    fake_pdf = tmp_path / "fake.pdf"
    fake_pdf.write_bytes(img_path.read_bytes())
    with pytest.raises(RuntimeError, match="not a valid PDF"):
        verify_screenshot_pdf(fake_pdf)

    # Real multi-page screenshot PDF must pass verification
    real_pdf = tmp_path / "real.pdf"
    size, pages = build_screenshot_pdf(
        [img_path, img_path],
        real_pdf,
        subject_raw="Early out",
        created_on_raw="03/20/2026",
        employee_search_id="14ZOX2C1E",
        employee_name="Taylor Morgan",
        position_id="POS-88219",
        temp_dir=tmp_path / "tmp",
    )
    assert size > 0
    assert pages == 2
    reader = PdfReader(str(real_pdf))
    assert len(reader.pages) == 2


def test_note_txt_preserves_multiline_unicode_and_confirmed_blank(tmp_path: Path):
    long_text = (
        "Line 1: Employee requested early departure — approved.\n"
        "Line 2: Café meeting rescheduled; 100% verbatim punctuation! \"Quotes\" & symbols.\n\n"
        + "\n".join(f"Detail line {i}: verbatim content preserved." for i in range(3, 45))
        + "\nFINAL_END_MARKER_998877"
    )
    txt_path = tmp_path / "long_note.txt"
    build_note_txt(
        txt_path,
        employee_search_id="14ZOX2C1E",
        employee_name="Taylor Morgan",
        position_id="POS-88219",
        subject_raw="Policy Review",
        created_on_raw="04/05/2026",
        created_on_iso="2026-04-05",
        created_by="HR Admin",
        note_identity="portal:long1",
        description_text=long_text,
        description_status="extracted",
        temp_dir=tmp_path / "tmp",
    )
    verify_note_txt(
        txt_path,
        expected_subject="Policy Review",
        expected_description=long_text,
        description_status="extracted",
    )
    full_txt = txt_path.read_text(encoding="utf-8")
    assert "FINAL_END_MARKER_998877" in full_txt
    assert "Café meeting rescheduled" in full_txt

    # Confirmed blank description
    blank_path = tmp_path / "blank_note.txt"
    build_note_txt(
        blank_path,
        employee_search_id="14ZOX2C1E",
        employee_name="Taylor Morgan",
        position_id="POS-88219",
        subject_raw="Blank Note",
        created_on_raw="04/10/2026",
        created_on_iso="2026-04-10",
        created_by="HR Admin",
        note_identity="portal:blank1",
        description_text="",
        description_status="confirmed_blank",
        temp_dir=tmp_path / "tmp",
    )
    verify_note_txt(
        blank_path,
        expected_subject="Blank Note",
        expected_description="",
        description_status="confirmed_blank",
    )


def test_adp_bot_registered_and_draft_validation_blocks_unverified_run():
    bot_ids = [b.bot_id for b in list_bots()]
    assert "adp_employee_notes_single" in bot_ids
    assert "iq_acord" in bot_ids

    bot = load_bot("adp_employee_notes_single")
    assert bot.default_inputs["employee_search_identifier"] == "14ZOX2C1E"
    assert bot.default_inputs["people_filter"] == "all employees"
    assert bot.default_inputs["display_results"] == "By Position"
    assert bot.account_profile == "adp_employee_notes"
    assert bot.headless is False
    assert bot.persist_session is True

    profiles = load_profiles()
    assert "adp_employee_notes" in profiles
    assert profiles["adp_employee_notes"].username_env == "ADP_USERNAME"
    assert profiles["adp_employee_notes"].password_env == "ADP_PASSWORD"

    # Promoted workflow.v1.json must be valid and ready
    workflow, _ = load_workflow(bot)
    assert workflow.status.value == "ready"
    ready_res = validate_workflow(bot, workflow, require_ready=True)
    assert ready_res.valid

    # Unresolved / draft workflow must still fail normal ready validation
    unverified_wf = workflow.model_copy(deep=True)
    unverified_wf.status = WorkflowStatus.DRAFT
    unverified_wf.steps[1].target.unresolved = True  # type: ignore[union-attr]
    res = validate_workflow(bot, unverified_wf, require_ready=True)
    assert not res.valid
    assert any("draft" in e.lower() for e in res.errors)
    assert any("unresolved" in e.lower() for e in res.errors)

    # Unsupported adapter must also fail pre-execution validation
    bad_wf = workflow.model_copy(deep=True)
    bad_wf.steps[1].adapter = "nonexistent_adp_adapter"
    bad_res = validate_workflow(bot, bad_wf, require_ready=False)
    assert not bad_res.valid
    assert any("unknown adapter" in e.lower() for e in bad_res.errors)


# ---------------------------------------------------------------------------
# 2. Local Mock ADP Workforce Now Portal + Live Playwright E2E Tests
# ---------------------------------------------------------------------------


def _build_mock_adp_html(scenario: dict[str, Any]) -> str:
    scenario_json = json.dumps(scenario)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Mock ADP Workforce Now</title>
<style>
  body {{ font-family: Arial, sans-serif; margin: 16px; }}
  .hidden {{ display: none !important; }}
  nav {{ background: #1c2d4a; color: white; padding: 10px; display: flex; gap: 16px; }}
  nav button {{ background: transparent; color: white; border: 1px solid #fff; padding: 4px 10px; cursor: pointer; }}
  .dialog {{ border: 2px solid #333; padding: 14px; background: #fff; margin: 12px 0; max-width: 560px; }}
  .card {{ border: 1px solid #99b; padding: 10px; background: #f4f7fb; margin: 10px 0; }}
  table {{ border-collapse: collapse; width: 100%; margin-top: 10px; }}
  th, td {{ border: 1px solid #ccc; padding: 6px 8px; text-align: left; }}
  .details-panel {{ border: 2px solid #2a5; padding: 14px; background: #fff; margin-top: 12px; width: 520px; }}
  textarea#details-desc {{ width: 480px; height: 90px; overflow-y: auto; font-family: monospace; font-size: 13px; }}
  .ssn-box {{ position: fixed; right: 10px; bottom: 10px; background: #fee; padding: 6px; font-size: 11px; }}
</style>
</head>
<body>
<div class="ssn-box" data-testid="unrelated-ssn">Unrelated Background List / SSN: 000-00-0000</div>

<!-- Step 1: Login (two-step username -> Next -> password) -->
<section id="login-step1">
  <h1>ADP Sign In</h1>
  <label for="login-form_username">User ID</label>
  <input id="login-form_username" name="USER" type="text" />
  <button id="next-btn" type="button">Next</button>
</section>

<section id="login-step2" class="hidden">
  <h1>ADP Password</h1>
  <label for="login-password">Password</label>
  <input id="login-password" name="PASSWORD" type="password" />
  <button id="signin-btn" type="button">Sign In</button>
</section>

<!-- Step 2: Optional Manual MFA/OTP -->
<section id="otp-section" class="hidden">
  <h2>Verification Code Required</h2>
  <input id="otp-input" type="text" placeholder="Enter OTP" />
  <button id="otp-verify-btn" type="button">Verify</button>
</section>

<!-- Step 3: Authenticated Main App -->
<div id="app-shell" class="hidden">
  <nav role="navigation">
    <button id="nav-people-btn" type="button">People</button>
    <input id="global-search" type="search" placeholder="Search for anything" />
  </nav>
  <div id="people-menu" class="hidden" style="border:1px solid #888; padding:8px; width:240px;">
    <strong>Personal Information</strong><br />
    <a href="#employee-notes" id="employee-notes-link">Employee Notes</a>
  </div>

  <main id="employee-notes-page" class="hidden">
    <h2>Employee Notes</h2>
    <div style="margin-bottom:10px;">
      <label for="people-filter-select">Select a filter to search for people</label>
      <select id="people-filter-select">
        <option value="active">active employees</option>
        <option value="all">all employees</option>
      </select>
      <button id="search-people-btn" type="button">Search for people</button>
      <button id="forbidden-add-note" type="button" onclick="window.__forbiddenClicks.push('Add note')">Add note</button>
    </div>

    <!-- Search for People Dialog -->
    <div id="people-dialog" role="dialog" aria-label="Search for People" class="dialog hidden">
      <h3>Search for People</h3>
      <div>
        <span>Display Results:</span>
        <label><input type="radio" name="display_results" value="By Name" checked /> By Name</label>
        <label><input type="radio" name="display_results" value="By Position" /> By Position</label>
      </div>
      <div style="margin-top:8px;">
        <label for="dialog-search-input">Search by name</label>
        <input id="dialog-search-input" type="text" value="STALE_QUERY" />
        <button id="dialog-search-btn" type="button">Search</button>
      </div>
      <div id="dialog-results" data-testid="people-search-results" data-query="" style="margin-top:8px;"></div>
      <div style="margin-top:8px;">
        <button id="use-filter-btn" type="button" class="hidden">Use this filter</button>
      </div>
    </div>

    <!-- Selected Employee Card -->
    <div id="selected-employee-card" data-testid="selected-employee-card" class="card hidden">
      <div data-testid="selected-employee-name" id="card-emp-name"></div>
      <div data-testid="selected-position-id" id="card-pos-id"></div>
    </div>

    <!-- Unrelated Notes List Search (must NOT be used for employee search) -->
    <div id="notes-section" class="hidden">
      <input id="notes-list-search" type="search" placeholder="Search notes" />
      <table data-testid="employee-notes-table" id="notes-table">
        <thead>
          <tr>
            <th>Subject</th>
            <th>Description</th>
            <th>Created On</th>
            <th>Created By</th>
          </tr>
        </thead>
        <tbody id="notes-tbody"></tbody>
      </table>
      <div id="pagination-bar" style="margin-top:8px;">
        <button id="prev-page-btn" type="button">Previous</button>
        <span id="page-indicator">Page 1</span>
        <button id="next-page-btn" type="button">Next</button>
      </div>
    </div>

    <!-- Details Side Panel wrapped in a full-width backdrop + tall spacer to verify tight clipping -->
    <div id="drawer-backdrop" class="hidden" style="width: 1380px; height: 2200px; background: rgba(0,0,0,0.45); padding-left: 520px; padding-top: 20px;">
      <aside id="details-panel" data-testid="note-details-panel" aria-label="Details" class="details-panel">
        <div style="margin-bottom:6px;"><a href="#" id="details-back-btn">← Back</a></div>
        <h3>Details</h3>
        <div id="details-emp-context" style="font-weight:bold; margin-bottom:6px;"></div>
        <div>
          <label for="details-subject">Subject</label><br />
          <input id="details-subject" data-testid="details-subject" type="text" readonly />
        </div>
        <div style="margin-top:8px;">
          <label for="details-desc">Description</label><br />
          <textarea id="details-desc" data-testid="details-description" readonly></textarea>
        </div>
        <div style="margin-top:10px; display:flex; gap:8px;">
          <button id="forbidden-save" type="button" onclick="window.__forbiddenClicks.push('Save')">Save</button>
          <button id="forbidden-save-add" type="button" onclick="window.__forbiddenClicks.push('Save and add another')">Save and add another</button>
          <button id="forbidden-cancel" type="button">Cancel</button>
          <button id="forbidden-delete" type="button" onclick="window.__forbiddenClicks.push('Delete')">Delete</button>
        </div>
      </aside>
    </div>
  </main>
</div>

<script>
const SCENARIO = {scenario_json};
window.__forbiddenClicks = [];
let currentPage = 1;
let selectedEmp = null;
let openedCount = 0;

document.getElementById('next-btn').addEventListener('click', () => {{
  document.getElementById('login-step1').classList.add('hidden');
  document.getElementById('login-step2').classList.remove('hidden');
}});

document.getElementById('signin-btn').addEventListener('click', () => {{
  document.getElementById('login-step2').classList.add('hidden');
  if (SCENARIO.require_otp) {{
    document.getElementById('otp-section').classList.remove('hidden');
  }} else {{
    document.getElementById('app-shell').classList.remove('hidden');
  }}
}});

document.getElementById('otp-verify-btn').addEventListener('click', () => {{
  document.getElementById('otp-section').classList.add('hidden');
  document.getElementById('app-shell').classList.remove('hidden');
}});

document.getElementById('nav-people-btn').addEventListener('click', () => {{
  document.getElementById('people-menu').classList.toggle('hidden');
}});

document.getElementById('employee-notes-link').addEventListener('click', (e) => {{
  e.preventDefault();
  document.getElementById('people-menu').classList.add('hidden');
  document.getElementById('employee-notes-page').classList.remove('hidden');
}});

document.getElementById('search-people-btn').addEventListener('click', () => {{
  document.getElementById('people-dialog').classList.remove('hidden');
}});

document.getElementById('dialog-search-btn').addEventListener('click', () => {{
  const query = document.getElementById('dialog-search-input').value.trim();
  const mode = document.querySelector('input[name="display_results"]:checked').value;
  const resultsEl = document.getElementById('dialog-results');
  resultsEl.innerHTML = '';
  resultsEl.setAttribute('data-query', query);

  if (mode !== 'By Position') {{
    resultsEl.textContent = 'Wrong display mode';
    return;
  }}

  const matches = SCENARIO.employees[query] || [];
  if (matches.length === 0) {{
    resultsEl.textContent = 'No records found';
    return;
  }}

  matches.forEach((emp) => {{
    const a = document.createElement('a');
    a.href = '#';
    a.setAttribute('data-testid', 'employee-result-link');
    a.setAttribute('data-position-id', emp.position_id || '');
    a.textContent = emp.name;
    a.style.display = 'block';
    a.addEventListener('click', (ev) => {{
      ev.preventDefault();
      selectedEmp = emp;
      if (SCENARIO.require_use_filter) {{
        document.getElementById('use-filter-btn').classList.remove('hidden');
      }} else {{
        applySelectedEmployee(emp);
      }}
    }});
    resultsEl.appendChild(a);
  }});
}});

document.getElementById('use-filter-btn').addEventListener('click', () => {{
  if (selectedEmp) {{
    applySelectedEmployee(selectedEmp);
  }}
}});

function applySelectedEmployee(emp) {{
  document.getElementById('people-dialog').classList.add('hidden');
  document.getElementById('selected-employee-card').classList.remove('hidden');
  document.getElementById('card-emp-name').textContent = emp.name;
  document.getElementById('card-pos-id').textContent = emp.position_id ? ('Position ID: ' + emp.position_id) : '';
  document.getElementById('notes-section').classList.remove('hidden');
  currentPage = 1;
  renderNotesPage();
}}

function renderNotesPage() {{
  const tbody = document.getElementById('notes-tbody');
  tbody.innerHTML = '';
  const notes = (selectedEmp && selectedEmp.notes) ? selectedEmp.notes : [];
  const pageSize = SCENARIO.page_size || 3;
  const totalPages = Math.max(1, Math.ceil(notes.length / pageSize));
  const start = (currentPage - 1) * pageSize;
  const slice = notes.slice(start, start + pageSize);

  if (slice.length === 0) {{
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 4;
    td.textContent = 'No notes found.';
    tr.appendChild(td);
    tbody.appendChild(tr);
  }} else {{
    slice.forEach((note) => {{
      const tr = document.createElement('tr');
      if (note.id) tr.setAttribute('data-note-id', note.id);

      const tdSubj = document.createElement('td');
      tdSubj.textContent = note.subject;

      const tdDesc = document.createElement('td');
      const link = document.createElement('a');
      link.href = '#';
      link.textContent = note.preview || (note.description.slice(0, 24) + (note.description.length > 24 ? '...' : ''));
      link.addEventListener('click', (ev) => {{
        ev.preventDefault();
        openNoteDetails(note);
      }});
      tdDesc.appendChild(link);

      const tdDate = document.createElement('td');
      tdDate.textContent = note.created_on;

      const tdBy = document.createElement('td');
      tdBy.textContent = note.created_by || '';

      tr.appendChild(tdSubj);
      tr.appendChild(tdDesc);
      tr.appendChild(tdDate);
      tr.appendChild(tdBy);
      tbody.appendChild(tr);
    }});
  }}

  document.getElementById('page-indicator').textContent = 'Page ' + currentPage + ' of ' + totalPages;
  document.getElementById('prev-page-btn').disabled = (currentPage <= 1);
  document.getElementById('next-page-btn').disabled = (currentPage >= totalPages);
}}

function openNoteDetails(note) {{
  openedCount += 1;
  if (SCENARIO.expire_session_on_open && openedCount === SCENARIO.expire_session_on_open) {{
    document.getElementById('app-shell').classList.add('hidden');
    document.getElementById('login-step1').classList.remove('hidden');
    return;
  }}
  document.getElementById('notes-section').classList.add('hidden');
  document.getElementById('drawer-backdrop').classList.remove('hidden');
  document.getElementById('details-emp-context').textContent = selectedEmp.name + ' (' + (selectedEmp.position_id || '') + ')';
  document.getElementById('details-subject').value = note.panel_subject !== undefined ? note.panel_subject : note.subject;
  document.getElementById('details-desc').value = note.description;
}}

document.getElementById('details-back-btn').addEventListener('click', (ev) => {{
  ev.preventDefault();
  document.getElementById('drawer-backdrop').classList.add('hidden');
  document.getElementById('notes-section').classList.remove('hidden');
}});

document.getElementById('prev-page-btn').addEventListener('click', () => {{
  if (currentPage > 1) {{
    currentPage -= 1;
    renderNotesPage();
  }}
}});

document.getElementById('next-page-btn').addEventListener('click', () => {{
  currentPage += 1;
  renderNotesPage();
}});
</script>
</body>
</html>
"""


class _MockAdpServer:
    def __init__(self, scenario: dict[str, Any]) -> None:
        html_bytes = _build_mock_adp_html(scenario).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)

            def log_message(self, format, *args):  # noqa: A002
                return

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MockAdpServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _setup_test_bot_and_profile(tmp_path: Path, mock_url: str, output_root: Path) -> tuple[Path, Path]:
    """Create an isolated temp bot + ready workflow pointing at the local mock ADP server."""
    bots_dir = tmp_path / "bots"
    bot_dir = bots_dir / "adp_employee_notes_single"
    bot_dir.mkdir(parents=True, exist_ok=True)

    bot_cfg = BotDefinition(
        bot_id="adp_employee_notes_single",
        name="Mock ADP Test Bot",
        website=mock_url,
        allowed_domains=["127.0.0.1", "localhost"],
        workflow_file="workflow.v1.json",
        account_profile="adp_employee_notes",
        default_inputs={
            "employee_search_identifier": "14ZOX2C1E",
            "people_filter": "all employees",
            "display_results": "By Position",
            "output_root": str(output_root),
        },
        timeouts=TimeoutSettings(
            element_timeout_ms=8000,
            navigation_timeout_ms=15000,
            otp_timeout_ms=15000,
        ),
        headless=True,
    )
    (bot_dir / "bot.json").write_text(bot_cfg.model_dump_json(indent=2), encoding="utf-8")

    # Derive live-resolved test workflow directly from the promoted workflow
    workflow_path = PROJECT_ROOT / "bots" / "adp_employee_notes_single" / "workflow.v1.json"
    raw_wf = json.loads(workflow_path.read_text(encoding="utf-8"))
    raw_wf["version"] = "1.0.0-test"
    raw_wf["status"] = "ready"
    for step in raw_wf["steps"]:
        if step.get("target"):
            step["target"]["unresolved"] = False
            step["target"]["resolution_note"] = None
        if step.get("expected_result", {}).get("target"):
            step["expected_result"]["target"]["unresolved"] = False
            step["expected_result"]["target"]["resolution_note"] = None
    WorkflowDefinition.model_validate(raw_wf)
    (bot_dir / "workflow.v1.json").write_text(json.dumps(raw_wf, indent=2), encoding="utf-8")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    profiles_payload = {
        "profiles": {
            "adp_employee_notes": {
                "profile_id": "adp_employee_notes",
                "description": "Local mock ADP profile",
                "portal_url_env": "ADP_PORTAL_URL",
                "default_portal_url": mock_url,
                "username_env": "ADP_USERNAME",
                "password_env": "ADP_PASSWORD",
                "allowed_bots": ["adp_employee_notes_single"],
            }
        }
    }
    (profiles_dir / "profiles.example.json").write_text(
        json.dumps(profiles_payload, indent=2), encoding="utf-8"
    )
    return bots_dir, profiles_dir


def _simulate_manual_otp(page) -> None:
    page.locator("#otp-input").wait_for(state="visible", timeout=10_000)
    page.locator("#otp-input").fill("654321")
    page.locator("#otp-verify-btn").click()


def test_e2e_mock_adp_full_flow_pagination_long_text_collisions_and_resume_repair(tmp_path: Path):
    long_desc = "\n".join(
        [f"Paragraph {i}: Verbatim policy note — café & punctuation (section {i})." for i in range(1, 32)]
        + ["END_OF_LONG_DESCRIPTION_VERIFIED"]
    )
    scenario = {
        "require_otp": True,
        "require_use_filter": True,
        "page_size": 3,
        "employees": {
            # Decoy screenshot employee must never be selected
            "SCREENSHOT_DECOY": [
                {"name": "Screenshot Sample Person", "position_id": "DECOY-1", "notes": []}
            ],
            "14ZOX2C1E": [
                {
                    "name": "Taylor Morgan",
                    "position_id": "POS-88219",  # Intentionally distinct from 14ZOX2C1E
                    "notes": [
                        {
                            "id": "note-1",
                            "subject": "Early out",
                            "description": "Left at 2:30 PM with supervisor approval.",
                            "preview": "Left at 2:30 PM...",
                            "created_on": "03/20/2026",
                            "created_by": "Manager A",
                        },
                        {
                            "id": "note-2",
                            "subject": "Early out",
                            "description": "Second distinct note on same date with same subject.",
                            "preview": "Second distinct note...",
                            "created_on": "03/20/2026",
                            "created_by": "Manager B",
                        },
                        {
                            "id": "note-3",
                            "subject": "Long Policy Review",
                            "description": long_desc,
                            "preview": "Paragraph 1: Verbatim...",
                            "created_on": "04/05/2026",
                            "created_by": "HR Lead",
                        },
                        {
                            "id": "note-4",
                            "subject": "Blank Entry",
                            "description": "",
                            "preview": "(empty)",
                            "created_on": "04/10/2026",
                            "created_by": "HR Lead",
                        },
                    ],
                }
            ],
        },
    }

    output_root = tmp_path / "ADP_Employee_Notes"
    runs_dir = tmp_path / "runs"
    cp_db = tmp_path / "checkpoints.sqlite"
    env_override = {
        "ADP_USERNAME": "adp-test-user",
        "ADP_PASSWORD": "super-secret-password-999",
    }

    with _MockAdpServer(scenario) as server:
        bots_dir, profiles_dir = _setup_test_bot_and_profile(tmp_path, server.url, output_root)
        record = run_bot(
            "adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=cp_db,
            runs_dir=runs_dir,
            on_otp_wait=_simulate_manual_otp,
            log=lambda _: None,
        )

        assert record.status == RunStatus.COMPLETED
        assert record.artifacts["employee_search_identifier"] == "14ZOX2C1E"
        assert record.artifacts["selected_employee_name"] == "Taylor Morgan"
        assert record.artifacts["selected_position_id"] == "POS-88219"
        assert record.artifacts["notes_discovered"] == "4"
        assert record.artifacts["completed_pairs"] == "4"
        assert record.artifacts["failed_or_incomplete_notes"] == "0"
        assert len(record.output_paths) == 8

        emp_dir = output_root / "14ZOX2C1E"
        pdfs = sorted(emp_dir.glob("*.pdf"))
        txts = sorted(emp_dir.glob("*.txt"))
        assert len(pdfs) == 4
        assert len(txts) == 4
        assert [p.stem for p in pdfs] == [t.stem for t in txts]

        # Repeated Subject/Created On notes got distinct stable suffixed names
        early_out_pdfs = [p for p in pdfs if p.name.startswith("Early_out__2026-03-20__")]
        assert len(early_out_pdfs) == 2

        # Long Policy Review must have multi-page screenshot PDF and complete verbatim TXT
        long_pdf = emp_dir / "Long_Policy_Review__2026-04-05.pdf"
        long_txt = emp_dir / "Long_Policy_Review__2026-04-05.txt"
        assert verify_screenshot_pdf(long_pdf, min_pages=2) >= 2
        # Verify PDF image dimensions are strictly clipped to the Details panel (not the 1440x2200 backdrop)
        reader = PdfReader(str(long_pdf))
        embedded_img = reader.pages[0].images[0].image
        assert embedded_img.width < 800
        assert embedded_img.height < 700
        verify_note_txt(
            long_txt,
            expected_subject="Long Policy Review",
            expected_description=long_desc,
            description_status="extracted",
        )

        # Confirmed blank note succeeded and marked confirmed_blank
        blank_txt = emp_dir / "Blank_Entry__2026-04-10.txt"
        verify_note_txt(
            blank_txt,
            expected_subject="Blank Entry",
            expected_description="",
            description_status="confirmed_blank",
        )

        # Manifest must exist and contain no secret password
        manifest_path = Path(record.artifacts["manifest_path"])
        manifest_raw = manifest_path.read_text(encoding="utf-8")
        assert "super-secret-password-999" not in manifest_raw
        manifest = load_adp_manifest(manifest_path)
        assert manifest is not None
        assert manifest.run_status == "completed"
        assert len(manifest.notes) == 4

        # --- Simulate interrupted/corrupted pair and verify resume repairs ONLY the missing PDF ---
        long_pdf.unlink()
        # Mark run as partial on disk so resume_run executes repair
        run_json_path = runs_dir / "adp_employee_notes_single" / record.run_id / "run.json"
        run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
        run_data["status"] = RunStatus.PARTIAL.value
        run_json_path.write_text(json.dumps(run_data, indent=2), encoding="utf-8")

        txt_mtime_before = long_txt.stat().st_mtime_ns

        resumed = resume_run(
            record.run_id,
            bot_id="adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=cp_db,
            runs_dir=runs_dir,
            on_otp_wait=_simulate_manual_otp,
            log=lambda _: None,
        )
        assert resumed.status == RunStatus.COMPLETED
        assert long_pdf.exists()
        assert verify_screenshot_pdf(long_pdf, min_pages=2) >= 2
        # Valid counterpart TXT was preserved without rewriting
        assert long_txt.stat().st_mtime_ns == txt_mtime_before
        # No duplicate files created
        assert len(list(emp_dir.glob("*.pdf"))) == 4
        assert len(list(emp_dir.glob("*.txt"))) == 4


def test_e2e_mock_adp_not_found_needs_input_and_no_notes(tmp_path: Path):
    env_override = {"ADP_USERNAME": "u", "ADP_PASSWORD": "p"}

    # 1. not_found
    with _MockAdpServer({"require_otp": False, "employees": {}}) as server:
        bots_dir, profiles_dir = _setup_test_bot_and_profile(tmp_path / "nf", server.url, tmp_path / "out_nf")
        rec = run_bot(
            "adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=tmp_path / "nf.sqlite",
            runs_dir=tmp_path / "runs_nf",
            log=lambda _: None,
        )
        assert rec.status == RunStatus.NOT_FOUND

    # 2. needs_input (ambiguous multiple results)
    ambig_scenario = {
        "require_otp": False,
        "employees": {
            "14ZOX2C1E": [
                {"name": "Alex Rivera", "position_id": "P1", "notes": []},
                {"name": "Alex Rivera Jr", "position_id": "P2", "notes": []},
            ]
        },
    }
    with _MockAdpServer(ambig_scenario) as server:
        bots_dir, profiles_dir = _setup_test_bot_and_profile(tmp_path / "amb", server.url, tmp_path / "out_amb")
        rec = run_bot(
            "adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=tmp_path / "amb.sqlite",
            runs_dir=tmp_path / "runs_amb",
            log=lambda _: None,
        )
        assert rec.status == RunStatus.NEEDS_INPUT

    # 3. no_notes
    empty_scenario = {
        "require_otp": False,
        "employees": {
            "14ZOX2C1E": [{"name": "Jordan Lee", "position_id": "POS-001", "notes": []}]
        },
    }
    with _MockAdpServer(empty_scenario) as server:
        bots_dir, profiles_dir = _setup_test_bot_and_profile(tmp_path / "nn", server.url, tmp_path / "out_nn")
        rec = run_bot(
            "adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=tmp_path / "nn.sqlite",
            runs_dir=tmp_path / "runs_nn",
            log=lambda _: None,
        )
        assert rec.status == RunStatus.NO_NOTES
        assert rec.artifacts["notes_discovered"] == "0"


def test_e2e_mock_adp_missing_date_subject_mismatch_and_session_expiry(tmp_path: Path):
    env_override = {"ADP_USERNAME": "u", "ADP_PASSWORD": "p"}

    # Missing date + Subject mismatch -> partial (valid note succeeds, bad notes marked needs_review)
    review_scenario = {
        "require_otp": False,
        "employees": {
            "14ZOX2C1E": [
                {
                    "name": "Casey Patel",
                    "position_id": "POS-555",
                    "notes": [
                        {
                            "id": "ok-1",
                            "subject": "Valid Note",
                            "description": "Valid note body.",
                            "created_on": "05/12/2026",
                            "created_by": "HR",
                        },
                        {
                            "id": "bad-date",
                            "subject": "Missing Date Note",
                            "description": "Has no valid date.",
                            "created_on": "",
                            "created_by": "HR",
                        },
                        {
                            "id": "mismatch",
                            "subject": "Row Subject A",
                            "panel_subject": "Different Panel Subject B",
                            "description": "Wrong record body.",
                            "created_on": "05/13/2026",
                            "created_by": "HR",
                        },
                    ],
                }
            ]
        },
    }
    with _MockAdpServer(review_scenario) as server:
        out_rev = tmp_path / "out_rev"
        bots_dir, profiles_dir = _setup_test_bot_and_profile(tmp_path / "rev", server.url, out_rev)
        rec = run_bot(
            "adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=tmp_path / "rev.sqlite",
            runs_dir=tmp_path / "runs_rev",
            log=lambda _: None,
        )
        assert rec.status == RunStatus.PARTIAL
        assert rec.artifacts["completed_pairs"] == "1"
        assert rec.artifacts["failed_or_incomplete_notes"] == "2"
        manifest = load_adp_manifest(Path(rec.artifacts["manifest_path"]))
        assert manifest is not None
        by_id = {n.note_identity: n for n in manifest.notes}
        assert by_id["portal:ok-1"].note_status == "completed"
        assert by_id["portal:bad-date"].note_status == "needs_review"
        assert by_id["portal:mismatch"].note_status == "needs_review"
        # Mismatched record must NOT have been exported
        assert not (out_rev / "14ZOX2C1E" / "Row_Subject_A__2026-05-13.txt").exists()

    # Session expiry mid-export (after note 1 completes, note 2 hits login screen) -> partial
    expiry_scenario = {
        "require_otp": False,
        "expire_session_on_open": 2,
        "employees": {
            "14ZOX2C1E": [
                {
                    "name": "Casey Patel",
                    "position_id": "POS-555",
                    "notes": [
                        {
                            "id": "exp-1",
                            "subject": "First Note",
                            "description": "Exported before expiry.",
                            "created_on": "06/01/2026",
                            "created_by": "HR",
                        },
                        {
                            "id": "exp-2",
                            "subject": "Second Note",
                            "description": "Should not export after expiry.",
                            "created_on": "06/02/2026",
                            "created_by": "HR",
                        },
                    ],
                }
            ]
        },
    }
    with _MockAdpServer(expiry_scenario) as server:
        out_exp = tmp_path / "out_exp"
        bots_dir, profiles_dir = _setup_test_bot_and_profile(tmp_path / "exp", server.url, out_exp)
        rec = run_bot(
            "adp_employee_notes_single",
            headless_override=True,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            env_override=env_override,
            checkpoint_db_path=tmp_path / "exp.sqlite",
            runs_dir=tmp_path / "runs_exp",
            log=lambda _: None,
        )
        assert rec.status == RunStatus.PARTIAL
        assert rec.artifacts["completed_pairs"] == "1"
        assert (out_exp / "14ZOX2C1E" / "First_Note__2026-06-01.pdf").exists()
        assert not (out_exp / "14ZOX2C1E" / "Second_Note__2026-06-02.pdf").exists()

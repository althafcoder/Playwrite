"""Unit and Playwright E2E tests for ADP Workforce Now Excel Batch sequential processing."""

from __future__ import annotations

import http.server
import json
import socketserver
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook, load_workbook

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = PROJECT_ROOT / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.adp_batch_runner import run_adp_batch
from engine.adp_excel_batch import (
    ADP_BATCH_NOTE_COMPLETED,
    ADP_BATCH_NOTE_NAME_MISMATCH,
    ADP_BATCH_NOTE_NO_NOTES,
    AdpEmployeeBatchResult,
    AdpExcelBatchConfigError,
    AdpSourceWorkbookUpdater,
    build_adp_batch_folder_name,
    extract_position_id_hint,
    load_adp_employee_rows,
    normalize_adp_status,
    select_adp_workbook,
    verify_employee_name_match,
)
from engine.adp_notes import verify_note_txt, verify_screenshot_pdf


# ---------------------------------------------------------------------------
# 1. Unit Tests: Status Normalization, Name Matching, Folder Naming, Excel I/O
# ---------------------------------------------------------------------------


def test_status_normalization_and_name_matching() -> None:
    assert normalize_adp_status("Term") == "terminated"
    assert normalize_adp_status("Terminated") == "terminated"
    assert normalize_adp_status("Active") == "active"
    assert normalize_adp_status("ACTIVE") == "active"
    assert normalize_adp_status("Leave of Absence") == "leave"
    assert normalize_adp_status("LOA") == "leave"

    # Valid matches across ADP formats (reversed order, middle names, suffixes)
    assert verify_employee_name_match("Gilbert, John", "Gilbert, John") is True
    assert verify_employee_name_match("Gilbert, John", "John Cassanova Gilbert") is True
    assert verify_employee_name_match("Joshua Fanning", "Fanning II, Joshua") is True
    assert verify_employee_name_match("Foster, Kasondra", "Kasondra Foster") is True

    # True mismatches MUST be rejected
    assert verify_employee_name_match("Scott Lawrence", "Lawrence, Jeffery") is False
    assert verify_employee_name_match("Gilbert, John", "Gilbert, Sarah") is False
    assert verify_employee_name_match("Woll, Jeremy", "Woll, Jason") is False


def test_folder_naming_and_position_id_hints() -> None:
    assert extract_position_id_hint("Woll, Jeremy-EJI000700") == "EJI000700"
    assert extract_position_id_hint("Gilbert, John-KF7000270") == "KF7000270"
    assert extract_position_id_hint("EMI000341") == "EMI000341"
    assert extract_position_id_hint("NoPositionHere") is None

    assert build_adp_batch_folder_name("14ZOX2C1E", "Gilbert, John") == "14ZOX2C1E_Gilbert_John"
    assert (
        build_adp_batch_folder_name(
            "KXNYBN4PH", "Woll, Jeremy", position_id="EJI000700", include_position_id=True
        )
        == "KXNYBN4PH_Woll_Jeremy_EJI000700"
    )
    assert (
        build_adp_batch_folder_name(
            "KXNYBN4PH", "Woll, Jeremy", position_id="EMI000341", include_position_id=True
        )
        == "KXNYBN4PH_Woll_Jeremy_EMI000341"
    )


def _create_adp_workbook(path: Path, rows: list[list[Any]]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Employees"
    ws.append(
        [
            "Ass ID",
            "Web ID",
            "Employee Name",
            "Web Name",
            "Status",
            "Folder Name",
            "Portal Count",
            "Folder Count",
            "Start Time",
            "End Time",
            "Tot Secs",
            "Notes",
        ]
    )
    for row in rows:
        ws.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(path))
    wb.close()
    return path


def test_workbook_discovery_and_atomic_updater(tmp_path: Path) -> None:
    in_dir = tmp_path / "ADP_excel"
    wb_path = _create_adp_workbook(
        in_dir / "adp_employees.xlsx",
        [
            ["14ZOX2C1E", None, "Gilbert, John", None, "Active", "Gilbert, John-KF7000270"],
            ["KXNYBN4PH", None, "Woll, Jeremy", None, "Term", "Woll, Jeremy-EJI000700"],
            ["KXNYBN4PH", None, "Woll, Jeremy", None, "Term", "Woll, Jeremy-EMI000341"],
        ],
    )
    # Lock files & backups must be ignored
    (in_dir / "~$adp_employees.xlsx").write_bytes(b"lock")
    (in_dir / "adp_employees_backup_20261201_000000.xlsx").write_bytes(b"backup")

    discovered = select_adp_workbook(input_dir=in_dir)
    assert discovered == wb_path.resolve()

    sheet, hdr_row, rows = load_adp_employee_rows(discovered)
    assert sheet == "Employees"
    assert hdr_row == 1
    assert len(rows) == 3
    assert rows[0].is_duplicate_ass_id is False
    assert rows[1].is_duplicate_ass_id is True
    assert rows[1].position_id_hint == "EJI000700"
    assert rows[2].is_duplicate_ass_id is True
    assert rows[2].position_id_hint == "EMI000341"

    # Update row 2 in-place and confirm input columns A/C/E/F are untouched
    updater = AdpSourceWorkbookUpdater(discovered, sheet, hdr_row)
    updater.apply_results(
        [
            AdpEmployeeBatchResult(
                source_workbook=str(discovered),
                worksheet=sheet,
                source_row=2,
                ass_id="14ZOX2C1E",
                employee_name="Gilbert, John",
                expected_status="Active",
                web_id="KF7000270",
                web_name="Gilbert, John",
                portal_count=32,
                folder_count=32,
                start_time="2026-12-01 10:00:00",
                end_time="2026-12-01 10:05:30",
                tot_secs=330.0,
                notes="Completed",
                status_code="completed",
            )
        ]
    )
    assert updater.backup_path is not None and updater.backup_path.exists()

    wb_check = load_workbook(str(discovered))
    ws_check = wb_check["Employees"]
    assert ws_check["A2"].value == "14ZOX2C1E"
    assert ws_check["B2"].value == "KF7000270"
    assert ws_check["C2"].value == "Gilbert, John"
    assert ws_check["D2"].value == "Gilbert, John"
    assert ws_check["E2"].value == "Active"
    assert ws_check["F2"].value == "Gilbert, John-KF7000270"
    assert ws_check["G2"].value == 32
    assert ws_check["H2"].value == 32
    assert ws_check["K2"].value == 330.0
    assert ws_check["L2"].value == "Completed"
    wb_check.close()

    # Multiple non-backup workbooks must raise a clear error
    _create_adp_workbook(in_dir / "second.xlsx", [["X1", None, "Doe, Jane", None, "Active", None]])
    with pytest.raises(AdpExcelBatchConfigError, match="Multiple .xlsx"):
        select_adp_workbook(input_dir=in_dir)


# ---------------------------------------------------------------------------
# 2. Local Mock ADP Workforce Now Portal + End-to-End Batch & Resume Test
# ---------------------------------------------------------------------------


def _build_mock_adp_batch_html(directory: dict[str, list[dict[str, Any]]]) -> str:
    dir_json = json.dumps(directory)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Mock ADP Workforce Now Batch</title>
<style>
  body {{ font-family: Arial, sans-serif; margin: 12px; }}
  .hidden {{ display: none !important; }}
  .modal-backdrop {{ position: fixed; inset: 0; background: rgba(0,0,0,0.35); display: flex; justify-content: center; align-items: center; }}
  .modal {{ background: #fff; padding: 18px; width: 760px; border-radius: 6px; border: 1px solid #bbb; }}
  table {{ border-collapse: collapse; width: 100%; margin-top: 8px; }}
  th, td {{ border: 1px solid #ccc; padding: 6px 8px; text-align: left; }}
  .details-drawer {{ background: #fff; border: 2px solid #334; padding: 16px; width: 540px; }}
</style>
</head>
<body>
  <div id="login-step1">
    <h2>ADP Sign In</h2>
    <input id="login-form_username" name="USER" type="text" />
    <label><input id="remember-uid" type="checkbox" /> Remember user ID</label>
    <button id="login-next" type="button">Next</button>
  </div>
  <div id="login-step2" class="hidden">
    <input id="login-password" name="PASSWORD" type="password" />
    <button id="login-submit" type="button">Sign In</button>
  </div>

  <div id="app-shell" class="hidden">
    <nav>
      <button id="people-btn" type="button">People</button>
    </nav>
    <div id="people-menu" class="hidden">
      <div>Personal Information</div>
      <a id="emp-notes-link" href="#">Employee Notes</a>
    </div>

    <div id="notes-workspace" class="hidden">
      <h1>Employee Notes</h1>
      <label for="people-filter-select">Select a filter to search for people</label>
      <select id="people-filter-select">
        <option value="my team">my team</option>
        <option value="all employees">all employees</option>
      </select>
      <a id="open-search-people" href="#">Search for people</a>

      <div id="selected-emp-card" data-testid="selected-employee-card" class="hidden">
        <h3 data-testid="selected-employee-name" id="card-emp-name"></h3>
        <div data-testid="selected-position-id" id="card-pos-id"></div>
      </div>

      <div id="notes-section" class="hidden">
        <button type="button">Add note</button>
        <table id="notes-table">
          <thead>
            <tr><th>Subject</th><th>Description</th><th>Created On</th><th>Created By</th></tr>
          </thead>
          <tbody id="notes-tbody"></tbody>
        </table>
      </div>

      <div id="drawer-backdrop" class="hidden">
        <div id="details-panel" class="details-drawer" role="dialog" aria-label="Details">
          <a id="details-back-btn" href="#">← Back</a>
          <h2>Details</h2>
          <div id="details-emp-context"></div>
          <label>Subject <input id="details-subject" type="text" /></label><br/>
          <label>Description <textarea id="details-desc" rows="5" cols="50"></textarea></label><br/>
          <button type="button">Save</button>
          <button type="button">Cancel</button>
        </div>
      </div>
    </div>
  </div>

  <div id="search-modal-backdrop" class="modal-backdrop hidden">
    <div id="search-dialog" class="modal" role="dialog" aria-label="Search for People">
      <h3>Search for People</h3>
      <div>
        <label><input type="radio" name="display_results" value="By Person" /> By Person</label>
        <label><input type="radio" name="display_results" value="By Position" id="radio-by-pos" /> By Position</label>
      </div>
      <div id="searchForPeopleByName" style="margin-top: 8px;">
        <label>Search by name <input id="dialog-search-input" type="text" /></label>
        <button id="dialog-search-btn" type="button">Search</button>
      </div>
      <div id="result-count-label" style="margin-top: 6px;"></div>
      <div id="people-results" data-testid="people-search-results">
        <table>
          <thead><tr><th>Name</th><th>Status</th><th>Position ID</th><th>Job Title</th><th>Rate Type</th></tr></thead>
          <tbody id="people-results-tbody"></tbody>
        </table>
      </div>
      <div style="margin-top: 10px;">
        <button id="dialog-cancel-btn" type="button">Cancel</button>
        <button id="dialog-use-filter-btn" type="button" disabled>Use this filter</button>
      </div>
    </div>
  </div>

<script>
const DIRECTORY = {dir_json};
let selectedEmp = null;

document.getElementById('login-next').addEventListener('click', () => {{
  document.getElementById('login-step1').classList.add('hidden');
  document.getElementById('login-step2').classList.remove('hidden');
}});
document.getElementById('login-submit').addEventListener('click', () => {{
  fetch('/event/login').catch(() => {{}});
  document.getElementById('login-step2').classList.add('hidden');
  document.getElementById('app-shell').classList.remove('hidden');
}});
document.getElementById('people-btn').addEventListener('click', () => {{
  document.getElementById('people-menu').classList.remove('hidden');
}});
document.getElementById('emp-notes-link').addEventListener('click', (ev) => {{
  ev.preventDefault();
  document.getElementById('people-menu').classList.add('hidden');
  document.getElementById('notes-workspace').classList.remove('hidden');
}});
document.getElementById('open-search-people').addEventListener('click', (ev) => {{
  ev.preventDefault();
  document.getElementById('search-modal-backdrop').classList.remove('hidden');
}});
document.getElementById('dialog-cancel-btn').addEventListener('click', () => {{
  document.getElementById('search-modal-backdrop').classList.add('hidden');
}});

function runPeopleSearch() {{
  const q = document.getElementById('dialog-search-input').value.trim();
  fetch('/event/search/' + encodeURIComponent(q)).catch(() => {{}});
  const rows = DIRECTORY[q] || [];
  const resultsBox = document.getElementById('people-results');
  resultsBox.setAttribute('data-query', q);
  document.getElementById('result-count-label').textContent = rows.length + ' results';
  const tbody = document.getElementById('people-results-tbody');
  tbody.innerHTML = '';

  if (rows.length === 0) {{
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 5;
    td.textContent = 'No records found.';
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }}

  rows.forEach((emp) => {{
    const tr = document.createElement('tr');
    tr.setAttribute('role', 'row');

    const tdName = document.createElement('td');
    tdName.setAttribute('col-id', 'name');
    const link = document.createElement('a');
    link.href = '#';
    link.setAttribute('data-testid', 'employee-result-link');
    link.setAttribute('data-position-id', emp.position_id);
    link.setAttribute('data-status', emp.status);
    link.textContent = emp.search_name;
    link.addEventListener('click', (ev) => {{
      ev.preventDefault();
      selectEmployee(emp);
    }});
    tdName.appendChild(link);

    const tdStatus = document.createElement('td');
    tdStatus.setAttribute('col-id', 'status');
    tdStatus.textContent = emp.status;

    const tdPos = document.createElement('td');
    tdPos.setAttribute('col-id', 'positionId');
    tdPos.textContent = emp.position_id;

    const tdJob = document.createElement('td');
    tdJob.textContent = emp.job_title || 'Tech';

    const tdRate = document.createElement('td');
    tdRate.textContent = 'Hourly';

    tr.appendChild(tdName);
    tr.appendChild(tdStatus);
    tr.appendChild(tdPos);
    tr.appendChild(tdJob);
    tr.appendChild(tdRate);
    tbody.appendChild(tr);
  }});
}}

document.getElementById('dialog-search-btn').addEventListener('click', runPeopleSearch);
document.getElementById('dialog-search-input').addEventListener('keydown', (ev) => {{
  if (ev.key === 'Enter') runPeopleSearch();
}});

function selectEmployee(emp) {{
  selectedEmp = emp;
  document.getElementById('search-modal-backdrop').classList.add('hidden');
  document.getElementById('selected-emp-card').classList.remove('hidden');
  document.getElementById('card-emp-name').textContent = emp.card_name || emp.search_name;
  document.getElementById('card-pos-id').textContent = 'Position ID: ' + emp.position_id;
  document.getElementById('notes-section').classList.remove('hidden');

  const tbody = document.getElementById('notes-tbody');
  tbody.innerHTML = '';
  const notes = emp.notes || [];
  if (notes.length === 0) {{
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 4;
    td.textContent = 'No notes found.';
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }}

  notes.forEach((note) => {{
    const tr = document.createElement('tr');
    tr.setAttribute('data-note-id', note.id);

    const tdSubj = document.createElement('td');
    tdSubj.textContent = note.subject;

    const tdDesc = document.createElement('td');
    const link = document.createElement('a');
    link.href = '#';
    link.textContent = note.description.slice(0, 28) + '...';
    link.addEventListener('click', (ev) => {{
      ev.preventDefault();
      document.getElementById('notes-section').classList.add('hidden');
      document.getElementById('drawer-backdrop').classList.remove('hidden');
      document.getElementById('details-emp-context').textContent = (emp.card_name || emp.search_name) + ' (' + emp.position_id + ')';
      document.getElementById('details-subject').value = note.subject;
      document.getElementById('details-desc').value = note.description;
    }});
    tdDesc.appendChild(link);

    const tdDate = document.createElement('td');
    tdDate.textContent = note.created_on;

    const tdBy = document.createElement('td');
    tdBy.textContent = note.created_by || 'HR Manager';

    tr.appendChild(tdSubj);
    tr.appendChild(tdDesc);
    tr.appendChild(tdDate);
    tr.appendChild(tdBy);
    tbody.appendChild(tr);
  }});
}}

document.getElementById('details-back-btn').addEventListener('click', (ev) => {{
  ev.preventDefault();
  document.getElementById('drawer-backdrop').classList.add('hidden');
  document.getElementById('notes-section').classList.remove('hidden');
}});
</script>
</body>
</html>
"""


class _MockAdpBatchServer:
    def __init__(self, directory: dict[str, list[dict[str, Any]]]) -> None:
        self.login_count = 0
        self.searched_ids: list[str] = []
        html_bytes = _build_mock_adp_batch_html(directory).encode("utf-8")
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/event/login":
                    outer.login_count += 1
                    self.send_response(204)
                    self.end_headers()
                    return
                if self.path.startswith("/event/search/"):
                    outer.searched_ids.append(self.path[len("/event/search/") :])
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._httpd.allow_reuse_address = True
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_MockAdpBatchServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _make_test_adp_bot_and_profile(tmp_path: Path, base_url: str) -> tuple[Path, Path]:
    src_bot_dir = PROJECT_ROOT / "bots" / "adp_employee_notes_single"
    bots_dir = tmp_path / "bots"
    dst_bot_dir = bots_dir / "adp_employee_notes_single"
    dst_bot_dir.mkdir(parents=True)

    bot_data = json.loads((src_bot_dir / "bot.json").read_text(encoding="utf-8"))
    bot_data["website"] = f"{base_url}/"
    bot_data["allowed_domains"] = ["127.0.0.1"]
    bot_data["headless"] = True
    bot_data["persist_session"] = False
    bot_data["timeouts"] = {
        "element_timeout_ms": 8000,
        "navigation_timeout_ms": 15000,
        "otp_timeout_ms": 15000,
    }
    (dst_bot_dir / "bot.json").write_text(json.dumps(bot_data, indent=2), encoding="utf-8")
    (dst_bot_dir / "workflow.v1.json").write_text(
        (src_bot_dir / "workflow.v1.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "profiles.local.json").write_text(
        json.dumps(
            {
                "profiles": {
                    "adp_employee_notes": {
                        "profile_id": "adp_employee_notes",
                        "description": "Test ADP profile",
                        "portal_url_env": "ADP_PORTAL_URL",
                        "username_env": "ADP_USERNAME",
                        "password_env": "ADP_PASSWORD",
                        "allowed_bots": ["adp_employee_notes_single"],
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return bots_dir, profiles_dir


def test_adp_excel_batch_end_to_end_all_cases_and_resume(tmp_path: Path) -> None:
    """Proves sequential multi-employee ADP export: 1 login, Status matching, Position ID tie-break,
    Name mismatch skip, Notes-not-available skip, <Ass ID>_<Name> folders, Excel updates, and resume."""
    directory = {
        "14ZOX2C1E": [
            {
                "search_name": "Gilbert, John",
                "card_name": "John Cassanova Gilbert",
                "status": "Active",
                "position_id": "KF7000270",
                "notes": [
                    {"id": "n1", "subject": "Early out", "created_on": "03/20/2026", "description": "At 1300 John stated early out."},
                    {"id": "n2", "subject": "Work performance", "created_on": "02/19/2026", "description": "Reviewed safety checklist."},
                ],
            }
        ],
        "MULTI01": [
            {
                "search_name": "Curry, Zachairius",
                "status": "Terminated",
                "position_id": "KF000100",
                "notes": [
                    {"id": "wrong1", "subject": "Old Term Note", "created_on": "01/01/2024", "description": "Should not export."}
                ],
            },
            {
                "search_name": "Curry, Zachairius",
                "status": "Active",
                "position_id": "KF7000211",
                "notes": [
                    {"id": "c1", "subject": "Attendance", "created_on": "03/10/2026", "description": "Active position attendance note."}
                ],
            },
        ],
        "KXNYBN4PH": [
            {
                "search_name": "Woll, Jeremy",
                "status": "Terminated",
                "position_id": "EJI000700",
                "notes": [
                    {"id": "w1", "subject": "Exit Note", "created_on": "05/12/2025", "description": "Shop Tech position exit note."}
                ],
            },
            {
                "search_name": "Woll, Jeremy",
                "status": "Terminated",
                "position_id": "EMI000341",
                "notes": [],
            },
        ],
        "K5VHD2A7R": [
            {
                "search_name": "Lawrence, Jeffery",
                "status": "Terminated",
                "position_id": "EMI000380",
                "notes": [
                    {"id": "bad1", "subject": "Wrong Person Note", "created_on": "04/01/2025", "description": "MUST NEVER EXPORT!"}
                ],
            }
        ],
        "NLVPTUK18": [
            {
                "search_name": "Fanning II, Joshua",
                "status": "Active",
                "position_id": "EJI000744",
                "notes": [
                    {"id": "f1", "subject": "Safety Commendation", "created_on": "04/15/2026", "description": "Zero incidents in Q1."}
                ],
            }
        ],
    }

    excel_dir = tmp_path / "ADP_excel"
    out_root = tmp_path / "ADP_Employee_Notes"
    report_dir = excel_dir / "reports"
    runs_dir = tmp_path / "runs"

    wb_path = _create_adp_workbook(
        excel_dir / "employees.xlsx",
        [
            ["14ZOX2C1E", None, "Gilbert, John", None, "Active", "Gilbert, John-KF7000270"],
            ["MULTI01", None, "Curry, Zachairius", None, "Active", "Curry, Zachairius-KF7000211"],
            ["KXNYBN4PH", None, "Woll, Jeremy", None, "Term", "Woll, Jeremy-EJI000700"],
            ["KXNYBN4PH", None, "Woll, Jeremy", None, "Term", "Woll, Jeremy-EMI000341"],
            ["K5VHD2A7R", None, "Scott Lawrence", None, "Term", "Lawrence, Jeffery-EMI000380"],
            ["NLVPTUK18", None, "Joshua Fanning", None, "Active", "Fanning II, Joshua-EJI000744"],
        ],
    )

    class _SimulatedCrash(RuntimeError):
        pass

    with _MockAdpBatchServer(directory) as srv:
        bots_dir, profiles_dir = _make_test_adp_bot_and_profile(tmp_path, srv.base_url)
        env_ov = {
            "ADP_PORTAL_URL": f"{srv.base_url}/",
            "ADP_USERNAME": "hr_admin",
            "ADP_PASSWORD": "SecretAdpPassword!",
        }

        # Run 1: stop intentionally after Row 4 to prove durable Excel write-back & resume
        def _crash_after_row4(row_num: int, _res: AdpEmployeeBatchResult) -> None:
            if row_num == 4:
                raise _SimulatedCrash("Simulated interruption after row 4")

        with pytest.raises(_SimulatedCrash):
            run_adp_batch(
                input_dir=excel_dir,
                output_root=out_root,
                report_dir=report_dir,
                bots_dir=bots_dir,
                profiles_dir=profiles_dir,
                runs_dir=runs_dir,
                env_override=env_ov,
                log=lambda _m: None,
                on_after_employee=_crash_after_row4,
            )

        assert srv.login_count == 1
        assert srv.searched_ids == ["14ZOX2C1E", "MULTI01", "KXNYBN4PH"]

        # Find saved checkpoint run_id
        ckpt_files = list(runs_dir.rglob("adp_batch_checkpoint.json"))
        assert len(ckpt_files) == 1
        saved_run_id = json.loads(ckpt_files[0].read_text(encoding="utf-8"))["run_id"]

        # Run 2: resume -> rows 2, 3, 4 must NOT be re-searched; rows 5, 6, 7 finish cleanly
        srv.searched_ids.clear()
        summary = run_adp_batch(
            resume_run_id=saved_run_id,
            bots_dir=bots_dir,
            profiles_dir=profiles_dir,
            runs_dir=runs_dir,
            env_override=env_ov,
            log=lambda _m: None,
        )

        assert srv.searched_ids == ["KXNYBN4PH", "K5VHD2A7R", "NLVPTUK18"]
        assert summary.stopped_early_reason is None
        assert len(summary.results) == 6
        assert summary.report_path.exists()

    # Verify folders & PDF+TXT pairs on disk
    # Row 2: 14ZOX2C1E_Gilbert_John (2 pairs)
    f_gilbert = out_root / "14ZOX2C1E_Gilbert_John"
    assert verify_screenshot_pdf(f_gilbert / "Early_out__2026-03-20.pdf") >= 1
    verify_note_txt(
        f_gilbert / "Early_out__2026-03-20.txt",
        expected_subject="Early out",
        expected_description="At 1300 John stated early out.",
    )
    assert verify_screenshot_pdf(f_gilbert / "Work_performance__2026-02-19.pdf") >= 1

    # Row 3: MULTI01_Curry_Zachairius (ONLY Active row KF7000211 exported, NOT Terminated row!)
    f_curry = out_root / "MULTI01_Curry_Zachairius"
    assert (f_curry / "Attendance__2026-03-10.pdf").exists()
    assert not (f_curry / "Old_Term_Note__2024-01-01.pdf").exists()

    # Row 4: KXNYBN4PH_Woll_Jeremy_EJI000700 (duplicate Ass ID includes Position ID!)
    f_woll_1 = out_root / "KXNYBN4PH_Woll_Jeremy_EJI000700"
    assert (f_woll_1 / "Exit_Note__2025-05-12.pdf").exists()
    assert (f_woll_1 / "Exit_Note__2025-05-12.txt").exists()

    # Row 5: KXNYBN4PH_Woll_Jeremy_EMI000341 (0 notes -> no files exported)
    f_woll_2 = out_root / "KXNYBN4PH_Woll_Jeremy_EMI000341"
    assert not f_woll_2.exists()

    # Row 6: K5VHD2A7R (Name mismatch -> MUST NOT create folder or export!)
    assert not list(out_root.glob("K5VHD2A7R*"))

    # Row 7: NLVPTUK18_Joshua_Fanning (Fanning II, Joshua flexible match succeeded!)
    f_fanning = out_root / "NLVPTUK18_Joshua_Fanning"
    assert (f_fanning / "Safety_Commendation__2026-04-15.pdf").exists()

    # Verify every single updated cell in the source Excel workbook!
    wb_final = load_workbook(str(wb_path))
    ws = wb_final["Employees"]
    # Row 2: Gilbert, John
    assert ws["B2"].value == "KF7000270"
    assert ws["D2"].value == "Gilbert, John"
    assert ws["G2"].value == 2 and ws["H2"].value == 2
    assert ws["L2"].value == ADP_BATCH_NOTE_COMPLETED
    assert ws["I2"].value and ws["J2"].value and ws["K2"].value is not None

    # Row 3: Curry, Zachairius (Active selected)
    assert ws["B3"].value == "KF7000211"
    assert ws["G3"].value == 1 and ws["H3"].value == 1
    assert ws["L3"].value == ADP_BATCH_NOTE_COMPLETED

    # Row 4: Woll, Jeremy (EJI000700)
    assert ws["B4"].value == "EJI000700"
    assert ws["G4"].value == 1 and ws["H4"].value == 1
    assert ws["L4"].value == ADP_BATCH_NOTE_COMPLETED

    # Row 5: Woll, Jeremy (EMI000341 -> 0 notes -> Notes not available)
    assert ws["B5"].value == "EMI000341"
    assert ws["G5"].value == 0 and ws["H5"].value == 0
    assert ws["L5"].value == ADP_BATCH_NOTE_NO_NOTES

    # Row 6: Scott Lawrence vs Lawrence, Jeffery -> Name mismatch
    assert ws["B6"].value == "EMI000380"
    assert ws["D6"].value == "Lawrence, Jeffery"
    assert ws["H6"].value == 0
    assert ws["L6"].value == ADP_BATCH_NOTE_NAME_MISMATCH

    # Row 7: Joshua Fanning vs Fanning II, Joshua -> Completed
    assert ws["B7"].value == "EJI000744"
    assert ws["G7"].value == 1 and ws["H7"].value == 1
    assert ws["L7"].value == ADP_BATCH_NOTE_COMPLETED
    wb_final.close()

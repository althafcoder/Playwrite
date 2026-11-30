"""Focused verification tests for IQ ACORD Excel Batch Loss-Run Downloads."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from openpyxl import Workbook, load_workbook

CODE_DIR = Path(__file__).resolve().parents[1] / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.batch_runner import run_iq_batch
from engine.excel_batch import (
    BATCH_STATUS_COMPLETED,
    BATCH_STATUS_NEEDS_REVIEW,
    BATCH_STATUS_NO_LOSS_RUNS,
    BATCH_STATUS_NOT_FOUND,
    BATCH_STATUS_PARTIAL,
    ExcelBatchConfigError,
    SourceWorkbookUpdater,
    select_input_workbook,
)


def _create_workbook(path: Path, rows: list[list[Any]], headers: list[str] | None = None) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Prospects"
    ws.append(headers or ["Prospect Name"])
    for r in rows:
        ws.append(r)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(path))
    wb.close()
    return path


def _make_test_iq_bot_dir(tmp_path: Path) -> Path:
    project_root = Path(__file__).resolve().parents[1]
    src_bot_dir = project_root / "bots" / "iq_acord"
    tmp_bots_dir = tmp_path / "bots"
    iq_dir = tmp_bots_dir / "iq_acord"
    iq_dir.mkdir(parents=True)

    (iq_dir / "workflow.v1.json").write_text(
        (src_bot_dir / "workflow.v1.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    bot_data = json.loads((src_bot_dir / "bot.json").read_text(encoding="utf-8"))
    bot_data["allowed_domains"] = ["127.0.0.1", "iq.wcinsnow.com"]
    bot_data["headless"] = True
    bot_data["timeouts"] = {
        "element_timeout_ms": 8000,
        "navigation_timeout_ms": 12000,
        "otp_timeout_ms": 12000,
    }
    (iq_dir / "bot.json").write_text(json.dumps(bot_data, indent=2), encoding="utf-8")
    return tmp_bots_dir


class _BatchIQFixtureServer:
    """Local IQ portal fixture supporting multi-prospect search, pagination, duplicate filenames, and bad downloads."""

    def __init__(self, prospects: dict[str, dict[str, Any]]) -> None:
        """
        prospects: slug -> {
            "name": str,
            "portal_id": str,
            "pages": [ [ {"id": str, "type": str, "name": str, "filename": str, "payload": bytes, "content_type": str, "fail": bool} ] ]
        }
        """
        self.prospects = prospects
        self.download_hits: dict[str, int] = {}
        self.login_submits = 0
        self.quotes_visits = 0

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_html(self, html: str, status: int = 200) -> None:
                data = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/login-submit":
                    outer.login_submits += 1
                    self.send_response(302)
                    self.send_header("Location", "/otp")
                    self.end_headers()
                elif self.path == "/otp-verify":
                    self.send_response(302)
                    self.send_header("Location", "/admindashboard")
                    self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)

                if path == "/":
                    self._send_html(
                        """
                        <html><body>
                          <form method="POST" action="/login-submit">
                            <input type="email" name="email" />
                            <input type="password" name="password" />
                            <button type="submit">Log In</button>
                          </form>
                        </body></html>
                        """
                    )
                elif path == "/otp":
                    self._send_html(
                        """
                        <html><body>
                          <form method="POST" action="/otp-verify">
                            <input id="otp-code" name="otp" />
                            <button id="otp-submit" type="submit">Verify OTP</button>
                          </form>
                        </body></html>
                        """
                    )
                elif path == "/admindashboard":
                    self._send_html(
                        """
                        <html><body>
                          <nav class="sidebar"><a href="/quotes">Quote Management</a></nav>
                          <h1>Admin Dashboard</h1>
                        </body></html>
                        """
                    )
                elif path == "/quotes":
                    outer.quotes_visits += 1
                    rows_html = []
                    for slug, info in outer.prospects.items():
                        pid = info.get("portal_id", "")
                        rows_html.append(
                            f"<tr data-prospect-id='{pid}'>"
                            f"<td>{pid}</td>"
                            f"<td>{info['name']}</td>"
                            f"<td><a href='/prospect/{slug}' title='Edit'><i class='fa-pencil'>Edit</i></a></td>"
                            f"</tr>"
                        )
                    self._send_html(
                        f"""
                        <html><body>
                          <nav class="sidebar"><a href="/quotes">Quote Management</a></nav>
                          <h1>Submission Lists</h1>
                          <div role="tab" aria-selected="true">Prospects</div>
                          <input placeholder="Global Search" id="global-search" oninput="filterRows(this.value)" />
                          <table>
                            <thead><tr><th>Prospect ID</th><th>Name of Business</th><th>Edit</th></tr></thead>
                            <tbody id="prospects-body">{''.join(rows_html)}</tbody>
                          </table>
                          <script>
                            function filterRows(q) {{
                              const norm = q.trim().toLowerCase();
                              document.querySelectorAll('#prospects-body tr').forEach(tr => {{
                                tr.style.display = (!norm || tr.innerText.toLowerCase().includes(norm)) ? '' : 'none';
                              }});
                            }}
                          </script>
                        </body></html>
                        """
                    )
                elif path.startswith("/prospect/") and path.endswith("/upload"):
                    slug = path.split("/")[2]
                    info = outer.prospects[slug]
                    page_num = int(qs.get("page", ["1"])[0])
                    pages = info["pages"]
                    items = pages[page_num - 1] if 1 <= page_num <= len(pages) else []
                    att_rows = []
                    for it in items:
                        att_id = it["id"]
                        att_rows.append(
                            f"<tr data-attachment-id='{att_id}'>"
                            f"<td><a href='/download/{slug}/{att_id}' title='Download'><i class='fa-cloud-download'>DL</i></a></td>"
                            f"<td title='{it['filename']}'>{it['name']}</td>"
                            f"<td>{it['type']}</td>"
                            f"</tr>"
                        )
                    next_disabled = "disabled" if page_num >= len(pages) else ""
                    first_disabled = "disabled" if page_num <= 1 else ""
                    pager = ""
                    if len(pages) > 1:
                        pager = (
                            f"<div class='paginator'>"
                            f"<button aria-label='First' {first_disabled} onclick=\"location.href='/prospect/{slug}/upload?page=1'\">First</button>"
                            f"<button aria-label='Next' {next_disabled} onclick=\"location.href='/prospect/{slug}/upload?page={page_num + 1}'\">Next</button>"
                            f"</div>"
                        )
                    self._send_html(
                        f"""
                        <html><body>
                          <nav class="sidebar"><a href="/quotes">Quote Management</a></nav>
                          <h2>Prospect Name: {info['name']}</h2>
                          <h3>File Attachments</h3>
                          <table>
                            <thead><tr><th>Download</th><th>File Name</th><th>File Type</th></tr></thead>
                            <tbody>{''.join(att_rows)}</tbody>
                          </table>
                          {pager}
                        </body></html>
                        """
                    )
                elif path.startswith("/prospect/"):
                    slug = path.split("/")[2]
                    info = outer.prospects[slug]
                    self._send_html(
                        f"""
                        <html><body>
                          <nav class="sidebar"><a href="/quotes">Quote Management</a></nav>
                          <h2>Prospect Name: {info['name']}</h2>
                          <a href="/prospect/{slug}/upload?page=1">3. Upload Files</a>
                        </body></html>
                        """
                    )
                elif path.startswith("/download/"):
                    parts = path.split("/")
                    slug, att_id = parts[2], parts[3]
                    outer.download_hits[att_id] = outer.download_hits.get(att_id, 0) + 1
                    target_item = None
                    for pg in outer.prospects[slug]["pages"]:
                        for it in pg:
                            if it["id"] == att_id:
                                target_item = it
                                break
                    assert target_item is not None
                    payload: bytes = target_item["payload"]
                    self.send_response(200)
                    self.send_header("Content-Type", target_item.get("content_type", "application/pdf"))
                    self.send_header(
                        "Content-Disposition", f'attachment; filename="{target_item["filename"]}"'
                    )
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _BatchIQFixtureServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def _sim_otp(page: Any) -> None:
    page.fill("#otp-code", "999999")
    page.click("#otp-submit")


def test_workbook_discovery_rules_and_multiple_candidates_rejected(tmp_path: Path) -> None:
    in_dir = tmp_path / "auto_excel"
    in_dir.mkdir()
    (in_dir / "downloads").mkdir()
    (in_dir / "reports").mkdir()

    # Ignored files must not count
    _create_workbook(in_dir / "~$locked.xlsx", [["Ignored"]])
    _create_workbook(in_dir / "iq_acord_loss_runs_20261125_120000_abc.xlsx", [["Ignored"]])
    _create_workbook(in_dir / "data.backup_20261125.xlsx", [["Ignored"]])
    _create_workbook(in_dir / "downloads" / "nested.xlsx", [["Ignored"]])
    _create_workbook(in_dir / "reports" / "report.xlsx", [["Ignored"]])

    with pytest.raises(ExcelBatchConfigError, match="No eligible .xlsx"):
        select_input_workbook(input_dir=in_dir)

    wb1 = _create_workbook(in_dir / "batch_one.xlsx", [["Prospect A"]])
    assert select_input_workbook(input_dir=in_dir) == wb1.resolve()

    _create_workbook(in_dir / "batch_two.xlsx", [["Prospect B"]])
    with pytest.raises(ExcelBatchConfigError, match="Multiple eligible .xlsx"):
        select_input_workbook(input_dir=in_dir)

    # Unsupported format rejected clearly
    csv_file = in_dir / "list.csv"
    csv_file.write_text("Prospect Name\nTest\n", encoding="utf-8")
    with pytest.raises(ExcelBatchConfigError, match="Unsupported workbook format"):
        select_input_workbook(workbook_path=csv_file)


def test_six_loss_runs_pagination_duplicates_mixed_and_statuses(tmp_path: Path) -> None:
    """Verifies Cases 2, 3, 4, 5, and 7 (duplicate rows & mixed outcomes) end-to-end."""
    bots_dir = _make_test_iq_bot_dir(tmp_path)
    in_dir = tmp_path / "auto_excel"
    dl_root = in_dir / "downloads"
    rep_dir = in_dir / "reports"
    runs_dir = tmp_path / "runs"

    prospects = {
        "surgical": {
            "name": "Surgical Solutions, LLC",
            "portal_id": "P-100",
            "pages": [
                # Page 1: 1 Wage, 1 ACORD, 3 Loss Runs (including duplicate filename)
                [
                    {"id": "w1", "type": "Wage By Class Code", "name": "8704.xlsx", "filename": "8704.xlsx", "payload": b"PK\x03\x04wage"},
                    {"id": "a1", "type": "Acord", "name": "ACORD 130.pdf", "filename": "ACORD 130.pdf", "payload": b"%PDF-1.4 acord"},
                    {"id": "lr1", "type": "Loss Runs", "name": "LR 2021...", "filename": "Loss Run 2021.pdf", "payload": b"%PDF-1.4 lr1"},
                    {"id": "lr2", "type": "Loss Run", "name": "Loss Run.pdf", "filename": "Loss Run.pdf", "payload": b"%PDF-1.4 lr2-a"},
                    {"id": "lr3", "type": "LossRun", "name": "Loss Run.pdf", "filename": "Loss Run.pdf", "payload": b"%PDF-1.4 lr3-b"},
                ],
                # Page 2: 3 more Loss Runs -> total 6 Loss Runs!
                [
                    {"id": "lr4", "type": "Loss Runs", "name": "LR 2024.pdf", "filename": "Loss Run 2024.pdf", "payload": b"%PDF-1.4 lr4"},
                    {"id": "lr5", "type": "Loss Runs", "name": "LR 2025.xlsx", "filename": "Loss Run 2025.xlsx", "payload": b"PK\x03\x04lr5"},
                    {"id": "lr6", "type": "Loss Runs", "name": "LR 2026.pdf", "filename": "Loss Run 2026.pdf", "payload": b"%PDF-1.4 lr6"},
                ],
            ],
        },
        "noloss": {
            "name": "Clean Co Inc",
            "portal_id": "P-200",
            "pages": [[{"id": "o1", "type": "Others", "name": "Misc.pdf", "filename": "Misc.pdf", "payload": b"%PDF-1.4 misc"}]],
        },
        "ambig1": {"name": "Twin Corp", "portal_id": "P-301", "pages": [[]]},
        "ambig2": {"name": "Twin Corp", "portal_id": "P-302", "pages": [[]]},
        "partialco": {
            "name": "Partial Co",
            "portal_id": "P-400",
            "pages": [
                [
                    {"id": "p_ok", "type": "Loss Runs", "name": "Good.pdf", "filename": "Good LR.pdf", "payload": b"%PDF-1.4 good"},
                    # Masquerading HTML login page -> must fail validation and never be credited
                    {"id": "p_html", "type": "Loss Runs", "name": "BadHTML.pdf", "filename": "BadHTML.pdf", "payload": b"<!DOCTYPE html><html><body>Login</body></html>"},
                    # Empty 0-byte file -> must fail validation
                    {"id": "p_empty", "type": "Loss Runs", "name": "Empty.pdf", "filename": "Empty.pdf", "payload": b""},
                ]
            ],
        },
        "similar1": {"name": "Alpha Logistics LLC", "portal_id": "P-500", "pages": [[]]},
    }

    wb_path = _create_workbook(
        in_dir / "input.xlsx",
        [
            ["Surgical Solutions, LLC"],
            ["Missing Prospect XYZ"],
            ["Clean Co Inc"],
            ["Twin Corp"],
            ["Partial Co"],
            ["Alpha Logistics"],  # similar to Alpha Logistics LLC -> Needs Review, not wrong download!
            ["Surgical Solutions, LLC"],  # duplicate row -> reuse verified result, no re-download!
        ],
    )

    with _BatchIQFixtureServer(prospects) as server:
        summary = run_iq_batch(
            input_dir=in_dir,
            download_root=dl_root,
            report_dir=rep_dir,
            bots_dir=bots_dir,
            runs_dir=runs_dir,
            max_download_retries=0,
            env_override={
                "PORTAL_URL": f"{server.base_url}/",
                "PORTAL_USERNAME": "u@example.com",
                "PORTAL_PASSWORD": "SecretBatchPassword!",
            },
            on_otp_wait=_sim_otp,
            log=lambda _m: None,
        )

        by_row = {r.source_row: r for r in summary.results}

        # Row 2: Surgical Solutions, LLC -> 6/6 Completed in 6 separate subfolders
        r2 = by_row[2]
        assert r2.status == BATCH_STATUS_COMPLETED
        assert r2.available_count == 6
        assert r2.downloaded_count == 6
        assert r2.failed_count == 0
        prospect_dir = dl_root / "Surgical Solutions, LLC"
        assert prospect_dir.exists()
        subfolders = [p for p in prospect_dir.iterdir() if p.is_dir()]
        assert len(subfolders) == 6
        # ACORD and Wage were NOT downloaded
        assert "a1" not in server.download_hits
        assert "w1" not in server.download_hits

        # Row 3: Missing -> Not Found
        assert by_row[3].status == BATCH_STATUS_NOT_FOUND

        # Row 4: Clean Co Inc -> No Loss Runs (0/0/0)
        assert by_row[4].status == BATCH_STATUS_NO_LOSS_RUNS
        assert by_row[4].available_count == 0
        assert by_row[4].downloaded_count == 0
        assert by_row[4].failed_count == 0

        # Row 5: Twin Corp -> Needs Review (ambiguous)
        assert by_row[5].status == BATCH_STATUS_NEEDS_REVIEW

        # Row 6: Partial Co -> Partial (3 available, 1 verified, 2 failed HTML/empty)
        r6 = by_row[6]
        assert r6.status == BATCH_STATUS_PARTIAL
        assert r6.available_count == 3
        assert r6.downloaded_count == 1
        assert r6.failed_count == 2
        assert not (dl_root / "Partial Co" / "BadHTML" / "BadHTML.pdf").exists()
        assert not (dl_root / "Partial Co" / "Empty" / "Empty.pdf").exists()

        # Row 7: Alpha Logistics -> Needs Review (similar name, did not click Alpha Logistics LLC)
        assert by_row[7].status == BATCH_STATUS_NEEDS_REVIEW

        # Row 8: Duplicate Surgical Solutions, LLC -> reused without re-downloading!
        assert by_row[8].status == BATCH_STATUS_COMPLETED
        assert by_row[8].downloaded_count == 6
        assert server.download_hits["lr1"] == 1

        # Verify source workbook backup & updated columns
        assert summary.backup_path and Path(summary.backup_path).exists()
        wb_src = load_workbook(str(wb_path))
        ws_src = wb_src["Prospects"]
        headers = [ws_src.cell(1, c).value for c in range(1, ws_src.max_column + 1)]
        status_col = headers.index("Status") + 1
        avail_col = headers.index("Available Loss Run Count") + 1
        dl_col = headers.index("Downloaded File Count") + 1
        assert ws_src.cell(2, status_col).value == "Completed"
        assert ws_src.cell(2, avail_col).value == 6
        assert ws_src.cell(2, dl_col).value == 6
        assert ws_src.cell(6, status_col).value == "Partial"
        assert ws_src.cell(8, status_col).value == "Completed"
        wb_src.close()

        # Verify separate report workbook (Summary + Files)
        wb_rep = load_workbook(summary.report_path)
        assert set(wb_rep.sheetnames) == {"Summary", "Files"}
        assert wb_rep["Summary"].max_row == 8  # header + 7 rows
        assert wb_rep["Files"].max_row >= 10
        wb_rep.close()


def test_ten_prospects_sequential_order_and_search_clearing(tmp_path: Path) -> None:
    """Verifies Case 1: 10 prospect rows processed in order with Quote Management reset & search clear."""
    bots_dir = _make_test_iq_bot_dir(tmp_path)
    in_dir = tmp_path / "auto_excel"
    dl_root = in_dir / "downloads"
    rep_dir = in_dir / "reports"
    runs_dir = tmp_path / "runs"

    prospects: dict[str, dict[str, Any]] = {}
    excel_rows: list[list[Any]] = []
    for i in range(1, 11):
        name = f"Prospect {i:02d} LLC"
        excel_rows.append([name])
        prospects[f"p{i}"] = {
            "name": name,
            "portal_id": f"ID-{i:02d}",
            "pages": [
                [
                    {
                        "id": f"att-{i}",
                        "type": "Loss Runs",
                        "name": f"LR_{i}.pdf",
                        "filename": f"LR_{i}.pdf",
                        "payload": f"%PDF-1.4 prospect {i}".encode(),
                    }
                ]
            ],
        }

    wb_path = _create_workbook(in_dir / "ten.xlsx", excel_rows)

    with _BatchIQFixtureServer(prospects) as server:
        summary = run_iq_batch(
            workbook_path=wb_path,
            download_root=dl_root,
            report_dir=rep_dir,
            bots_dir=bots_dir,
            runs_dir=runs_dir,
            env_override={
                "PORTAL_URL": f"{server.base_url}/",
                "PORTAL_USERNAME": "u@example.com",
                "PORTAL_PASSWORD": "SecretBatchPassword!",
            },
            on_otp_wait=_sim_otp,
            log=lambda _m: None,
        )

        assert len(summary.results) == 10
        assert [r.source_row for r in summary.results] == list(range(2, 12))
        assert all(r.status == BATCH_STATUS_COMPLETED and r.downloaded_count == 1 for r in summary.results)
        assert server.quotes_visits == 10


def test_interrupted_run_resume_reuses_verified_files_and_detects_source_edits(tmp_path: Path) -> None:
    """Verifies Case 6 & Case 7 (source-row edit detection and resume without duplicates)."""
    bots_dir = _make_test_iq_bot_dir(tmp_path)
    in_dir = tmp_path / "auto_excel"
    dl_root = in_dir / "downloads"
    rep_dir = in_dir / "reports"
    runs_dir = tmp_path / "runs"

    prospects = {
        "surgical": {
            "name": "Surgical Solutions, LLC",
            "portal_id": "P-100",
            "pages": [
                [
                    {"id": f"lr{i}", "type": "Loss Runs", "name": f"LR {i}.pdf", "filename": f"LR {i}.pdf", "payload": f"%PDF-1.4 {i}".encode()}
                    for i in range(1, 5)
                ]
            ],
        }
    }
    wb_path = _create_workbook(in_dir / "resume_test.xlsx", [["Surgical Solutions, LLC"]])

    with _BatchIQFixtureServer(prospects) as server:
        # Simulate crash after 2nd attachment is downloaded & checkpointed
        seen_count = 0

        def crash_after_two(_row: int, _att: Any) -> None:
            nonlocal seen_count
            seen_count += 1
            if seen_count == 2:
                raise RuntimeError("Simulated mid-prospect crash")

        first_summary = run_iq_batch(
            workbook_path=wb_path,
            download_root=dl_root,
            report_dir=rep_dir,
            bots_dir=bots_dir,
            runs_dir=runs_dir,
            env_override={
                "PORTAL_URL": f"{server.base_url}/",
                "PORTAL_USERNAME": "u@example.com",
                "PORTAL_PASSWORD": "SecretBatchPassword!",
            },
            on_otp_wait=_sim_otp,
            on_after_attachment=crash_after_two,
            log=lambda _m: None,
        )
        # Crash was caught as row failure, leaving 2 verified files on disk
        assert server.download_hits == {"lr1": 1, "lr2": 1}

        # Resume same run_id: lr1 and lr2 must be REUSED (not re-downloaded), lr3 and lr4 downloaded!
        resumed = run_iq_batch(
            resume_run_id=first_summary.run_id,
            bots_dir=bots_dir,
            runs_dir=runs_dir,
            env_override={
                "PORTAL_URL": f"{server.base_url}/",
                "PORTAL_USERNAME": "u@example.com",
                "PORTAL_PASSWORD": "SecretBatchPassword!",
            },
            on_otp_wait=_sim_otp,
            log=lambda _m: None,
        )
        assert resumed.report_path == first_summary.report_path
        assert resumed.results[0].status == BATCH_STATUS_COMPLETED
        assert resumed.results[0].downloaded_count == 4
        assert server.download_hits == {"lr1": 1, "lr2": 1, "lr3": 1, "lr4": 1}

        # Report must have exactly 1 summary row and 4 file rows (no duplicates!)
        wb_rep = load_workbook(resumed.report_path)
        assert wb_rep["Summary"].max_row == 2
        assert wb_rep["Files"].max_row == 5
        wb_rep.close()

        # Now edit the source workbook's prospect name externally -> resume must detect and refuse!
        wb_edit = load_workbook(str(wb_path))
        wb_edit["Prospects"].cell(2, 1, value="Tampered Name LLC")
        wb_edit.save(str(wb_path))
        wb_edit.close()

        with pytest.raises(ExcelBatchConfigError, match="prospect input rows changed"):
            run_iq_batch(
                resume_run_id=first_summary.run_id,
                bots_dir=bots_dir,
                runs_dir=runs_dir,
                env_override={
                    "PORTAL_URL": f"{server.base_url}/",
                    "PORTAL_USERNAME": "u@example.com",
                    "PORTAL_PASSWORD": "SecretBatchPassword!",
                },
                log=lambda _m: None,
            )


def test_locked_source_workbook_retains_downloads_and_reports_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies Case 7: locked source workbook reports pending_lock without losing downloads/report."""
    bots_dir = _make_test_iq_bot_dir(tmp_path)
    in_dir = tmp_path / "auto_excel"
    dl_root = in_dir / "downloads"
    rep_dir = in_dir / "reports"
    runs_dir = tmp_path / "runs"

    prospects = {
        "p1": {
            "name": "Locked Test LLC",
            "portal_id": "P-900",
            "pages": [[{"id": "l1", "type": "Loss Runs", "name": "LR.pdf", "filename": "LR.pdf", "payload": b"%PDF-1.4 locked"}]],
        }
    }
    wb_path = _create_workbook(in_dir / "locked.xlsx", [["Locked Test LLC"]])

    # Simulate Excel holding an exclusive lock during source workbook atomic replace
    real_flush = SourceWorkbookUpdater.flush_pending_updates
    monkeypatch.setattr(SourceWorkbookUpdater, "flush_pending_updates", lambda self: "pending_lock")

    with _BatchIQFixtureServer(prospects) as server:
        summary = run_iq_batch(
            workbook_path=wb_path,
            download_root=dl_root,
            report_dir=rep_dir,
            bots_dir=bots_dir,
            runs_dir=runs_dir,
            env_override={
                "PORTAL_URL": f"{server.base_url}/",
                "PORTAL_USERNAME": "u@example.com",
                "PORTAL_PASSWORD": "SecretBatchPassword!",
            },
            on_otp_wait=_sim_otp,
            log=lambda _m: None,
        )

        assert summary.results[0].status == BATCH_STATUS_COMPLETED
        assert summary.results[0].source_update_status == "pending_lock"
        assert summary.pending_source_update_rows == [2]
        assert (dl_root / "Locked Test LLC" / "LR" / "LR.pdf").exists()
        assert Path(summary.report_path).exists()
        monkeypatch.setattr(SourceWorkbookUpdater, "flush_pending_updates", real_flush)

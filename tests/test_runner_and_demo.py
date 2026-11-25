"""End-to-end Playwright + LangGraph + SQLite tests for demo_portal and migrated iq_acord fixture."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

CODE_DIR = Path(__file__).resolve().parents[1] / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.runner import resume_run, run_bot
from engine.schemas import BotDefinition, RunStatus


class _LocalPortalServer:
    """In-process local HTTP fixture server supporting both Demo Portal and IQ Portal DOM flows."""

    def __init__(self, *, mode: str = "demo", duplicate_rows: bool = False) -> None:
        self.mode = mode
        self.duplicate_rows = duplicate_rows
        self.login_submits = 0
        self.download_requests = 0
        self.otp_verified = False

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

            def do_GET(self) -> None:  # noqa: N802
                if outer.mode == "demo":
                    self._handle_demo_get()
                else:
                    self._handle_iq_get()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/login-submit":
                    outer.login_submits += 1
                    self.send_response(302)
                    self.send_header("Location", "/otp")
                    self.end_headers()
                elif self.path == "/otp-verify":
                    outer.otp_verified = True
                    dest = "/documents" if outer.mode == "demo" else "/admindashboard"
                    self.send_response(302)
                    self.send_header("Location", dest)
                    self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

            def _handle_demo_get(self) -> None:
                if self.path == "/login":
                    self._send_html(
                        """
                        <html><body>
                          <h1>Demo Portal Login</h1>
                          <form method="POST" action="/login-submit">
                            <input id="demo-username" name="username" type="text" />
                            <input id="demo-password" name="password" type="password" />
                            <button id="demo-login-btn" type="submit">Log In</button>
                          </form>
                        </body></html>
                        """
                    )
                elif self.path == "/otp":
                    self._send_html(
                        """
                        <html><body>
                          <div id="otp-panel">
                            <h2>Manual OTP Required</h2>
                            <form method="POST" action="/otp-verify">
                              <input id="otp-code" name="otp" />
                              <button id="otp-submit" type="submit">Verify OTP</button>
                            </form>
                          </div>
                        </body></html>
                        """
                    )
                elif self.path == "/documents":
                    extra_row = ""
                    if outer.duplicate_rows:
                        extra_row = """
                        <tr>
                          <td>ACME LOGISTICS LLC</td>
                          <td>Policy</td>
                          <td><a class="download-link" href="/download/policy.pdf">Download</a></td>
                        </tr>
                        """
                    self._send_html(
                        f"""
                        <html><body>
                          <h1 id="documents-heading">Demo Documents</h1>
                          <table id="documents-table">
                            <thead><tr><th>Account</th><th>Doc Type</th><th>Action</th></tr></thead>
                            <tbody>
                              <tr>
                                <td>ACME LOGISTICS LLC</td>
                                <td>Internal</td>
                                <td><a class="download-link" href="/download/internal.pdf">Download</a></td>
                              </tr>
                              <tr>
                                <td>ACME LOGISTICS LLC</td>
                                <td>Policy</td>
                                <td><a class="download-link" href="/download/policy.pdf">Download</a></td>
                              </tr>
                              {extra_row}
                            </tbody>
                          </table>
                        </body></html>
                        """
                    )
                elif self.path == "/download/policy.pdf":
                    outer.download_requests += 1
                    payload = b"%PDF-1.4\n% Demo Policy Document Content\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header(
                        "Content-Disposition", 'attachment; filename="ACME Policy 2026.pdf"'
                    )
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def _handle_iq_get(self) -> None:
                if self.path == "/":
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
                elif self.path == "/otp":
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
                elif self.path == "/admindashboard":
                    self._send_html(
                        """
                        <html><body>
                          <nav class="sidebar">
                            <a href="/quotes">Quote Management</a>
                          </nav>
                          <main><h1>Admin Dashboard</h1></main>
                        </body></html>
                        """
                    )
                elif self.path == "/quotes":
                    self._send_html(
                        """
                        <html><body>
                          <nav class="sidebar"><a href="/quotes">Quote Management</a></nav>
                          <h1>Submission Lists</h1>
                          <div role="tab" aria-selected="true">Prospects</div>
                          <input placeholder="Global Search" id="global-search" oninput="filterRows(this.value)" />
                          <table>
                            <thead><tr><th>Name of Business</th><th>Edit</th></tr></thead>
                            <tbody id="prospects-body">
                              <tr>
                                <td>OTHER COMPANY LLC</td>
                                <td><a href="/prospect/other" title="Edit"><i class="fa-pencil">Edit</i></a></td>
                              </tr>
                              <tr>
                                <td>Surgical Solutions, LLC</td>
                                <td><a href="/prospect/sos" title="Edit"><i class="fa-pencil">Edit</i></a></td>
                              </tr>
                            </tbody>
                          </table>
                          <script>
                            function filterRows(q) {
                              const norm = q.toLowerCase();
                              document.querySelectorAll('#prospects-body tr').forEach(tr => {
                                tr.style.display = tr.innerText.toLowerCase().includes(norm) ? '' : 'none';
                              });
                            }
                          </script>
                        </body></html>
                        """
                    )
                elif self.path == "/prospect/sos":
                    self._send_html(
                        """
                        <html><body>
                          <h2>Prospect Name: Surgical Solutions, LLC</h2>
                          <a href="/prospect/sos/upload">3. Upload Files</a>
                        </body></html>
                        """
                    )
                elif self.path == "/prospect/sos/upload":
                    self._send_html(
                        """
                        <html><body>
                          <h2>Prospect Name: Surgical Solutions, LLC</h2>
                          <h3>File Attachments</h3>
                          <table>
                            <thead><tr><th>Download</th><th>File Name</th><th>File Type</th></tr></thead>
                            <tbody>
                              <tr>
                                <td><a href="/download/wage.xlsx" title="Download"><i class="fa-cloud-download">DL</i></a></td>
                                <td>8704.xlsx</td>
                                <td>Wage By Class Code</td>
                              </tr>
                              <tr>
                                <td><a href="/download/loss1.pdf" title="Download"><i class="fa-cloud-download">DL</i></a></td>
                                <td>Surgical_Solutions_...</td>
                                <td>Loss Runs</td>
                              </tr>
                              <tr>
                                <td><a href="/download/other.pdf" title="Download"><i class="fa-cloud-download">DL</i></a></td>
                                <td>EPLI - Surgical Solu...</td>
                                <td>Others</td>
                              </tr>
                              <tr>
                                <td><a href="/download/loss2.pdf" title="Download"><i class="fa-cloud-download">DL</i></a></td>
                                <td>ADP WC Loss Run 3...</td>
                                <td>Loss Runs</td>
                              </tr>
                            </tbody>
                          </table>
                        </body></html>
                        """
                    )
                elif self.path == "/download/loss1.pdf":
                    outer.download_requests += 1
                    payload = b"%PDF-1.4\n% Surgical Solutions Loss Run 1\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header(
                        "Content-Disposition", 'attachment; filename="Surgical Solutions Loss Run 1.pdf"'
                    )
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path == "/download/loss2.pdf":
                    outer.download_requests += 1
                    payload = b"%PDF-1.4\n% ADP WC Loss Run 3 Years\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header(
                        "Content-Disposition", 'attachment; filename="ADP WC Loss Run 3 Years.pdf"'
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

    def __enter__(self) -> _LocalPortalServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_demo_portal_end_to_end_otp_no_openai_and_resume_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure ready bot runs with zero OpenAI API key or OpenAI requests
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    download_root = tmp_path / "downloads"
    runs_dir = tmp_path / "runs"
    checkpoint_db = tmp_path / "checkpoints.sqlite"
    secret_pw = "UltraSecretDemoPass999!"

    with _LocalPortalServer(mode="demo") as server:
        def simulate_manual_otp(page: Any) -> None:
            page.fill("#otp-code", "123456")
            page.click("#otp-submit")

        record = run_bot(
            "demo_portal",
            input_overrides={
                "portal_base_url": server.base_url,
                "download_root": str(download_root),
            },
            headless_override=True,
            env_override={"DEMO_USERNAME": "demo_user", "DEMO_PASSWORD": secret_pw},
            checkpoint_db_path=checkpoint_db,
            runs_dir=runs_dir,
            on_otp_wait=simulate_manual_otp,
            log=lambda _msg: None,
        )

        assert record.status == RunStatus.COMPLETED
        assert server.login_submits == 1, "OTP resume must not resubmit login credentials"
        assert server.download_requests == 1

        expected_file = download_root / "ACME Policy 2026" / "ACME Policy 2026.pdf"
        assert expected_file.exists()
        assert record.output_paths == [str(expected_file.resolve())]

        # Verify no secrets leaked into run.json or SQLite checkpoints
        run_json_text = (runs_dir / "demo_portal" / record.run_id / "run.json").read_text(
            encoding="utf-8"
        )
        assert secret_pw not in run_json_text

        conn = sqlite3.connect(str(checkpoint_db))
        try:
            raw_dump = "".join(str(row) for row in conn.execute("SELECT * FROM checkpoints").fetchall())
            assert secret_pw not in raw_dump
        finally:
            conn.close()

        # Verify resuming a completed run does not repeat the download
        resumed = resume_run(
            record.run_id,
            runs_dir=runs_dir,
            checkpoint_db_path=checkpoint_db,
            env_override={"DEMO_USERNAME": "demo_user", "DEMO_PASSWORD": secret_pw},
            log=lambda _msg: None,
        )
        assert resumed.status == RunStatus.COMPLETED
        assert server.download_requests == 1

        # Verify profile mismatch is rejected on resume
        with pytest.raises(ValueError, match="Refusing to mix credentials"):
            resume_run(
                record.run_id,
                profile_id="iq_default",
                runs_dir=runs_dir,
                checkpoint_db_path=checkpoint_db,
                log=lambda _msg: None,
            )


def test_demo_portal_ambiguous_rows_stop_with_needs_input(tmp_path: Path) -> None:
    download_root = tmp_path / "downloads"
    runs_dir = tmp_path / "runs"
    checkpoint_db = tmp_path / "checkpoints.sqlite"

    with _LocalPortalServer(mode="demo", duplicate_rows=True) as server:
        def simulate_manual_otp(page: Any) -> None:
            page.fill("#otp-code", "123456")
            page.click("#otp-submit")

        record = run_bot(
            "demo_portal",
            input_overrides={
                "portal_base_url": server.base_url,
                "download_root": str(download_root),
            },
            headless_override=True,
            env_override={"DEMO_USERNAME": "demo_user", "DEMO_PASSWORD": "demo_password"},
            checkpoint_db_path=checkpoint_db,
            runs_dir=runs_dir,
            on_otp_wait=simulate_manual_otp,
            log=lambda _msg: None,
        )

        assert record.status == RunStatus.NEEDS_INPUT
        assert record.needs_input_message is not None
        assert "Multiple table rows matched" in record.needs_input_message
        assert server.download_requests == 0


def test_migrated_iq_acord_flow_against_local_iq_fixture(tmp_path: Path) -> None:
    """Tests the migrated iq_acord workflow & adapters end-to-end against a local IQ DOM fixture."""
    project_root = Path(__file__).resolve().parents[1]
    src_bot_dir = project_root / "bots" / "iq_acord"
    tmp_bots_dir = tmp_path / "bots"
    iq_dir = tmp_bots_dir / "iq_acord"
    iq_dir.mkdir(parents=True)

    # Copy iq_acord workflow verbatim and allow 127.0.0.1 in the test copy of bot.json
    wf_text = (src_bot_dir / "workflow.v1.json").read_text(encoding="utf-8")
    (iq_dir / "workflow.v1.json").write_text(wf_text, encoding="utf-8")

    bot_data = json.loads((src_bot_dir / "bot.json").read_text(encoding="utf-8"))
    bot_data["allowed_domains"] = ["127.0.0.1", "iq.wcinsnow.com"]
    bot_data["headless"] = True
    bot_data["timeouts"] = {
        "element_timeout_ms": 10000,
        "navigation_timeout_ms": 15000,
        "otp_timeout_ms": 15000,
    }
    (iq_dir / "bot.json").write_text(json.dumps(bot_data, indent=2), encoding="utf-8")

    download_root = tmp_path / "downloads"
    runs_dir = tmp_path / "runs"
    checkpoint_db = tmp_path / "checkpoints.sqlite"

    with _LocalPortalServer(mode="iq") as server:
        def simulate_manual_otp(page: Any) -> None:
            page.fill("#otp-code", "654321")
            page.click("#otp-submit")

        record = run_bot(
            "iq_acord",
            input_overrides={"download_root": str(download_root)},
            bots_dir=tmp_bots_dir,
            env_override={
                "PORTAL_URL": f"{server.base_url}/",
                "PORTAL_USERNAME": "iq_user@example.com",
                "PORTAL_PASSWORD": "IqSecretPassword!",
            },
            checkpoint_db_path=checkpoint_db,
            runs_dir=runs_dir,
            on_otp_wait=simulate_manual_otp,
            log=lambda _msg: None,
        )

        assert record.status == RunStatus.COMPLETED, f"IQ fixture run failed: {record.error}"
        assert server.login_submits == 1
        assert server.download_requests == 2
        file1 = (
            download_root / "Surgical Solutions Loss Run 1" / "Surgical Solutions Loss Run 1.pdf"
        )
        file2 = download_root / "ADP WC Loss Run 3 Years" / "ADP WC Loss Run 3 Years.pdf"
        assert file1.exists()
        assert file2.exists()
        assert len(record.output_paths) == 2

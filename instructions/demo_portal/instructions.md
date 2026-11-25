# Local Demo Portal (`demo_portal`) — DEMO Fixture Instructions

> **DEMO ONLY**: This bot targets an in-process local test HTTP fixture (`http://127.0.0.1`) used by `tests/test_runner_and_demo.py`. It is not a real external website.

## Purpose
Demonstrates a second portal workflow running on the exact same shared engine (`navigate`, `fill`, `click`, `wait_for_manual_otp`, `verify`, `download` with `row_scope`) without any site-specific Python adapter code.

## Process Steps
1. Open `{input.portal_base_url}/login`.
2. Fill `{profile.username}` and `{profile.password}` and click **Log In**.
3. Wait for manual OTP verification until `#documents-heading` is visible.
4. Verify `{input.record_name}` is visible on the page.
5. Download the document in `#documents-table` scoped to the unique row matching `{input.record_name}` (excluding `Internal` rows) and save it under `{input.download_root}`.

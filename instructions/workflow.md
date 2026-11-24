# IQ Portal ACORD Download Workflow

## Overview and Scope

This automation uses Python and Playwright (synchronous API, visible Chromium) to log into the IQ portal (`https://iq.wcinsnow.com/`), navigate to a single prospect record (`SOS TOWING INC`), open its **Upload Files** step, and download its **ACORD** document.

**Read-only navigation and download only:**
- Opens the prospect record via its **Edit** (pencil) icon to reach the workflow steps.
- Does **not** modify or save any fields, change statuses, upload files, delete files, submit, clone, or send emails.

## Folder Structure

Code and instructions live in `c:\Users\c1755\automation webcore`, while downloaded documents are saved separately under `DOWNLOAD_ROOT` (`C:\Users\c1755\Documents\automation folder`):

```text
C:\Users\c1755\automation webcore\
├── code\
│   ├── main.py
│   ├── requirements.txt
│   ├── .env.example
│   ├── .env                  (local only, git-ignored)
│   └── .gitignore
└── instructions\
    └── workflow.md

C:\Users\c1755\Documents\automation folder\
└── <actual-filename-without-extension>\
    └── <actual-filename-with-extension>
```

Example: if the downloaded file's actual suggested filename is `Example.pdf`, it is saved to:

```text
C:\Users\c1755\Documents\automation folder\Example\Example.pdf
```

If that file already exists, a timestamp suffix (`_YYYYMMDD_HHMMSS`) is added to the saved filename instead of overwriting it.

## Exact Navigation Flow

1. **Login & Manual OTP Verification**
   - Opens `PORTAL_URL` (`https://iq.wcinsnow.com/`) in a visible Chromium window.
   - Enters `PORTAL_USERNAME` and `PORTAL_PASSWORD` and clicks the login button.
   - Prints a prompt asking you to check Outlook for the OTP and complete verification manually in the same browser window.
   - Waits up to `OTP_TIMEOUT_MS` (default 5 minutes) for the authenticated sidebar (`Quote Management`) to appear, then continues automatically without requiring terminal confirmation.
2. **Open Quote Management**
   - Clicks **Quote Management** in the left sidebar.
   - Waits for **Submission Lists**, the **Prospects** tab, and the table's **Global Search** input.
   - Ensures the **Prospects** tab is active.
3. **Search for the Prospect**
   - Enters `PROSPECT_SEARCH` (`SOS Towing`) in the table's **Global Search** field (not the header magnifying-glass icon).
   - Waits for filtering and matches the row whose **Name of Business** equals `EXPECTED_PROSPECT_NAME` (`SOS TOWING INC`), ignoring case and extra whitespace.
   - Stops with a clear message if 0 rows match or if multiple rows match.
4. **Open the Prospect Record**
   - Clicks the pencil icon in the **Edit** column of the matched row only.
   - Waits until the page confirms `Prospect Name: SOS TOWING INC`.
5. **Open Upload Files**
   - Clicks step 3 (**Upload Files**) in the prospect workflow bar.
   - Waits for **File Attachments** and scrolls to the existing attachments table.
   - Leaves the upload form fields and action buttons untouched.
6. **Locate and Download the ACORD Form**
   - Finds the attachment row matching `DOCUMENT_KEYWORD` (`ACORD`) using File Type and full filename metadata, excluding unrelated rows such as `Supplemental`.
   - Stops and lists choices if multiple ACORD rows match.
   - Clicks the cloud download icon in the **Download** column of the matched row only.
   - Uses Playwright's download handler to wait for the transfer to finish, saves the file to the filename-based folder under `DOWNLOAD_ROOT`, and validates that the file exists, is nonempty, and is not an HTML login/error page.

## Configuration (`.env`)

Edit `C:\Users\c1755\automation webcore\code\.env` locally (never commit this file):

| Variable | Default / Example | Description |
| --- | --- | --- |
| `PORTAL_URL` | `https://iq.wcinsnow.com/` | IQ portal base URL |
| `PORTAL_USERNAME` | *(local only)* | Portal login email |
| `PORTAL_PASSWORD` | *(local only)* | Portal login password |
| `PROSPECT_SEARCH` | `SOS Towing` | Search term entered in Global Search |
| `EXPECTED_PROSPECT_NAME` | `SOS TOWING INC` | Exact business name to match |
| `DOCUMENT_KEYWORD` | `ACORD` | Keyword used to identify the target attachment |
| `DOWNLOAD_ROOT` | `C:\Users\c1755\Documents\automation folder` | Root folder for downloaded document folders |
| `ELEMENT_TIMEOUT_MS` | `60000` | Max wait for element actions (60s) |
| `NAVIGATION_TIMEOUT_MS` | `120000` | Max wait for navigation & download initiation (120s) |
| `OTP_TIMEOUT_MS` | `300000` | Max wait for manual OTP verification (5 min) |

## Windows Setup and Run Instructions

Open PowerShell and run the following commands (paths containing spaces are quoted):

1. **Create and activate a Python 3.11 virtual environment**
   ```powershell
   & "C:\Program Files\Python311\python.exe" -m venv "C:\Users\c1755\automation webcore\code\.venv"
   & "C:\Users\c1755\automation webcore\code\.venv\Scripts\Activate.ps1"
   ```

2. **Install Python dependencies**
   ```powershell
   pip install -r "C:\Users\c1755\automation webcore\code\requirements.txt"
   ```

3. **Install Playwright Chromium browser**
   ```powershell
   playwright install chromium
   ```

4. **Configure `.env`**
   Open `"C:\Users\c1755\automation webcore\code\.env"` and enter your `PORTAL_USERNAME` and `PORTAL_PASSWORD`.

5. **Run the automation**
   ```powershell
   python "C:\Users\c1755\automation webcore\code\main.py"
   ```

   When the portal prompts for OTP, check Outlook and enter the code directly in the open Chromium window. The script will continue automatically once the dashboard loads.

## Selector Verification Status

Live DOM inspection of `https://iq.wcinsnow.com/` was not available during initial authoring (Chrome remote debugging was not enabled and authenticated screens require live login + OTP). The selectors in `main.py` are **unverified** semantic candidates covering:
- Login email/password inputs and submit button
- Left sidebar `Quote Management` item
- `Submission Lists`, `Prospects` tab, and table `Global Search` input
- Row-scoped `Edit` (pencil) icon
- Step 3 `Upload Files` workflow item and `File Attachments` table
- Row-scoped `Download` (cloud) icon and loading overlays

If any step times out on the first live run, inspect the relevant element HTML in DevTools and update the corresponding selector list at the top of `main.py`.

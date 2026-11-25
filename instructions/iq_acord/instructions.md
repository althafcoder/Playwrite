# IQ Portal ACORD Download (`iq_acord`) — Process Instructions

## Scope
- Website: `https://iq.wcinsnow.com/` (allowed domain: `iq.wcinsnow.com`)
- Authorized actions: read-only navigation and ACORD document download only.
- Prohibited actions: do not modify or save fields, upload files, delete files, submit, clone, change statuses, or send email.
- OTP handling: manual Outlook OTP verification in the visible browser window. Do not add Outlook access.

## Process Steps
1. Open `https://iq.wcinsnow.com/` (`{profile.portal_url}`).
2. Enter `{profile.username}` and `{profile.password}` and submit login.
3. Keep the visible browser open while the user reads the Outlook OTP and completes verification manually. Detect `Quote Management` in the sidebar and continue automatically without terminal confirmation.
4. Click **Quote Management** in the left sidebar, wait for **Submission Lists**, ensure the **Prospects** tab is active, and wait for the table's **Global Search** input.
5. Enter `{input.prospect_search}` (default: `Surgical Solutions, LLC`) into the table's **Global Search** input (not the header search icon). Match the unique row whose **Name of Business** equals `{input.expected_prospect_name}` (default: `Surgical Solutions, LLC`), ignoring case and extra whitespace. Stop with `needs_input` if 0 or multiple rows match.
6. Click the **Edit** (pencil) icon scoped to the matched row only, and confirm the heading `Prospect Name: {input.expected_prospect_name}`.
7. Click step 3 (**Upload Files**) in the prospect workflow bar and wait for **File Attachments**.
8. Locate **all** attachment rows whose **File Type** column matches `{input.document_keyword}` (default: `Loss Runs`; matches both `Loss Run` and `Loss Runs`, excluding unrelated types such as `Wage By Class Code` and `Others`). For each matched row, scroll it into view and click the **Download** (cloud) icon in that row's `Download` column only.
9. Save every completed download to `{input.download_root}\<actual-filename-without-extension>\<actual-filename-with-extension>` using Windows-safe naming, existing-file timestamp protection, and non-empty / non-HTML validation.

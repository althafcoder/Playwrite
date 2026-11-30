# IQ Portal Excel Batch Loss-Run Download (`iq_acord`) — Process Instructions

## Scope
- Website: `https://iq.wcinsnow.com/` (allowed domain: `iq.wcinsnow.com`)
- Authorized actions: read-only navigation and downloading all **Loss Runs** attachments for each prospect listed in the input Excel workbook.
- Prohibited actions: do not modify or save portal fields, upload files, delete files, submit, clone, change statuses, or send email.
- OTP handling: manual Outlook OTP verification in the visible browser window. Do not add Outlook access.

## Excel Input & Output Paths
- Input directory: `C:\Users\c1755\Documents\auto_excel` (or explicit `--workbook <path.xlsx>`)
- Prospect column: `Prospect Name` (optional `Prospect ID` / `Quote ID` columns for disambiguation)
- Download root: `C:\Users\c1755\Documents\auto_excel\downloads\<safe prospect name>\<safe filename without ext>\<safe filename with ext>`
- Report directory: `C:\Users\c1755\Documents\auto_excel\reports\iq_acord_loss_runs_<timestamp>_<run_id>.xlsx`

## Repeated Batch Flow
1. Validate the input `.xlsx` workbook, worksheet, `Prospect Name` header, and output folders before opening the browser.
2. Open `https://iq.wcinsnow.com/`, submit credentials from the `iq_default` account profile (`code/.env`), and wait for manual Outlook OTP verification until `Quote Management` is visible.
3. For each nonblank prospect row in workbook order:
   - Open **Quote Management** → **Prospects** tab.
   - Clear **Global Search**, enter the current Excel prospect name, and wait for results to settle.
   - Match the unique business name (ignoring case, extra whitespace, and trailing `.` without stripping words or legal suffixes). Record `Not Found` or `Needs Review` if missing/ambiguous.
   - Click the row-scoped **Edit** (pencil) icon, confirm `Prospect Name`, and open step 3 (**Upload Files**).
   - Enumerate all **Loss Runs** attachments across all pages (preferring `File Type` / category; excluding ACORD/Supplemental/Others; flagging unclear rows as `Needs Review`).
   - Download, verify (non-empty, non-HTML), and save each file into its own subfolder under the prospect folder.
   - Update the source workbook row (after timestamped backup) and separate report (`Summary` + `Files` sheets) before moving to the next prospect.

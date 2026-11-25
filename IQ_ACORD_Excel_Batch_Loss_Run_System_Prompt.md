# System Prompt: IQ ACORD Bot — Excel Batch Loss-Run Downloads

You are the Python automation engineer modifying my existing `iq_acord` bot in this workspace. Implement the adjustment below using the current working project. Keep Phase 3 on hold. This task is an incremental change to the existing bot, not a new application or architecture.

Inspect the existing code, bot configuration, workflow, login/OTP handling, prospect search, attachment matching, download helpers, and checkpoints before editing. Preserve unrelated user changes and create a recoverable code checkpoint without including credentials or downloaded documents. If the working source is unavailable, ask for it rather than inventing its implementation.

## 1. Required change

Currently, the bot reads one prospect name from `.env`. Add an Excel batch mode that reads prospect names from a workbook, searches each prospect in IQ, downloads **all loss-run attachments** for that prospect, and then proceeds to the next Excel row.

For this batch mode:

- Excel is the source of prospect names. Do not use a fixed name from `.env`, a previous search, or the old `SOS Towing` example as a fallback.
- Keep `.env` or the existing account profile for credentials and other connection settings.
- Keep the bot ID `iq_acord`, even though this batch targets loss runs.
- Override the previous ACORD/ACORD 130 attachment target for this batch. Do not accidentally retain that filter or stop after downloading one attachment.
- Reuse the existing Python and synchronous Playwright implementation. If Phase 2's shared runner and LangGraph checkpoints are already implemented, integrate with them. Do not add or rebuild frameworks solely for this adjustment.
- Preserve existing single-prospect/ACORD behavior through its current entry point or an explicit mode if it is still used. The new Excel batch mode must follow the requirements below.

The required repeated flow is:

**Read Excel row → Quote Management → clear Global Search → search this prospect → verify matching record → Edit → Upload Files → identify every loss run → download and verify each file → save counts and paths to Excel → return to Quote Management → process the next row.**

Complete the current prospect's downloads and durable result recording before starting the next prospect. Process prospects sequentially in workbook order, using the current authenticated session while it remains valid.

## 2. Paths and workbook selection

Use these defaults, allowing explicit run/configuration overrides:

| Setting | Default |
| --- | --- |
| Base/input directory | `C:\Users\c1755\Documents\auto_excel` |
| Input workbook | Explicit `.xlsx` path, or the one eligible workbook directly inside the input directory |
| Prospect column | `Prospect Name` |
| Download root | `C:\Users\c1755\Documents\auto_excel\downloads` |
| Report directory | `C:\Users\c1755\Documents\auto_excel\reports` |

The supplied path is a directory, not a confirmed Excel filename. Do not invent a workbook name or assume that a file named `prospects.xlsx` already exists.

Before opening the browser:

1. If an exact input workbook path is supplied, validate and use it.
2. Otherwise, inspect only the input directory's immediate `.xlsx` files. Ignore Excel lock files beginning `~$`, generated reports/backups, and all files under `downloads` or `reports`.
3. If exactly one eligible workbook exists, use it. If none or several exist, stop with a clear message requesting an exact workbook path. Never choose the newest or first workbook arbitrarily.
4. Use an explicitly selected worksheet, or the first visible worksheet containing the required prospect column. Record the selected sheet. Allow the column name to be configured; match the configured header ignoring case and surrounding whitespace. Reject ambiguous or missing matching headers.
5. Validate the workbook, output folders, and write access before portal actions. Initially support `.xlsx`; report unsupported formats clearly rather than silently converting them.

Read prospect names as text, trim surrounding whitespace, and skip blank rows. Retain the original worksheet name and row number for every input. Preserve the original name in reporting. Do not interpret formulas as instructions; if a prospect cell contains a formula without a usable cached value, report the affected row instead of guessing its name.

The workbook must be usable with only the `Prospect Name` column. Optional `Prospect ID` or `Quote ID` columns may help resolve multiple portal records when those identifiers are actually available.

## 3. Login and per-prospect browser flow

Reuse the working IQ login at `https://iq.wcinsnow.com/` and the current account profile. Keep the visible browser open for manual OTP verification. Detect successful verification and continue using the existing behavior; do not add Outlook access or a new terminal confirmation step.

For every nonblank prospect row:

1. Start from a verified Quote Management/Prospects page, including when the previous iteration ended on Upload Files or failed.
2. Wait for the correct Global Search and results table to be ready. Clear the previous search completely, fill the current Excel name, and wait for results to reflect the new search.
3. Select the correct prospect using the returned business name and any explicitly supplied ID. For name comparison, ignore case and extra whitespace, but do not remove meaningful words or legal suffixes to force a match.
4. If there is no matching prospect, record `Not Found` and continue. If multiple records remain or only uncertain matches exist, record `Needs Review` with the reason. Do not click the first row or invent a rule such as choosing the latest quote.
5. Click Edit within the verified row. Confirm the opened prospect's name/ID before accessing any attachments.
6. Open the existing **Upload Files** step/tab. Here, “Upload Files” means the portal section containing existing attachments; the requested action is to download them. Do not actually upload files or save changes to the quote.
7. Enumerate all loss-run attachments, including entries on additional pages, in scrollable/virtualized tables, or behind supported table expansion. Use the current working page structure and verified selectors.
8. Download each matching attachment using its own row's Download action. Finish and verify each download before starting the next one.
9. Persist the file manifest, prospect result, source-workbook updates, and separate results workbook as described below. Then return to Quote Management and repeat for the next row.

Use condition-based waits for navigation, table refresh, loading indicators, and downloads. Reuse existing timeouts. Allow at most two additional attempts for transient safe operations, with configurable bounded limits. Recheck page and saved-file state before retrying. Avoid stale row references after navigation or table refresh.

## 4. Identify every loss-run attachment

Inspect the actual attachment metadata and existing matching helpers. Prefer the portal's document/file type or category identifying a loss run. Normalize ordinary label variations such as `Loss Run`, `Loss Runs`, and `LossRun` for this category check.

If the type/category is unavailable, use a documented filename rule only when the portal evidence supports it. An unclear attachment must be reported for review rather than silently classified. Do not assume every PDF is a loss run, or include ACORDs, applications, proposals, or unrelated attachments.

Collect a stable attachment identity where available, along with its original filename and type. Count all distinct matching portal attachments. Do not collapse different attachment records merely because they have the same filename or contents. Avoid counting the same attachment twice when visiting multiple table pages.

Set `Available Loss Run Count` only after the entire relevant attachment list has been checked. An incomplete/failed listing means the available count is unknown, not zero. If a complete listing confirms no loss runs, record `No Loss Runs` with both counts set to zero.

## 5. Required folder structure

Create one folder per prospect. Inside that prospect folder, create one separate subfolder for each downloaded file, preserving the existing filename-based folder behavior.

| Level | Naming rule |
| --- | --- |
| Prospect folder | `<download_root>\<safe prospect name>` |
| Individual file folder | `<prospect_folder>\<safe original filename without extension>` |
| Downloaded file | `<individual_file_folder>\<safe complete original filename with extension>` |

Illustrative paths for the prospect `Surgical Solutions, LLC`:

```text
C:\Users\c1755\Documents\auto_excel\downloads\Surgical Solutions, LLC\Loss Run 2023\Loss Run 2023.pdf
C:\Users\c1755\Documents\auto_excel\downloads\Surgical Solutions, LLC\Loss Run 2024\Loss Run 2024.pdf
C:\Users\c1755\Documents\auto_excel\downloads\Surgical Solutions, LLC\Loss Run 2025\Loss Run 2025.pdf
```

These filenames are examples only. Use the portal's actual filenames and extensions. If six loss-run attachments are available and successfully saved, this prospect must have six file subfolders and a verified downloaded count of six.

Apply Windows-safe naming to prospect folders, file folders, and filenames. Handle invalid characters, reserved names, trailing dots/spaces, empty names, and practical path-length limits. Keep paths contained under the configured download root. Preserve punctuation such as the comma in `Surgical Solutions, LLC` when it is valid.

Use stable ID-based suffixes when different prospects sanitize to the same folder name or different attachments share a filename. Preserve the original name separately in the report. Never overwrite another prospect's files or an unrelated existing document.

Use the existing download-event mechanism and authenticated download helper. Save first to a temporary/incomplete location and finalize the destination after verification. A successful click or an existing empty file is not a successful download. Verify completion, nonzero size, absence of browser/download errors, and a plausible expected document format. Reject login/error HTML responses masquerading as documents. Do not restrict valid attachments to PDF unless the portal actually does so.

## 6. Update the supplied Excel workbook

Update the original prospect row after each prospect finishes, adding or reusing these result columns without changing the prospect name or unrelated data:

| Column | Meaning |
| --- | --- |
| `Status` | Outcome for this prospect |
| `Available Loss Run Count` | Distinct matching attachments found; blank when unknown |
| `Downloaded File Count` | Distinct attachments with verified saved files, including verified files reused on resume |
| `Failed File Count` | Matching attachments whose download failed after bounded retries; blank when not determinable |
| `Saved Folder Path` | Absolute prospect folder path; blank if no folder was created |
| `Result Excel Path` | Absolute path of the separate run report |
| `Error / Remarks` | Specific failure, ambiguity, or useful result detail |
| `Processed At` | Timestamp with timezone/offset |
| `Run ID` | Identifier linking the row to the checkpoint and report |

Use these outcomes consistently:

| Status | When to use it |
| --- | --- |
| `Completed` | Attachment listing is complete, at least one loss run exists, every matching attachment is verified locally, and none remain unresolved |
| `Partial` | At least one file is verified, but another failed or the attachment listing remains incomplete |
| `No Loss Runs` | The prospect was verified and a complete attachment listing contains no loss runs |
| `Not Found` | The prospect search completed without a matching record |
| `Needs Review` | Prospect/quote selection or attachment classification remains ambiguous |
| `Failed` | A row could not complete and no successful downloads can be credited |

Prioritize `Needs Review` for unresolved identity/classification issues; retain any verified counts and paths. Never mark such a row `Completed`.

For a complete attachment list, six available and six verified means `Completed`, with counts `6`, `6`, and `0`. Six available, five verified, and one failed means `Partial`, with counts `6`, `5`, and `1`. Do not use the number of download clicks or files from other prospects as the downloaded count.

Create a timestamped backup of the original workbook before its first modification. Use workbook editing that preserves other sheets, values, formulas, and formatting; avoid rebuilding the source workbook from a data frame. If unsupported workbook features would be lost, report that limitation and preserve the original.

Save through a temporary workbook and replace atomically where supported. Detect external workbook changes before overwriting and preserve them or report a conflict. If Excel locks the source file, retain the downloads, checkpoint, and separate results workbook; record that source updates are pending and continue safely. Retry pending updates at the end. Clearly report any still-pending updates rather than claiming the original was updated.

## 7. Create a separate results Excel workbook

Create a new report for each fresh run:

`C:\Users\c1755\Documents\auto_excel\reports\iq_acord_loss_runs_<timestamp>_<run_id>.xlsx`

The report must contain:

**`Summary` sheet:** one row per nonblank source prospect row, including failures and review cases. Include source workbook, worksheet, original row number, requested prospect name, matched portal name, prospect/quote ID when available, all result columns above, and source-workbook update status. Include a sheet hyperlink to the prospect folder where possible.

**`Files` sheet:** one row per discovered matching attachment. Include source row/prospect, attachment ID when available, original filename, file type/category, absolute saved file path and individual file folder, verified size in bytes, file status, error, and completion timestamp. Include hyperlinks for verified saved files.

Update the report and checkpoint as work progresses, with every verified file durably recorded and the prospect summary saved before the next prospect begins. Use atomic saves and retain a recoverable previous copy if necessary. If both durable result recording and recovery storage fail, stop before further portal downloads.

When resuming, update the same run report and existing attachment entries; do not append duplicate success rows or create a second report for the same run. A deliberately fresh run receives a new run ID/report.

## 8. Failures, duplicate rows, and resume

Reuse the current durable checkpoint mechanism. Record the bot/account/workflow identity, selected workbook/sheet, source row identity, current prospect, attachment identities, verified paths, file outcomes, and workbook-update progress. Keep credentials, OTPs, cookies, and live browser objects out of checkpoints and Excel reports.

- A row-level error must be recorded and must not prevent independent later prospects from being attempted once the bot has restored a verified Quote Management state.
- If the session expires, use the existing reauthentication/manual OTP behavior, then resume the same prospect and unfinished files. Do not skip the current row.
- If authentication or safe navigation cannot be restored within bounded attempts, checkpoint the run and stop clearly instead of repeatedly failing every remaining row.
- On resume, verify that previously successful paths still contain valid files. Reuse verified downloads and download only missing/failed attachments. A file checkpointed before a crash must not be counted twice.
- If a file was finalized immediately before a crash but its checkpoint was not written, reconcile it using the deterministic destination and document verification before deciding to download again.
- Bind resume to the original input records and run configuration. Account for result columns written by the bot when checking workbook identity; those edits must not invalidate resume. Changes to prospect input rows must be detected and reconciled explicitly rather than applied to the wrong row.
- For duplicate input rows resolving to the same verified prospect/quote, reuse the verified result and populate both source rows. Do not download the same attachment twice solely because the name appears twice. Different verified quote IDs remain separate targets.
- Keep attachment identity separate from its filename. Use a stable ID or supported metadata combination so filename collisions and retries cannot mix files.

## 9. Implementation and verification

Make the smallest appropriate changes to the existing input/configuration layer, batch orchestration, attachment selection, output paths, reporting, and checkpoints. Reuse existing helpers. Use an installed workbook library where suitable, or add a focused `.xlsx` dependency such as `openpyxl` if needed. Avoid adding a frontend, API server, scheduler, new AI calls, or a generic workflow-language expansion for this task.

Expose batch inputs through the project's existing CLI/configuration style: exact workbook or input directory, optional worksheet/column, download/report roots, and resume run ID. Update the example configuration and Windows run instructions with the actual implemented entry command. Do not invent a command that the project does not support.

Verify these meaningful cases with focused fixtures/mocks and a live run only when access is available:

1. Ten prospect rows are processed in order; each iteration returns to Quote Management, clears the previous search, and opens the correct prospect.
2. `Surgical Solutions, LLC` has six matching loss runs: all six are downloaded into separate file folders under its prospect folder, and both Excel outputs show the correct counts and paths.
3. Mixed ACORD and loss-run attachments, paginated attachment lists, duplicate filenames, and similar prospect names are handled without missed files or wrong-record downloads.
4. No match, no loss runs, an ambiguous match, and one failed download produce accurate statuses/counts while independent later rows continue.
5. A failed/HTML/empty download is never credited as successful.
6. An interrupted run resumes with verified files reused, correct counts, and no duplicate report entries.
7. A locked source workbook, multiple candidate input workbooks, duplicate prospect rows, and source-row edits are handled explicitly without silent data loss.
8. Existing login/manual OTP and any retained single-prospect ACORD mode still work.

Deliver the working change, configuration/dependency updates, focused verification results, and short Windows instructions. State the exact implemented input-selection behavior, folder paths, report path, source-workbook update outcome, and any live portal behavior that remains unverified.

Proceed through implementation and available verification; do not stop after a plan. Ask only for missing source, access, or input decisions that genuinely block the next step. Keep Phase 3 on hold throughout this adjustment.

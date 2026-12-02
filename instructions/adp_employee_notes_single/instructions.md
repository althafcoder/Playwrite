# ADP Employee Notes — Single Employee (`adp_employee_notes_single`)

## User Instructions (Verbatim)

Build a bot named `adp_employee_notes_single` to export Employee Notes for one employee from ADP Workforce Now.

- **Website:** `https://workforcenow.adp.com/theme/admin.html#/home`
- **Employee search identifier:** `14ZOX2C1E`
- **People filter:** `all employees`
- **Display results:** `By Position`
- **Default save folder:** `C:\Users\c1755\Documents\ADP_Employee_Notes`

Use the ADP account credentials configured locally (`ADP_USERNAME`, `ADP_PASSWORD` in `code/.env`). Keep the password and OTP out of the instruction, JSON, logs, and exported documents. If the site requests verification, keep the browser open while the user completes it manually, then continue automatically.

Process only this employee. First complete this single-employee flow successfully. Do not implement Excel-driven employee processing yet. Loop through all notes belonging to this employee.

1. Open the website and sign in using the configured account. Wait for the main navigation.
2. Click **People**, then **Employee Notes** under Personal Information.
3. Open **Select a filter to search for people** and select **all employees**. Do not create or edit saved filters.
4. Click **Search for people**. In the dialog, select **By Position** under **Display Results**. Clear the dialog's search field, type `14ZOX2C1E` exactly, and trigger the search. The reference field is labeled **Search by name**; do not use the notes-list search or the global **Search for anything** box.
5. Wait for the current query's results and click the correct employee-name link. If the live dialog requires **Use this filter** after selection, complete that step. If no result exists, report `Not Found`. If several records remain, ask for the information needed to select the correct employee.
6. Confirm the selected employee from the live result and employee card. Remember the employee name and Position ID when available. The search identifier and Position ID may be different fields. The people, names, and IDs shown in screenshots are layout examples; do not export those employees instead of `14ZOX2C1E`.
7. Find the notes table with **Subject**, **Description**, **Created On**, and **Created By**. Process every note, including additional pages or scrollable rows. Do not count only the initially visible rows.
8. Before opening a note, retain its **Subject**, **Created On**, **Created By**, and note identity from that same row. Click the description link inside that row to open **Details**. Confirm the employee and subject before exporting.
9. Extract the complete text inside the opened **Description** box. Preserve its wording, punctuation, and line breaks. Export the full Description verbatim. Do not use the shortened table preview, summarize the text, or correct its grammar. Distinguish an actually blank Description from an extraction failure.
10. Take a screenshot of the actual **Details** panel showing the employee context, Subject, and Description. Convert the screenshot image into a real PDF. For long descriptions hidden by internal scrolling, capture readable sections and put them into multiple pages of the same note PDF. Do not cut off content or reduce it to unreadable text. Include a caption with the matching row's Subject and Created On when the date is not visible in the panel.
11. Create a UTF-8 `.txt` file containing the employee search identifier, live employee name/Position ID when available, Subject, Created On, Created By when available, and the extracted Description as editable text.
12. Save the PDF and TXT together under the employee folder with the same basename using Subject and Created On:
    - `C:\Users\c1755\Documents\ADP_Employee_Notes\14ZOX2C1E\<safe Subject>__<Created On as YYYY-MM-DD>.pdf`
    - `C:\Users\c1755\Documents\ADP_Employee_Notes\14ZOX2C1E\<safe Subject>__<Created On as YYYY-MM-DD>.txt`
    - Example only: `Early_out__2026-03-20.pdf` and `Early_out__2026-03-20.txt` for Subject `Early out` and Created On `03/20/2026`.
    - Use the actual row's creation date, not today's date or a date mentioned in the Description. Preserve the original subject/date inside the documents. Make filenames Windows-safe. If different notes share a subject/date, add a stable distinguishing suffix to both filenames. Do not overwrite or merge separate notes. If naming metadata is missing or ambiguous, report it for review rather than guessing.
13. Verify that both files exist, are nonempty, and open correctly. Confirm that the PDF contains readable screenshot evidence and the `.txt` file contains the complete Description. Record success only when both artifacts are valid.
14. Record the note's result, then click **Back** inside the **Details** panel. Wait for the same employee's notes list. Re-find the next unprocessed note and repeat the capture, extraction, and export steps one note at a time.
15. Retry transient safe failures at most twice after the initial attempt. On resume, verify previously created files and repair only missing/invalid outputs. Keep each note's metadata and output paths linked so retries do not create duplicates. Continue after an individual note failure only when the same employee's list is safely restored.
16. Finish after every note has been checked. Report the employee identifier/name, notes discovered, completed PDF/TXT pairs, failed or incomplete notes, save folder, and any errors. Mark `Completed` only after complete list traversal and verification of every required pair. Use `Partial` when some notes succeeded but others failed or listing is incomplete; keep an unknown total unknown. Report `No Notes` only after confirming the entire list is empty.

**Forbidden Actions:** Do not click `Add note`, `Save`, `Save and add another`, `Delete`, or any other record-changing action. Do not reveal SSNs or export unrelated employee data. Stop after this employee. Excel-based employee looping will be a later enhancement.

## Reference Images

All 11 ordered layout reference screenshots are stored in `instructions/adp_employee_notes_single/reference_images/`:

0. `00_login_remember_user_id.png` — ADP Sign In (`User ID` and `Remember user ID` checkbox)
1. `01_people_menu_employee_notes.png` — People menu → Personal Information → Employee Notes
2. `02_all_employees_filter.png` — Select a filter to search for people → `all employees`
3. `03_search_for_people_link.png` — `Search for people` link
4. `04_search_dialog_by_position_result.png` — `Search for People` dialog, `By Position`, `Search by name`, employee result link, `Use this filter`
5. `05_notes_rows_and_description_links.png` — Selected employee card and Notes list rows / Description links
6. `06_long_notes_list.png` — Long scrollable notes list
7. `07_details_panel.png` — Opened `Details` slide-over panel
8. `08_description_field_to_extract.png` — `Description` textarea to extract verbatim
9. `09_subject_and_created_on_columns.png` — `Subject` and `Created On` filename source columns
10. `10_details_back_control.png` — `← Back` control inside `Details` panel
11. `11_continue_to_next_note.png` — Return to notes list and open next note

## Commands (from `code/` with `.venv` active)

```powershell
# List bots and profiles
python bot_cli.py list

# Validate production workflow
python bot_cli.py validate adp_employee_notes_single

# Run single-employee export (reuses persistent Chrome session after initial OTP)
python bot_cli.py run adp_employee_notes_single --headed

# Resume an interrupted or partial run (or regenerate missing PDFs while keeping valid .docx files)
python bot_cli.py resume <run_id> --bot adp_employee_notes_single --headed
```


---

## Excel Batch Mode (Sequential Multi-Employee Processing)

Run command:
```powershell
python code/bot_cli.py batch adp_employee_notes_single
```

### Batch Rules & Reference Screenshots
- **Excel Input Folder:** `C:\Users\c1755\Documents\ADP_excel` (auto-discovers the single `.xlsx` workbook, or pass `--workbook <path>`).
- **One-Time Login + Continuous Loop (`12_search_for_people_next_employee.png`):** Logs into ADP once (with persistent Chrome profile + manual MFA/OTP if required), opens `People -> Employee Notes` with filter `all employees`, and after exporting all notes for one employee clicks **`Search for people`** directly to search the next `Ass ID`.
- **Status & Position ID Matching (`13_search_dialog_multiple_positions_status.png`, `14_excel_sheet_status_column.png`):**
  - Matches ADP `Status` against Excel Column E (`Status`), normalizing `Term` ↔ `Terminated` and `Active` ↔ `Active`.
  - When multiple rows share the same `Ass ID` and `Status` (e.g., `KXNYBN4PH` with two `Terminated` positions), disambiguates automatically using the trailing `Position ID` in Excel Column F (`Folder Name`).
- **Strict Name Verification (`15_excel_sheet_ass_id_and_name_columns.png`):**
  - Verifies Excel Column C (`Employee Name`) against ADP before exporting (handles `Last, First` vs `First Middle Last` and generational suffixes `II`/`Jr`, while strictly rejecting mismatches such as `Scott Lawrence` vs `Lawrence, Jeffery`).
  - On mismatch, cancels the search dialog without exporting and writes `Name mismatch` in Column L (`Notes`).
- **No Notes Handling:** If the verified employee has 0 notes, writes `Notes not available` in Column L (`Notes`), `Portal Count = 0`, `Folder Count = 0`, and proceeds to the next employee.
- **Output Folder Layout:** `<output_root>\<Ass ID>_<Safe Employee Name>` (appending `_<Position ID>` automatically when the same `Ass ID` appears on multiple rows). Each note saves a verified `.pdf` + `.txt` pair inside the folder.
- **Excel Write-Back:** Updates Columns `Web ID`, `Web Name`, `Portal Count`, `Folder Count` (exported note pairs), `Start Time`, `End Time`, `Tot Secs`, and `Notes` atomically after every employee, with backup and `--resume-run-id` checkpoint support.

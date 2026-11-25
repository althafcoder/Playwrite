# Phase 2: Reusable Multi-Website Automation Bots

Reusable Playwright + Pydantic + LangGraph automation engine with a minimal OpenAI Responses API workflow draft builder.

## Folder Organization

- `code/engine/` — Shared engine: browser lifecycle, action registry, IQ adapters, workflow validator, LangGraph runner + SQLite checkpointer, download helpers, and OpenAI draft builder.
- `code/bot_cli.py` — Command-line interface (`list`, `validate`, `build`, `run`, `resume`).
- `code/main.py` — Phase 1 compatibility entry point (runs `iq_acord` with `.env` defaults, or forwards CLI subcommands).
- `bots/<bot_id>/` — Declarative `bot.json` and versioned `workflow.v<N>.json` definitions (`iq_acord`, `demo_portal` [DEMO], and `_template`).
- `instructions/<bot_id>/` — Human-readable `instructions.md` and `reference_images/`.
- `profiles/` — Non-secret account profile mappings (`profiles.example.json` + optional git-ignored `profiles.local.json`).
- `runtime/` — Git-ignored local SQLite checkpoints (`checkpoints.sqlite`) and per-run logs (`runs/<bot_id>/<run_id>/run.json`).
- Downloaded documents remain separate under `C:\Users\c1755\Documents\automation folder\<actual-filename-without-extension>\<actual-filename-with-extension>`.

## Windows Setup

```powershell
# 1. Create and activate Python 3.11 venv (if not already created)
& "C:\Program Files\Python311\python.exe" -m venv "C:\Users\c1755\automation webcore\code\.venv"
& "C:\Users\c1755\automation webcore\code\.venv\Scripts\Activate.ps1"

# 2. Install dependencies
pip install -r "C:\Users\c1755\automation webcore\code\requirements.txt"

# 3. Install Playwright Chromium (once)
playwright install chromium
```

Configure `C:\Users\c1755\automation webcore\code\.env` (copied from `code\.env.example`) with your local portal credentials. `OPENAI_API_KEY` is **only** needed when using the `build` command; ready bots run without any OpenAI call or API key.

## Common Commands

```powershell
$PY = "C:\Users\c1755\automation webcore\code\.venv\Scripts\python.exe"
$CLI = "C:\Users\c1755\automation webcore\code\bot_cli.py"

# List registered bots and account profiles
& $PY $CLI list

# Validate a bot workflow before execution
& $PY $CLI validate iq_acord

# Run IQ ACORD bot (Phase 1 compatible command)
& $PY "C:\Users\c1755\automation webcore\code\main.py"

# Run IQ ACORD bot via CLI with optional profile or input overrides
& $PY $CLI run iq_acord --profile iq_default --input prospect_search="SOS Towing" --input expected_prospect_name="SOS TOWING INC"

# Resume a recorded run by run_id
& $PY $CLI resume <run_id>
```

## Adding a New Bot and Account Profile

1. **Add an account profile** (non-secret mapping) in `profiles\profiles.local.json` (git-ignored) or `profiles\profiles.example.json`:
   - Map `username_env`, `password_env`, and optional `portal_url_env` to variable names in `code\.env`.
   - Put the actual secret values in `code\.env` only.
2. **Copy templates**:
   - Copy `bots\_template\` to `bots\<bot_id>\` and update `bot.json` (`bot_id`, `website`, `allowed_domains`, `account_profile`, `default_inputs`).
   - Copy `instructions\_template\` to `instructions\<bot_id>\` and write `instructions.md`.
3. **Add reference screenshots (optional)**:
   - Place PNG/JPG/JPEG/WEBP screenshots in `instructions\<bot_id>\reference_images\`.
4. **Draft a workflow with the OpenAI builder**:
   ```powershell
   & $PY $CLI build <bot_id> --observations "C:\path\to\dom_notes.txt"
   ```
   - Uses `OPENAI_MODEL` (default `gpt-6.1-terra`). If unavailable to your API project, it explains the issue instead of silently switching models.
   - Saves to `bots\<bot_id>\workflow.v<N>.draft.json` without overwriting any existing ready workflow.
5. **Resolve targets, validate, test, and promote**:
   - Replace any `"unresolved": true` targets with verified Playwright locators.
   - Validate the draft: `& $PY $CLI validate <bot_id> --workflow workflow.v1.draft.json --allow-draft`
   - Run a controlled test: `& $PY $CLI run <bot_id> --workflow workflow.v1.draft.json --allow-draft`
   - Once verified, set `"status": "ready"`, rename/save as `workflow.v<N>.json`, and update `workflow_file` in `bots\<bot_id>\bot.json`.

## Manual OTP and Checkpoint Recovery

- **Normal OTP flow**: Credentials are submitted in a separate step before `wait_for_manual_otp`. When the OTP step runs, LangGraph checkpoints state and pauses while keeping Chromium open. Enter the Outlook OTP directly in the portal; the runner detects the authenticated dashboard automatically (no extra terminal confirmation) and resumes without resubmitting credentials or resending OTP.
- **Process restart / `resume`**: SQLite checkpoints preserve run metadata, inputs, step progress, and output paths (never passwords, OTPs, cookies, or browser objects). Because a closed browser cannot be recreated from a checkpoint, `resume <run_id>` binds strictly to the original bot, profile, workflow version, and inputs, starts a fresh isolated browser context, requires reauthentication, re-establishes verified page state, and skips already-verified saved downloads.

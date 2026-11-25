# Phase 3: Shared RPA Bot Studio and Execution Architecture

## Goal and baseline

Build a shared application in which authorized users create bots, add website account profiles, describe processes, upload reference images, generate workflow JSON through AI, test a flow, publish it, and run it from the UI.

The user reports that Phase 2 is implemented successfully. Reuse its bot definitions, action registry, Pydantic schemas, OpenAI builder, LangGraph runner, and Playwright helpers. This document is a proposed architecture, not an audit of that source code. Inspect the actual implementation before translating this design into code.

The UI replaces manual authoring and file placement. The Python engine remains responsible for executing supported actions and verifying results. A polished UI does not remove the need to establish correct website targets.

## 1. Deployment decision: shared application with attended runners

The first release is shared by multiple users. Use a central web application for bot management, AI generation, access control, job dispatch, and run visibility. Execute attended portal automation on registered Windows runner applications installed on the computers where users can complete manual OTP verification.

The runner is a thin host around the existing engine, not a second automation implementation. It connects outbound to the central API, claims authorized work, keeps the browser alive, and reports progress. Start with one active browser run per runner. Multiple registered computers can execute independent runs.

A run's local output folder belongs to its assigned runner computer. A path such as C:\Users\c1755\Documents\automation folder does not refer to every person using the shared website. Show the assigned runner and destination clearly before starting.

For manual OTP, run the attended runner in the signed-in Windows user's interactive desktop session. A normal background Windows service does not provide that same visible desktop. A service can support registration or updates later, but it must not be assumed to display the OTP browser to the user.

Users who cannot access the assigned runner's desktop will need a separate remote-browser interaction design. Defer that feature; do not label those OTP-dependent runs unattended.

## 2. Recommended stack

| Layer | Choice | Responsibility |
| --- | --- | --- |
| Shared UI | Angular SPA and PrimeNG | Forms, image uploads, flow step cards, tests, run dashboard |
| Central API | FastAPI | Authentication integration, authorization, bot/assets/version management, job submission |
| Shared metadata | PostgreSQL | Users/workspaces, bot metadata, connection references, job/run records, events |
| Private asset storage | Backend-managed storage abstraction | Instructions, reference images, immutable workflow JSON, uploaded result files |
| AI builder worker | Existing OpenAI SDK builder and Pydantic | Convert instructions/images/observations into supported draft flows |
| Attended Windows runner | Existing Python engine, LangGraph, Playwright | Portal login, manual OTP, navigation, file download, verification |
| Credential storage | Organization-approved secret manager | Encrypted website credentials and controlled delivery to an assigned runner |
| Progress transport | Authenticated REST polling initially | Current status, step progress, events, questions, results |

Angular and PrimeNG fit the user's existing frontend experience. FastAPI keeps orchestration close to the existing Python code. This is an engineering recommendation, not a requirement to replace an established frontend or backend already present in the actual repository.

Use a private persistent data volume for a single central-server release. Introduce private object storage/shared storage before adding API instances that cannot see the same filesystem. Avoid independent local upload folders on load-balanced servers.

Do not add another agent framework. The existing LangGraph and OpenAI integration are sufficient for this phase. Keep the server's application database distinct from the engine's checkpoints. Initially, existing SQLite LangGraph checkpoints can remain local to the owning runner; central metadata records the run, runner, and checkpoint identity.

## 3. Component relationship

```mermaid
flowchart TD
    UI["Shared Angular UI"] --> API["FastAPI orchestrator"]
    API --> META["Metadata and durable jobs"]
    API --> ASSETS["Private bot assets and results"]
    API --> VAULT["Credential vault"]
    META --> BUILD["AI build worker"]
    BUILD --> MODEL["OpenAI workflow builder"]
    BUILD --> ASSETS
    RUNNER["Registered Windows runner"] <-->|"Job claims and progress"| API
    RUNNER --> ENGINE["Existing LangGraph and Playwright"]
    ENGINE --> BROWSER["Portal browser and manual OTP"]
```

The runner initiates its connection to the server. The shared UI does not open arbitrary local browsers or write arbitrary paths on users' computers. AI creation jobs run centrally; browser jobs run on an assigned runner. The API remains responsive while either job is active.

## 4. Main UI areas

| Area | What a user can do |
| --- | --- |
| Bots | Create/open bots, see website, owner/team, published version, last run |
| Bot Studio | Edit details, instructions, images, inputs, draft steps, and missing-information questions |
| Connections | Create or select a website account profile; see masked account metadata |
| Test and Publish | Select runner/profile/input values, test a version, inspect results, publish it |
| Runs | Start/cancel runs, see current step, handle questions, inspect failures, download authorized results |
| Runners | See permitted computers, owner, online/busy/offline status, and output roots |

Use an ordinary wizard and ordered step cards initially. A drag-and-drop flowchart editor is not needed to stop users manually maintaining JSON. The generated JSON can be available in an Advanced view, while normal editing uses forms and plain-language instructions.

Follow existing Angular component conventions. Reuse the user's responsive form layout and PrimeNG components where the current frontend supports them.

## 5. Create-bot experience

1. **Create the bot.** Enter name, website URL, description, and owner/team. The backend allocates an immutable bot ID and its storage namespace immediately. Renaming the bot does not rename or disconnect its assets.
2. **Select an account.** Pick an authorized connection profile or create one using username/email and password. Select manual OTP where required. Store only a connection reference in bot settings.
3. **Describe the process.** Type or upload TXT/Markdown instructions. Declare variable inputs such as prospect name and document type. Existing JSON can be imported through validation.
4. **Add reference images.** Upload PNG/JPEG initially, add captions, arrange them in order, and optionally associate them with an instruction step. All files are saved automatically under this bot.
5. **Generate flow.** Submit an AI build job. The UI shows generating, questions, or a draft ordered step list.
6. **Resolve missing details.** Answer targeted questions in the same screen. For a new site's unknown controls, use a guided runner inspection/test to obtain current page information and bind targets. Existing IQ controls reuse verified bindings.
7. **Review and test.** Inspect the readable steps, choose input values and a runner/account, then start a controlled test. Schema validation alone does not count as a successful browser test.
8. **Publish.** Make a tested immutable version the bot's published version. Existing runs retain their original version. The published flow is reused by normal runs without an OpenAI request.

Example user instruction: Log in, wait while I complete OTP, open Quote Management, search the prospect provided as input, open that row's Edit action, open Upload Files, and download its ACORD form.

The UI should not require typing generated filenames, server directories, locator syntax, or raw JSON during ordinary creation. Advanced site-specific binding may still be necessary where reference screenshots do not reveal enough information.

## 6. AI generation pipeline

Inputs to the builder are: bot website/domain configuration, the selected instruction revision, ordered image bytes with captions, declared inputs, available verified target bindings, relevant current DOM/page observations, and the actual Phase 2 action registry plus its Pydantic/JSON schemas.

Do not send stored passwords, OTPs, session cookies, API keys, or authenticated URLs with secret tokens. Uploaded images must be included as real image inputs using the supported API format; a filesystem path or filename alone does not let the model inspect the image.

The builder returns either:

- A draft workflow using supported actions, declared inputs, expected results, and resolvable targets; or
- A needs_input result with precise questions and unresolved target details.

Run Pydantic validation, action/parameter validation, allowed-domain checks, variable-reference checks, and path/output-policy checks before any browser test. Do not execute model-supplied scripts. Screenshots establish intent and visual context; live page information establishes reliable locator bindings.

Use the existing OpenAI builder rather than implementing a second generator in the UI or API. Natural-language changes create a new draft; they do not overwrite a published flow. Record the source instruction revision, reference image IDs, model ID, schema/engine version, and resulting workflow content hash for each version.

Each AI job uses an immutable snapshot of its source inputs. If a user uploads another image or changes instructions while generation is running, keep the result associated with the original snapshot and show that a newer source revision exists.

Handle unavailable API/model access, refusal, incomplete output, invalid drafts, cancellation, and rate limits as visible job outcomes. Bound retries. A missing API key prevents new AI generation but does not prevent execution of a ready saved flow.

## 7. Automatic bot asset storage

Use a server-controlled namespace based on IDs, for example the following relative object keys or private-storage paths:

| Item | Proposed location |
| --- | --- |
| Instruction revision | workspaces/<workspace_id>/bots/<bot_id>/instructions/<revision_id>.md |
| Reference image | workspaces/<workspace_id>/bots/<bot_id>/references/<asset_id>.png |
| Workflow JSON | workspaces/<workspace_id>/bots/<bot_id>/flows/<version_id>/workflow.json |
| Central result copy | workspaces/<workspace_id>/bots/<bot_id>/runs/<run_id>/outputs/<artifact_id>/<safe_filename> |

Keep the original upload filename as metadata for display; use generated safe asset IDs for storage. Record image order, caption, MIME type, byte size, content hash, and uploader. Enforce actual file-type and size limits, authorization, and path containment. Serve files through an authorized API rather than a public static directory.

The database owns metadata, access, job state, and version pointers. Private storage owns immutable file content. A repository service coordinates writes; browser clients never edit server files directly. Publish the database reference only after content is stored successfully, and clean up failed/orphaned uploads. Use revision checks to prevent one editor silently overwriting another editor's changes.

A reference image is part of the bot's stored evidence; it is not a browser download result. Keep these two types of files separate.

## 8. Credential and multiuser model

Users sign in to the automation application separately from signing in to a target website. Prefer existing organization SSO if available. A workspace/team owns bot definitions, and explicit permissions control who may edit, run, publish, or view results.

Provide simple roles such as administrator, bot editor, operator, and viewer, backed by object-level access checks. Enforce ownership/workspace scope in the API for every bot, connection, asset, workflow, build job, run, runner, and result. Do not rely on hiding UI buttons.

A connection profile contains non-secret metadata and a vault reference. The UI sends new credentials securely to the backend for storage; subsequent responses show masked metadata only. The OpenAI builder sees the fact that credentials are required, not their values.

The orchestrator authorizes a selected connection for a specific run and assigned runner. Resolve credentials only for that active authorized assignment, transmit them over an authenticated protected channel, and retain them in runner memory only as needed. Use the organization's secret manager or an established encrypted store with keys managed separately from the database. Do not implement custom cryptography.

Allow an operator to use an explicitly shared connection without granting permission to read its secret. Runner trust matters because any machine filling credentials into a browser necessarily receives them. Restrict sensitive connections to approved runner machines.

## 9. Run lifecycle and manual OTP

1. The user selects a published flow, permitted account profile, available runner, and run inputs.
2. The API verifies access and compatibility, creates a run with a pinned workflow version and input snapshot, and returns its run ID promptly.
3. The assigned runner claims the job and reserves its browser slot. It opens an isolated context and executes the existing engine step by step.
4. While OTP is needed, the runner reports waiting_for_otp and keeps the browser open. The UI names the runner and tells the user to complete verification there.
5. The runner detects authenticated page state and continues automatically. The server's Resume action must never simply assume login succeeded.
6. Each verified step emits a sequence-numbered event. The UI polls status/events initially; an event stream can be added later if needed.
7. A download is verified and saved using the runner's configured allowed output root. For IQ on the original PC, preserve C:\Users\c1755\Documents\automation folder and the existing filename-based layout.
8. Upload a verified result copy to private central storage so authorized users can download it from the shared UI. Record local-save and central-upload results separately. If upload fails, retain the verified local artifact and offer artifact-upload retry rather than repeating the website download.

The browser's own Download button in the shared UI saves through the user's browser download mechanism. It cannot guarantee writing to a specific C: path on that user's computer. Runner-local saving is a separate configured operation.

Use run states such as queued, running, waiting_for_otp, needs_input, completed, failed, interrupted, and cancelled. Store the failure category so that browser failure, credential failure, missing target, and artifact-delivery failure can be distinguished.

Keep credentials, browser objects, and OTPs outside LangGraph checkpoint state. Persist progress and non-secret identifiers. A browser process lost after restart requires state reconstruction and possibly login again; checkpoint persistence is not a browser backup.

## 10. Durable jobs and runner coordination

For the first shared release, a PostgreSQL-backed job table with atomic claims, a lease, heartbeats, and attempt records is sufficient. A central build worker handles AI jobs; registered Windows runners handle browser jobs. Do not execute a multi-minute browser flow inside the HTTP request handler or depend on an API process's in-memory task as the durable run record.

Enforce one active browser job per attended runner and deduplicate repeated Start requests using a per-request idempotency key. Cancel requests are cooperative; workers must acknowledge them and close resources at a safe point. Changing a published version must not change the flow of a running job.

If a runner stops heartbeating, mark the run interrupted and reconcile it with that runner before another attempt. Do not immediately send the same run to another computer while the first browser might still be active. Resume stays bound to its run, account, workflow version, and runner-local checkpoint unless explicit recovery establishes a safe new session.

Runner registration uses an authenticated enrollment flow. Runners communicate outbound over HTTPS; they should not require publicly exposed desktop-control ports or direct access to the application database. Each runner receives only jobs it is permitted to execute.

## 11. Main API contracts

These routes describe responsibilities; align actual names with the existing backend when implementing.

| API | Purpose |
| --- | --- |
| POST /api/bots | Create the bot and its private storage namespace |
| GET /api/bots | List permitted bots |
| PUT /api/bots/{id}/instructions | Save a new instruction revision with a concurrency check |
| POST /api/bots/{id}/assets | Upload reference images and return asset IDs |
| POST /api/connections | Save an authorized credential profile through secret storage |
| POST /api/bots/{id}/flow-builds | Queue AI generation and return a build-job ID |
| GET /api/flow-builds/{id} | Read progress, questions, and draft results |
| POST /api/flow-versions/{id}/tests | Start a controlled browser test on a selected runner |
| POST /api/flow-versions/{id}/publish | Publish an eligible tested version |
| POST /api/bots/{id}/runs | Queue a version-pinned run with an idempotency key |
| GET /api/runs/{id} | Read status, step, selected runner, and results |
| GET /api/runs/{id}/events | Read events after a sequence cursor |
| POST /api/runs/{id}/cancel | Request cooperative cancellation |
| POST /api/runs/{id}/input | Answer the run's current authorized clarification challenge |
| GET /api/artifacts/{id}/content | Download an authorized stored reference/result file |

Use separate authenticated runner contracts for enrollment, job claims, heartbeats, progress, and result uploads. Queueing endpoints return 202 Accepted and an ID. Shared APIs do not return filesystem access or reusable plaintext secrets to ordinary browser clients.

## 12. Flow and data states

Keep flow-authoring states separate from execution states:

- Draft: AI or user is editing a candidate.
- Needs input/binding: important details or reliable targets are missing.
- Validated: structure and configured policy checks passed.
- Tested: the controlled test passed with recorded context and expected results.
- Published: selected for normal runs.

Test evidence must identify its workflow content hash, target site, input context, and engine/schema versions. An edit creates a new version and cannot inherit old test results blindly. Actual user/account permissions may still differ on a later run, so runtime result checks remain required.

Core records are users/memberships, workspaces, bots, instruction revisions, reference assets, connection profiles, flow versions, build jobs, runners, runs, run events, and artifact metadata. Retain the existing engine's own schemas instead of inventing a competing JSON format for the UI.

## 13. Incremental implementation

1. **Shared foundation:** sign-in, object permissions, central metadata/storage, bot list and wizard, connection profiles, automatic image storage. Import existing Phase 2 bots through the same repository service.
2. **One working vertical flow:** register one attended Windows runner, launch the existing IQ bot from the shared UI, handle manual OTP, show progress, and retrieve its result. Preserve the existing CLI.
3. **AI authoring:** connect the existing builder to instructions/images and engine schemas; render draft steps and questions; test and publish versioned workflows.
4. **Multiuser completion:** additional runners, permitted team sharing, concurrency tests, event/run history, recovery behavior, and authorized result retrieval.

Defer a graphical canvas, scheduling, automatic email OTP retrieval, remote desktop streaming, Excel batches, PDF instruction ingestion, and unrestricted self-repair. Add them only for concrete subsequent requirements. Use a common file-ingestion interface so later formats can be supported without changing the engine.

## 14. Acceptance checks

- A user can create a bot and reach a tested published workflow without manually writing JSON or copying images into folders.
- Reference images are stored under the correct immutable bot ID, remain linked after a bot rename, and are supplied as actual image content during generation.
- A user cannot read or run another user's private bot, connection, runner, or result by guessing IDs.
- Shared connection use does not reveal the stored password in API responses, logs, checkpoints, or model inputs.
- A valid but incorrect/unresolved AI draft cannot be marked tested or published without the appropriate verification.
- Two users editing the same draft receive a concurrency conflict instead of silently overwriting work.
- An active run retains its workflow version when another editor publishes a change.
- One attended runner does not start a second browser job while busy; repeated Start requests do not create accidental duplicates.
- Closing/reloading the UI does not terminate a worker job. API restart does not erase durable job records.
- OTP completion happens on the assigned visible browser and is detected before navigation continues.
- Runner loss, expired portal sessions, and lost browser state are reported accurately instead of claiming seamless recovery.
- The IQ file is saved correctly on its runner; its central result copy is accessible only to permitted users. Failed result upload does not repeat portal actions.
- A published saved bot still runs without an OpenAI request. New generation failures are visible and leave the previous published version intact.

## 15. Official implementation references

The architecture above is an engineering proposal. These sources establish underlying library capabilities and relevant constraints:

- [PrimeNG Stepper](https://primeng.dev/stepper) and [FileUpload](https://primeng.dev/fileupload): suitable building blocks for the wizard and reference upload UI.
- [FastAPI file uploads](https://fastapi.tiangolo.com/tutorial/request-files/): multipart upload support. [Background task guidance](https://fastapi.tiangolo.com/tutorial/background-tasks/): distinguishes small in-process background work from separate workers.
- [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs): schema-constrained output still needs business-rule validation. [Images and vision](https://developers.openai.com/api/docs/guides/images-vision): supported image input mechanisms.
- [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts): persisted workflow pauses and resume semantics; interrupted nodes can re-execute earlier code.
- [Microsoft interactive services](https://learn.microsoft.com/en-us/windows/win32/services/interactive-services): Windows service session separation informs attended runner deployment.
- [OWASP secrets management](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html) and [file upload guidance](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html): secret storage, access control, and private upload handling.

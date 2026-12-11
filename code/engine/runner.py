"""LangGraph workflow runner with SQLite checkpointer, OTP handling, and run audit logs.

Note: Execution of ready workflows never imports or calls OpenAI.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .actions import (
    ACTION_REGISTRY,
    ActionContext,
    ActionExecutionError,
    NeedsInputError,
    is_target_visible_now,
    resolve_locator,
    verify_expected_result,
    wait_for_loaders_to_clear,
)
from .adapters import ADAPTER_REGISTRY
from .browser import BrowserManager
from .paths import BROWSER_PROFILES_DIR, CHECKPOINT_DB_PATH, RUNS_DIR, ensure_runtime_dirs, get_run_dir
from .profiles import ResolvedCredentials, resolve_account_profile, sanitize_error_text
from .schemas import (
    ActionType,
    BotDefinition,
    RunRecord,
    RunStatus,
    StepOutcomeStatus,
    StepRecord,
    WorkflowDefinition,
    WorkflowStep,
)
from .validator import load_bot, load_workflow, validate_workflow

# Actions that must NEVER be auto-retried on failure to prevent duplicate auth/OTP/downloads
NON_RETRYABLE_ACTIONS = {
    ActionType.LOGIN,
    ActionType.WAIT_FOR_MANUAL_OTP,
    ActionType.DOWNLOAD,
    ActionType.FOR_EACH,
    ActionType.UPLOAD_FILE,
}
NON_RETRYABLE_ADAPTERS = {
    "iq_submit_credentials",
    "iq_download_acord",
    "adp_submit_credentials",
    "adp_export_employee_notes",
}


class GraphState(TypedDict, total=False):
    """Serializable LangGraph state. Never stores credentials, OTPs, cookies, or browser objects."""

    run_id: str
    bot_id: str
    workflow_version: str
    workflow_file: str
    account_profile: str
    inputs: dict[str, str]
    current_step_index: int
    status: str
    completed_step_ids: list[str]
    output_paths: list[str]
    artifacts: dict[str, str]
    variables: dict[str, str]
    step_history: list[dict[str, Any]]
    error: str | None
    needs_input_message: str | None
    otp_step_id: str | None
    otp_prompt_message: str | None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save_run_record(record: RunRecord, runs_dir: Path | None = None) -> Path:
    base = runs_dir or RUNS_DIR
    run_dir = base / record.bot_id / record.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    record.updated_at = _utc_now()
    path = run_dir / "run.json"
    path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return path


def load_run_record(run_id: str, bot_id: str | None = None, runs_dir: Path | None = None) -> RunRecord:
    base = runs_dir or RUNS_DIR
    if bot_id:
        candidate = base / bot_id / run_id / "run.json"
        if candidate.exists():
            return RunRecord.model_validate(json.loads(candidate.read_text(encoding="utf-8")))
        raise FileNotFoundError(f"Run record not found: {candidate}")

    if base.exists():
        for bot_folder in base.iterdir():
            if not bot_folder.is_dir():
                continue
            candidate = bot_folder / run_id / "run.json"
            if candidate.exists():
                return RunRecord.model_validate(json.loads(candidate.read_text(encoding="utf-8")))
    raise FileNotFoundError(f"No saved run record found for run_id '{run_id}'.")


def _state_to_run_record(
    state: GraphState,
    created_at: str,
    workflow: WorkflowDefinition,
) -> RunRecord:
    idx = int(state.get("current_step_index", 0))
    current_step_id = workflow.steps[idx].id if 0 <= idx < len(workflow.steps) else None
    return RunRecord(
        run_id=state["run_id"],
        bot_id=state["bot_id"],
        workflow_version=state["workflow_version"],
        workflow_file=state["workflow_file"],
        account_profile=state["account_profile"],
        inputs=dict(state.get("inputs", {})),
        status=RunStatus(state.get("status", RunStatus.RUNNING.value)),
        current_step_index=idx,
        current_step_id=current_step_id,
        completed_step_ids=list(state.get("completed_step_ids", [])),
        output_paths=list(state.get("output_paths", [])),
        artifacts=dict(state.get("artifacts", {})),
        variables=dict(state.get("variables", {})),
        step_history=[StepRecord.model_validate(item) for item in state.get("step_history", [])],
        error=state.get("error"),
        needs_input_message=state.get("needs_input_message"),
        created_at=created_at,
        updated_at=_utc_now(),
    )


def _build_workflow_graph(
    workflow: WorkflowDefinition,
    action_ctx: ActionContext,
    checkpointer: SqliteSaver,
    log: Callable[[str], None],
):
    """Build a small, generic LangGraph state machine shared across all bot workflows."""

    def execute_step(state: GraphState) -> dict[str, Any]:
        idx = int(state.get("current_step_index", 0))
        if idx >= len(workflow.steps):
            return {"status": RunStatus.COMPLETED.value}

        step: WorkflowStep = workflow.steps[idx]
        completed_ids = list(state.get("completed_step_ids", []))
        history = list(state.get("step_history", []))
        output_paths = list(state.get("output_paths", []))
        artifacts = dict(state.get("artifacts", {}))
        variables = dict(state.get("variables", {}))

        # Keep existing_output_paths and runtime variables synced
        action_ctx.existing_output_paths = list(output_paths)
        action_ctx.variables = dict(variables)

        # Idempotency: skip if step already recorded completed in this session
        if step.id in completed_ids:
            return {
                "current_step_index": idx + 1,
                "status": (
                    RunStatus.COMPLETED.value
                    if idx + 1 >= len(workflow.steps)
                    else RunStatus.RUNNING.value
                ),
            }

        step_label = f"[{idx + 1}/{len(workflow.steps)}] {step.name} ({step.id})"

        # Step-level conditionals (skip_if_visible / only_if_visible)
        if step.skip_if_visible is not None and is_target_visible_now(
            action_ctx.page, step.skip_if_visible, action_ctx
        ):
            started = _utc_now()
            msg = f"Skipped because '{step.skip_if_visible.description}' is already visible."
            log(f"[running] {step_label}: SKIPPED - {msg}")
            rec = StepRecord(
                step_id=step.id,
                step_name=step.name,
                action=step.action.value,
                status=StepOutcomeStatus.SKIPPED,
                started_at=started,
                finished_at=_utc_now(),
                message=msg,
            )
            completed_ids.append(step.id)
            history.append(rec.model_dump(mode="json"))
            next_idx = idx + 1
            return {
                "current_step_index": next_idx,
                "completed_step_ids": completed_ids,
                "step_history": history,
                "variables": dict(action_ctx.variables),
                "status": (
                    RunStatus.COMPLETED.value
                    if next_idx >= len(workflow.steps)
                    else RunStatus.RUNNING.value
                ),
            }

        if step.only_if_visible is not None and not is_target_visible_now(
            action_ctx.page, step.only_if_visible, action_ctx
        ):
            started = _utc_now()
            msg = f"Skipped because optional target '{step.only_if_visible.description}' is not visible."
            log(f"[running] {step_label}: SKIPPED - {msg}")
            rec = StepRecord(
                step_id=step.id,
                step_name=step.name,
                action=step.action.value,
                status=StepOutcomeStatus.SKIPPED,
                started_at=started,
                finished_at=_utc_now(),
                message=msg,
            )
            completed_ids.append(step.id)
            history.append(rec.model_dump(mode="json"))
            next_idx = idx + 1
            return {
                "current_step_index": next_idx,
                "completed_step_ids": completed_ids,
                "step_history": history,
                "variables": dict(action_ctx.variables),
                "status": (
                    RunStatus.COMPLETED.value
                    if next_idx >= len(workflow.steps)
                    else RunStatus.RUNNING.value
                ),
            }

        # Manual OTP step: check if already authenticated before interrupting
        if step.action == ActionType.WAIT_FOR_MANUAL_OTP:
            indicator = step.expected_result.target or step.target
            if indicator is not None and is_target_visible_now(action_ctx.page, indicator, action_ctx):
                started = _utc_now()
                wait_for_loaders_to_clear(
                    action_ctx.page,
                    action_ctx.navigation_timeout_ms,
                    action_ctx.extra_loader_selectors,
                )
                log(f"[running] {step_label}: already authenticated; continuing automatically.")
                rec = StepRecord(
                    step_id=step.id,
                    step_name=step.name,
                    action=step.action.value,
                    status=StepOutcomeStatus.SKIPPED,
                    started_at=started,
                    finished_at=_utc_now(),
                    message="Authenticated indicator already visible; OTP wait skipped.",
                )
                completed_ids.append(step.id)
                history.append(rec.model_dump(mode="json"))
                next_idx = idx + 1
                return {
                    "current_step_index": next_idx,
                    "completed_step_ids": completed_ids,
                    "step_history": history,
                    "status": (
                        RunStatus.COMPLETED.value
                        if next_idx >= len(workflow.steps)
                        else RunStatus.RUNNING.value
                    ),
                }

            prompt_msg = str(
                step.params.get(
                    "prompt_message",
                    "Please complete OTP verification manually in the open browser window.",
                )
            )
            return {
                "status": RunStatus.WAITING_FOR_OTP.value,
                "otp_step_id": step.id,
                "otp_prompt_message": prompt_msg,
            }

        started = _utc_now()
        log(f"[running] {step_label}...")

        # Bounded retries only for safe operations
        is_retryable = (
            step.action not in NON_RETRYABLE_ACTIONS
            and (step.adapter not in NON_RETRYABLE_ADAPTERS)
            and not (step.action == ActionType.FILL and "{profile." in str(step.params.get("value", "")))
        )
        max_attempts = (1 + step.max_retries) if is_retryable else 1

        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                if step.adapter:
                    handler = ADAPTER_REGISTRY[step.adapter]
                else:
                    handler = ACTION_REGISTRY[step.action]

                outcome = handler(step, action_ctx)
                if outcome.run_status_override in {
                    RunStatus.PARTIAL.value,
                    RunStatus.NO_NOTES.value,
                    RunStatus.NOT_FOUND.value,
                }:
                    for p in outcome.output_paths:
                        if p not in output_paths:
                            output_paths.append(p)
                    artifacts.update(outcome.artifacts)
                    completed_ids.append(step.id)

                    rec = StepRecord(
                        step_id=step.id,
                        step_name=step.name,
                        action=step.action.value,
                        status=StepOutcomeStatus.SUCCEEDED,
                        started_at=started,
                        finished_at=_utc_now(),
                        message=outcome.message,
                        output_paths=outcome.output_paths,
                    )
                    history.append(rec.model_dump(mode="json"))
                    log(f"[{outcome.run_status_override}] {step_label}: {outcome.message}")
                    return {
                        "current_step_index": idx + 1,
                        "completed_step_ids": completed_ids,
                        "output_paths": output_paths,
                        "artifacts": artifacts,
                        "variables": dict(action_ctx.variables),
                        "step_history": history,
                        "status": outcome.run_status_override,
                    }

                verify_expected_result(step, action_ctx, outcome.output_paths)

                for p in outcome.output_paths:
                    if p not in output_paths:
                        output_paths.append(p)
                artifacts.update(outcome.artifacts)
                completed_ids.append(step.id)

                rec = StepRecord(
                    step_id=step.id,
                    step_name=step.name,
                    action=step.action.value,
                    status=(
                        StepOutcomeStatus.SKIPPED if outcome.skipped else StepOutcomeStatus.SUCCEEDED
                    ),
                    started_at=started,
                    finished_at=_utc_now(),
                    message=outcome.message,
                    output_paths=outcome.output_paths,
                )
                history.append(rec.model_dump(mode="json"))
                log(f"[running] {step_label}: OK - {outcome.message}")

                next_idx = idx + 1
                return {
                    "current_step_index": next_idx,
                    "completed_step_ids": completed_ids,
                    "output_paths": output_paths,
                    "artifacts": artifacts,
                    "variables": dict(action_ctx.variables),
                    "step_history": history,
                    "status": (
                        RunStatus.COMPLETED.value
                        if next_idx >= len(workflow.steps)
                        else RunStatus.RUNNING.value
                    ),
                }

            except NeedsInputError as exc:
                clean_msg = sanitize_error_text(str(exc), action_ctx.credentials)
                rec = StepRecord(
                    step_id=step.id,
                    step_name=step.name,
                    action=step.action.value,
                    status=StepOutcomeStatus.NEEDS_INPUT,
                    started_at=started,
                    finished_at=_utc_now(),
                    message=clean_msg,
                    error=clean_msg,
                )
                history.append(rec.model_dump(mode="json"))
                log(f"[needs_input] {step_label}: {clean_msg}")
                return {
                    "step_history": history,
                    "status": RunStatus.NEEDS_INPUT.value,
                    "needs_input_message": clean_msg,
                }

            except Exception as exc:
                last_exc = exc
                if attempt < max_attempts:
                    clean_retry_err = sanitize_error_text(str(exc), action_ctx.credentials)
                    log(
                        f"[running] {step_label}: retry {attempt}/{max_attempts - 1} "
                        f"after transient error: {clean_retry_err}"
                    )
                    continue

        clean_err = sanitize_error_text(str(last_exc), action_ctx.credentials)
        rec = StepRecord(
            step_id=step.id,
            step_name=step.name,
            action=step.action.value,
            status=StepOutcomeStatus.FAILED,
            started_at=started,
            finished_at=_utc_now(),
            error=clean_err,
        )
        history.append(rec.model_dump(mode="json"))
        log(f"[failed] {step_label}: {clean_err}")
        return {
            "step_history": history,
            "status": RunStatus.FAILED.value,
            "error": f"Step '{step.id}' failed: {clean_err}",
        }

    def otp_gate(state: GraphState) -> dict[str, Any]:
        """Pause graph execution via LangGraph interrupt while browser stays open for manual OTP."""
        idx = int(state.get("current_step_index", 0))
        step = workflow.steps[idx]
        prompt_msg = state.get("otp_prompt_message") or "Waiting for manual OTP verification."

        # Pause and checkpoint here; outer runner keeps browser open and resumes automatically
        resume_data = interrupt(
            {
                "status": RunStatus.WAITING_FOR_OTP.value,
                "step_id": step.id,
                "step_index": idx,
                "prompt_message": prompt_msg,
                "timeout_ms": step.timeout_ms,
            }
        )

        started = _utc_now()
        history = list(state.get("step_history", []))
        completed_ids = list(state.get("completed_step_ids", []))

        if isinstance(resume_data, dict) and resume_data.get("error"):
            clean_err = sanitize_error_text(str(resume_data["error"]), action_ctx.credentials)
            rec = StepRecord(
                step_id=step.id,
                step_name=step.name,
                action=step.action.value,
                status=StepOutcomeStatus.FAILED,
                started_at=started,
                finished_at=_utc_now(),
                error=clean_err,
            )
            history.append(rec.model_dump(mode="json"))
            return {
                "step_history": history,
                "status": RunStatus.FAILED.value,
                "error": f"Step '{step.id}' failed: {clean_err}",
            }

        try:
            verify_expected_result(step, action_ctx, [])
        except Exception as exc:
            clean_err = sanitize_error_text(str(exc), action_ctx.credentials)
            rec = StepRecord(
                step_id=step.id,
                step_name=step.name,
                action=step.action.value,
                status=StepOutcomeStatus.FAILED,
                started_at=started,
                finished_at=_utc_now(),
                error=clean_err,
            )
            history.append(rec.model_dump(mode="json"))
            return {
                "step_history": history,
                "status": RunStatus.FAILED.value,
                "error": f"Step '{step.id}' verification failed after OTP resume: {clean_err}",
            }

        rec = StepRecord(
            step_id=step.id,
            step_name=step.name,
            action=step.action.value,
            status=StepOutcomeStatus.SUCCEEDED,
            started_at=started,
            finished_at=_utc_now(),
            message="Authenticated session detected automatically after manual OTP.",
        )
        history.append(rec.model_dump(mode="json"))
        completed_ids.append(step.id)
        next_idx = idx + 1
        log(f"[running] [{idx + 1}/{len(workflow.steps)}] {step.name}: Authenticated dashboard detected.")
        return {
            "current_step_index": next_idx,
            "completed_step_ids": completed_ids,
            "step_history": history,
            "otp_step_id": None,
            "otp_prompt_message": None,
            "status": (
                RunStatus.COMPLETED.value
                if next_idx >= len(workflow.steps)
                else RunStatus.RUNNING.value
            ),
        }

    def route_after_step(state: GraphState) -> str:
        status = state.get("status", RunStatus.FAILED.value)
        if status == RunStatus.WAITING_FOR_OTP.value:
            return "otp_gate"
        if status == RunStatus.RUNNING.value:
            return "execute_step"
        return END

    def route_after_otp(state: GraphState) -> str:
        status = state.get("status", RunStatus.FAILED.value)
        if status == RunStatus.RUNNING.value:
            return "execute_step"
        return END

    builder = StateGraph(GraphState)
    builder.add_node("execute_step", execute_step)
    builder.add_node("otp_gate", otp_gate)
    builder.add_edge(START, "execute_step")
    builder.add_conditional_edges(
        "execute_step",
        route_after_step,
        {"otp_gate": "otp_gate", "execute_step": "execute_step", END: END},
    )
    builder.add_conditional_edges(
        "otp_gate",
        route_after_otp,
        {"execute_step": "execute_step", END: END},
    )
    return builder.compile(checkpointer=checkpointer)


def _execute_graph_with_live_browser(
    *,
    bot: BotDefinition,
    workflow: WorkflowDefinition,
    wf_path: Path,
    credentials: ResolvedCredentials,
    merged_inputs: dict[str, str],
    run_id: str,
    created_at: str,
    existing_output_paths: list[str] | None = None,
    headless_override: bool | None = None,
    checkpoint_db_path: Path | None = None,
    runs_dir: Path | None = None,
    log: Callable[[str], None] = print,
    on_otp_wait: Callable[[Any], None] | None = None,
) -> RunRecord:
    """Run a validated workflow in a fresh isolated browser context with SQLite checkpointing."""
    db_path = checkpoint_db_path or CHECKPOINT_DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_runtime_dirs(bot.bot_id, run_id)

    headless = bot.headless if headless_override is None else headless_override
    user_data_dir: Path | None = None
    if bot.persist_session:
        base_profiles = (runs_dir.parent / "browser_profiles") if runs_dir else BROWSER_PROFILES_DIR
        user_data_dir = base_profiles / credentials.profile_id

    browser_manager = BrowserManager(
        headless=headless,
        element_timeout_ms=bot.timeouts.element_timeout_ms,
        navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
        allowed_domains=bot.allowed_domains,
        user_data_dir=user_data_dir,
    )

    initial_state: GraphState = {
        "run_id": run_id,
        "bot_id": bot.bot_id,
        "workflow_version": workflow.version,
        "workflow_file": wf_path.name,
        "account_profile": credentials.profile_id,
        "inputs": merged_inputs,
        "current_step_index": 0,
        "status": RunStatus.RUNNING.value,
        "completed_step_ids": [],
        "output_paths": list(existing_output_paths or []),
        "artifacts": {},
        "variables": {},
        "step_history": [],
        "error": None,
        "needs_input_message": None,
        "otp_step_id": None,
        "otp_prompt_message": None,
    }

    # Persist initial running record immediately
    _save_run_record(_state_to_run_record(initial_state, created_at, workflow), runs_dir)

    try:
        page = browser_manager.start()
        run_dir = (runs_dir or RUNS_DIR) / bot.bot_id / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        action_ctx = ActionContext(
            page=page,
            browser_manager=browser_manager,
            inputs=merged_inputs,
            credentials=credentials,
            default_portal_url=credentials.portal_url or bot.website,
            element_timeout_ms=bot.timeouts.element_timeout_ms,
            navigation_timeout_ms=bot.timeouts.navigation_timeout_ms,
            otp_timeout_ms=bot.timeouts.otp_timeout_ms,
            existing_output_paths=list(existing_output_paths or []),
            extra_loader_selectors=list(bot.loader_selectors),
            forbidden_action_labels=list(bot.forbidden_action_labels),
            allow_file_upload=bot.allow_file_upload,
            run_id=run_id,
            run_dir=run_dir,
        )

        with SqliteSaver.from_conn_string(str(db_path)) as checkpointer:
            graph = _build_workflow_graph(workflow, action_ctx, checkpointer, log)
            thread_config = {"configurable": {"thread_id": run_id}}

            result = graph.invoke(initial_state, config=thread_config)

            # Handle LangGraph OTP interrupt without extra terminal confirmation
            while isinstance(result, dict) and "__interrupt__" in result:
                interrupts = result["__interrupt__"]
                payload = interrupts[0].value if interrupts else {}
                step_idx = int(payload.get("step_index", result.get("current_step_index", 0)))
                step = workflow.steps[step_idx]
                prompt_msg = payload.get(
                    "prompt_message",
                    "Please complete OTP verification manually in the open browser window.",
                )
                timeout_ms = int(payload.get("timeout_ms", bot.timeouts.otp_timeout_ms))

                waiting_record = _state_to_run_record(result, created_at, workflow)
                waiting_record.status = RunStatus.WAITING_FOR_OTP
                _save_run_record(waiting_record, runs_dir)

                log(f"[waiting_for_otp] {prompt_msg} Waiting up to {timeout_ms // 1000} seconds...")

                # Optional hook for automated tests to simulate manual OTP entry in the live browser
                if on_otp_wait is not None:
                    on_otp_wait(page)

                indicator = step.expected_result.target or step.target
                resume_payload: dict[str, Any]
                try:
                    assert indicator is not None
                    resolve_locator(page, indicator, action_ctx, timeout_ms=timeout_ms)
                    wait_for_loaders_to_clear(
                        page,
                        bot.timeouts.navigation_timeout_ms,
                        action_ctx.extra_loader_selectors,
                    )
                    resume_payload = {"authenticated": True}
                except Exception as exc:
                    resume_payload = {"authenticated": False, "error": str(exc)}

                result = graph.invoke(Command(resume=resume_payload), config=thread_config)

        final_record = _state_to_run_record(result, created_at, workflow)
        _save_run_record(final_record, runs_dir)
        return final_record

    except Exception as exc:
        clean_err = sanitize_error_text(str(exc), credentials)
        failed_record = _state_to_run_record(initial_state, created_at, workflow)
        failed_record.status = RunStatus.FAILED
        failed_record.error = clean_err
        _save_run_record(failed_record, runs_dir)
        log(f"[failed] {clean_err}")
        return failed_record

    finally:
        browser_manager.close()


def run_bot(
    bot_id: str,
    *,
    profile_id: str | None = None,
    input_overrides: dict[str, str] | None = None,
    workflow_file: str | Path | None = None,
    allow_draft: bool = False,
    headless_override: bool | None = None,
    bots_dir: Path | None = None,
    profiles_dir: Path | None = None,
    env_path: Path | None = None,
    env_override: dict[str, str] | None = None,
    checkpoint_db_path: Path | None = None,
    runs_dir: Path | None = None,
    log: Callable[[str], None] = print,
    on_otp_wait: Callable[[Any], None] | None = None,
) -> RunRecord:
    """Validate and execute a bot run with isolated credentials, browser context, and checkpoints."""
    bot = load_bot(bot_id, bots_dir=bots_dir)
    workflow, wf_path = load_workflow(bot, workflow_file, bots_dir=bots_dir)

    selected_profile = profile_id or bot.account_profile
    merged_inputs = dict(bot.default_inputs)
    if input_overrides:
        merged_inputs.update({k: v for k, v in input_overrides.items() if v is not None})

    # Resolve credentials before validation so portal_url is checked against allowed_domains
    credentials = resolve_account_profile(
        selected_profile,
        bot_id=bot.bot_id,
        profiles_dir=profiles_dir,
        env_path=env_path,
        env_override=env_override,
    )

    validation = validate_workflow(
        bot,
        workflow,
        resolved_inputs=merged_inputs,
        portal_url=credentials.portal_url or bot.website,
        require_ready=not allow_draft,
    )
    if not validation.valid:
        joined = "\n  - ".join(validation.errors)
        raise ValueError(f"Workflow validation failed before browser startup:\n  - {joined}")

    run_id = f"{bot.bot_id}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    log(
        f"[running] Starting run '{run_id}' for bot '{bot.bot_id}' "
        f"(workflow v{workflow.version}, profile '{credentials.profile_id}')."
    )

    return _execute_graph_with_live_browser(
        bot=bot,
        workflow=workflow,
        wf_path=wf_path,
        credentials=credentials,
        merged_inputs=merged_inputs,
        run_id=run_id,
        created_at=_utc_now(),
        headless_override=headless_override,
        checkpoint_db_path=checkpoint_db_path,
        runs_dir=runs_dir,
        log=log,
        on_otp_wait=on_otp_wait,
    )


def resume_run(
    run_id: str,
    *,
    bot_id: str | None = None,
    profile_id: str | None = None,
    allow_draft: bool = False,
    headless_override: bool | None = None,
    bots_dir: Path | None = None,
    profiles_dir: Path | None = None,
    env_path: Path | None = None,
    env_override: dict[str, str] | None = None,
    checkpoint_db_path: Path | None = None,
    runs_dir: Path | None = None,
    log: Callable[[str], None] = print,
    on_otp_wait: Callable[[Any], None] | None = None,
) -> RunRecord:
    """Resume a previously recorded run, strictly bound to its original bot, profile, version, and inputs.

    Because checkpoint recovery cannot recreate a closed browser session, resuming after a
    process exit starts a fresh isolated browser context, requires reauthentication, re-establishes
    verified page state, and skips already-verified saved downloads.
    """
    prior = load_run_record(run_id, bot_id=bot_id, runs_dir=runs_dir)

    if bot_id and bot_id != prior.bot_id:
        raise ValueError(
            f"Run '{run_id}' belongs to bot '{prior.bot_id}', not '{bot_id}'."
        )
    if profile_id and profile_id != prior.account_profile:
        raise ValueError(
            f"Run '{run_id}' is bound to account profile '{prior.account_profile}', "
            f"not '{profile_id}'. Refusing to mix credentials."
        )

    if prior.status == RunStatus.COMPLETED:
        log(f"[completed] Run '{run_id}' is already completed. Outputs: {prior.output_paths}")
        return prior

    bot = load_bot(prior.bot_id, bots_dir=bots_dir)
    workflow, wf_path = load_workflow(bot, prior.workflow_file, bots_dir=bots_dir)
    if workflow.version != prior.workflow_version:
        raise ValueError(
            f"Run '{run_id}' is bound to workflow version '{prior.workflow_version}', "
            f"but '{wf_path.name}' is version '{workflow.version}'."
        )

    credentials = resolve_account_profile(
        prior.account_profile,
        bot_id=bot.bot_id,
        profiles_dir=profiles_dir,
        env_path=env_path,
        env_override=env_override,
    )

    validation = validate_workflow(
        bot,
        workflow,
        resolved_inputs=prior.inputs,
        portal_url=credentials.portal_url or bot.website,
        require_ready=not allow_draft,
    )
    if not validation.valid:
        joined = "\n  - ".join(validation.errors)
        raise ValueError(f"Workflow validation failed on resume:\n  - {joined}")

    log(
        f"[running] Resuming run '{run_id}' for bot '{prior.bot_id}' "
        f"(workflow v{prior.workflow_version}, profile '{prior.account_profile}')."
    )
    log(
        "[running] Note: Previous browser session is closed; starting a fresh browser context. "
        "Reauthentication and page navigation will be re-established, while already-verified "
        "downloads will not be repeated."
    )

    # Use a distinct checkpoint thread suffix for the fresh browser session while preserving run_id audit record
    return _execute_graph_with_live_browser(
        bot=bot,
        workflow=workflow,
        wf_path=wf_path,
        credentials=credentials,
        merged_inputs=prior.inputs,
        run_id=prior.run_id,
        created_at=prior.created_at,
        existing_output_paths=prior.output_paths,
        headless_override=headless_override,
        checkpoint_db_path=checkpoint_db_path,
        runs_dir=runs_dir,
        log=log,
        on_otp_wait=on_otp_wait,
    )

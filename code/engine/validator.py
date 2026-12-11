"""Pre-execution workflow validation, safe data substitution, and bot discovery."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .browser import is_domain_allowed
from .paths import BOTS_DIR, get_bot_config_path, get_bot_dir
from .profiles import ResolvedCredentials
from .schemas import ActionType, BotDefinition, TargetSpec, WorkflowDefinition, WorkflowStatus

TEMPLATE_TOKEN_RE = re.compile(r"\{([a-zA-Z0-9_.-]+)\}")
ALLOWED_PROFILE_FIELDS = {"portal_url", "username", "password"}

# Registered adapter names (kept in sync with engine.adapters.ADAPTER_REGISTRY)
REGISTERED_ADAPTERS = {
    "iq_submit_credentials",
    "iq_open_quote_management",
    "iq_search_prospect",
    "iq_open_prospect_record",
    "iq_open_upload_files",
    "iq_download_acord",
    "iq_download_attachments",
    "adp_submit_credentials",
    "adp_open_employee_notes",
    "adp_select_all_employees_filter",
    "adp_search_and_select_employee",
    "adp_export_employee_notes",
}

ACTIONS_REQUIRING_TARGET = {
    ActionType.FILL,
    ActionType.CLICK,
    ActionType.WAIT_FOR,
    ActionType.DOWNLOAD,
    ActionType.VERIFY,
    ActionType.SELECT_OPTION,
    ActionType.CHECK,
    ActionType.EXTRACT_TEXT,
    ActionType.CAPTURE_PDF,
    ActionType.HOVER,
    ActionType.UPLOAD_FILE,
}

ALLOWED_SCROLL_DIRECTIONS = {"into_view", "top", "bottom", "down", "up"}
ALLOWED_SWITCH_TAB_MODES = {"latest", "main", "index", "url_contains"}
ALLOWED_DIALOG_DECISIONS = {"accept", "dismiss"}
ALLOWED_CLICK_BUTTONS = {"left", "right", "middle"}
ALLOWED_CLOSE_TAB_SWITCH_MODES = {"latest", "main"}


@dataclass
class ValidationResult:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def list_bots(bots_dir: Path | None = None) -> list[BotDefinition]:
    """Discover all valid bot definitions under bots/<bot_id>/bot.json (excluding _template)."""
    root = bots_dir or BOTS_DIR
    if not root.exists():
        return []
    bots: list[BotDefinition] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        cfg_path = child / "bot.json"
        if cfg_path.exists():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            bots.append(BotDefinition.model_validate(raw))
    return bots


def load_bot(bot_id: str, bots_dir: Path | None = None) -> BotDefinition:
    cfg_path = (bots_dir / bot_id / "bot.json") if bots_dir else get_bot_config_path(bot_id)
    if not cfg_path.exists():
        raise FileNotFoundError(f"Bot configuration not found: {cfg_path}")
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    bot = BotDefinition.model_validate(raw)
    if bot.bot_id != bot_id:
        raise ValueError(
            f"Bot directory '{bot_id}' does not match bot_id '{bot.bot_id}' in {cfg_path}."
        )
    return bot


def load_workflow(
    bot: BotDefinition,
    workflow_file: str | Path | None = None,
    *,
    bots_dir: Path | None = None,
) -> tuple[WorkflowDefinition, Path]:
    bot_dir = (bots_dir / bot.bot_id) if bots_dir else get_bot_dir(bot.bot_id)
    if workflow_file is None:
        wf_path = bot_dir / bot.workflow_file
    else:
        candidate = Path(workflow_file)
        wf_path = candidate if candidate.is_absolute() else (bot_dir / candidate)

    if not wf_path.exists():
        raise FileNotFoundError(f"Workflow file not found: {wf_path}")
    raw = json.loads(wf_path.read_text(encoding="utf-8"))
    workflow = WorkflowDefinition.model_validate(raw)
    return workflow, wf_path


def _extract_tokens_from_value(value: Any) -> list[str]:
    tokens: list[str] = []
    if isinstance(value, str):
        tokens.extend(TEMPLATE_TOKEN_RE.findall(value))
    elif isinstance(value, dict):
        for v in value.values():
            tokens.extend(_extract_tokens_from_value(v))
    elif isinstance(value, list):
        for item in value:
            tokens.extend(_extract_tokens_from_value(item))
    return tokens


def substitute_data_template(
    value: str,
    inputs: dict[str, str],
    credentials: ResolvedCredentials | None = None,
    *,
    default_portal_url: str | None = None,
    variables: dict[str, str] | None = None,
    item: dict[str, Any] | None = None,
) -> str:
    """Safely substitute declared {input.*}, {profile.*}, {var.*}, and {item.*} tokens as plain data.

    Never evaluates expressions, code, or shell commands.
    """

    def replacer(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("input."):
            key = token[len("input.") :]
            if key not in inputs:
                raise KeyError(f"Missing workflow input '{key}' for template '{{{token}}}'.")
            return str(inputs[key])
        if token.startswith("profile."):
            field_name = token[len("profile.") :]
            if field_name not in ALLOWED_PROFILE_FIELDS:
                raise ValueError(f"Unsupported profile template field '{{{token}}}'.")
            if field_name == "portal_url":
                url = (credentials.portal_url if credentials else None) or default_portal_url
                if not url:
                    raise ValueError("Profile portal_url is not configured.")
                return url
            if credentials is None:
                raise ValueError(f"Credentials are required to resolve '{{{token}}}'.")
            return getattr(credentials, field_name)
        if token.startswith("var."):
            var_name = token[len("var.") :]
            if variables is None or var_name not in variables:
                raise KeyError(f"Missing runtime variable '{var_name}' for template '{{{token}}}'.")
            return str(variables[var_name])
        if token.startswith("item."):
            item_key = token[len("item.") :]
            if item is None or item_key not in item:
                raise KeyError(f"Missing loop item field '{item_key}' for template '{{{token}}}'.")
            return str(item[item_key])
        raise ValueError(f"Unsupported template token '{{{token}}}'.")

    return TEMPLATE_TOKEN_RE.sub(replacer, value)


def _validate_target(
    target: TargetSpec,
    step_id: str,
    label: str,
    errors: list[str],
    *,
    require_locator: bool = True,
) -> None:
    if target.unresolved:
        note = f" ({target.resolution_note})" if target.resolution_note else ""
        errors.append(f"Step '{step_id}' {label} is unresolved{note}.")
    elif require_locator and not target.has_locator():
        errors.append(
            f"Step '{step_id}' {label} has no usable locator (selectors, role, text, placeholder, or label)."
        )

    for regex_field in ("name_regex", "text_regex"):
        pattern = getattr(target, regex_field)
        if pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"Step '{step_id}' {label} has invalid {regex_field}: {exc}")


def _validate_local_path_value(path_str: str, label: str, errors: list[str]) -> None:
    cleaned = path_str.strip()
    if not cleaned:
        errors.append(f"{label} cannot be empty.")
        return
    if any(ch in cleaned for ch in '<>"|?*'):
        errors.append(f"{label} contains invalid Windows path characters: {cleaned}")
        return
    parts = Path(cleaned).parts
    if ".." in parts:
        errors.append(f"{label} must not contain parent traversal ('..'): {cleaned}")


def validate_workflow(
    bot: BotDefinition,
    workflow: WorkflowDefinition,
    *,
    resolved_inputs: dict[str, str] | None = None,
    portal_url: str | None = None,
    require_ready: bool = True,
) -> ValidationResult:
    """Validate a complete workflow before any browser session starts."""
    errors: list[str] = []
    warnings: list[str] = []

    merged_inputs = dict(bot.default_inputs)
    if resolved_inputs:
        merged_inputs.update(resolved_inputs)

    if workflow.bot_id != bot.bot_id:
        errors.append(
            f"Workflow bot_id '{workflow.bot_id}' does not match bot '{bot.bot_id}'."
        )

    if require_ready and workflow.status != WorkflowStatus.READY:
        errors.append(
            f"Workflow version '{workflow.version}' has status '{workflow.status.value}'. "
            "Draft workflows must be validated, tested, and promoted to 'ready' before normal execution."
        )

    for req_input in workflow.required_inputs:
        val = (merged_inputs.get(req_input) or "").strip()
        if not val:
            errors.append(f"Required input '{req_input}' is missing or empty.")

    if "download_root" in merged_inputs and merged_inputs["download_root"]:
        _validate_local_path_value(merged_inputs["download_root"], "Input 'download_root'", errors)

    if "output_root" in merged_inputs and merged_inputs["output_root"]:
        _validate_local_path_value(merged_inputs["output_root"], "Input 'output_root'", errors)

    seen_step_ids: set[str] = set()
    known_vars: set[str] = set()

    def _validate_step_list(steps: list[Any], *, in_loop: bool = False) -> None:
        for step in steps:
            if step.id in seen_step_ids:
                errors.append(f"Duplicate step ID '{step.id}'.")
            seen_step_ids.add(step.id)

            if step.adapter and step.adapter not in REGISTERED_ADAPTERS:
                errors.append(
                    f"Step '{step.id}' references unknown adapter '{step.adapter}'. "
                    f"Registered adapters: {', '.join(sorted(REGISTERED_ADAPTERS))}."
                )

            # Check all template tokens in params, target, conditionals, loop, and expected_result
            # (sub_steps are validated recursively with in_loop=True so inner save_as/{item.*} resolve properly)
            step_dump = step.model_dump(exclude={"sub_steps"})
            for token in _extract_tokens_from_value(step_dump):
                if token.startswith("input."):
                    key = token[len("input.") :]
                    if key not in merged_inputs or not str(merged_inputs[key]).strip():
                        errors.append(
                            f"Step '{step.id}' references missing or empty input '{{{token}}}'."
                        )
                elif token.startswith("profile."):
                    field_name = token[len("profile.") :]
                    if field_name not in ALLOWED_PROFILE_FIELDS:
                        errors.append(
                            f"Step '{step.id}' references unsupported profile token '{{{token}}}'."
                        )
                elif token.startswith("var."):
                    var_name = token[len("var.") :]
                    if var_name not in known_vars:
                        errors.append(
                            f"Step '{step.id}' references undeclared variable '{{{token}}}' "
                            "(no earlier step defines save_as with this name)."
                        )
                elif token.startswith("item."):
                    if not in_loop:
                        errors.append(
                            f"Step '{step.id}' references loop item token '{{{token}}}' outside a for_each loop."
                        )
                else:
                    errors.append(
                        f"Step '{step.id}' uses unsupported template expression '{{{token}}}'."
                    )

            # Validate optional conditional targets
            if step.skip_if_visible is not None:
                _validate_target(step.skip_if_visible, step.id, "skip_if_visible", errors)
            if step.only_if_visible is not None:
                _validate_target(step.only_if_visible, step.id, "only_if_visible", errors)

            # Validate action-specific parameters and targets
            if step.action == ActionType.NAVIGATE:
                raw_url = step.params.get("url")
                if not raw_url or not isinstance(raw_url, str):
                    errors.append(f"Step '{step.id}' (navigate) requires a string 'url' parameter.")
                elif "{var." not in raw_url and "{item." not in raw_url:
                    try:
                        resolved_url = substitute_data_template(
                            raw_url,
                            merged_inputs,
                            default_portal_url=portal_url or bot.website,
                        )
                        parsed = urlparse(resolved_url)
                        if parsed.scheme not in {"http", "https"}:
                            errors.append(
                                f"Step '{step.id}' (navigate) URL must use http or https: {resolved_url}"
                            )
                        elif not is_domain_allowed(parsed.hostname or "", bot.allowed_domains):
                            errors.append(
                                f"Step '{step.id}' (navigate) URL host '{parsed.hostname}' is outside "
                                f"allowed_domains {bot.allowed_domains}."
                            )
                    except Exception as exc:
                        errors.append(f"Step '{step.id}' (navigate) URL could not be resolved: {exc}")

            elif step.action == ActionType.FILL:
                if "value" not in step.params:
                    errors.append(f"Step '{step.id}' (fill) requires a 'value' parameter.")
                if "type_delay_ms" in step.params and not step.adapter:
                    try:
                        delay = int(step.params["type_delay_ms"])
                        if delay < 0 or delay > 1000:
                            errors.append(
                                f"Step '{step.id}' (fill) type_delay_ms must be between 0 and 1000."
                            )
                    except (TypeError, ValueError):
                        errors.append(
                            f"Step '{step.id}' (fill) type_delay_ms must be an integer."
                        )

            elif step.action == ActionType.CLICK and not step.adapter:
                if "button" in step.params:
                    btn = str(step.params["button"]).strip().lower()
                    if btn not in ALLOWED_CLICK_BUTTONS:
                        errors.append(
                            f"Step '{step.id}' (click) has invalid button '{btn}'. "
                            f"Allowed: {', '.join(sorted(ALLOWED_CLICK_BUTTONS))}."
                        )

            elif step.action == ActionType.PRESS_KEY and not step.adapter:
                key_val = step.params.get("key")
                if not isinstance(key_val, str) or not key_val.strip():
                    errors.append(f"Step '{step.id}' (press_key) requires a non-empty string 'key' parameter.")
                if "count" in step.params:
                    try:
                        cnt = int(step.params["count"])
                        if cnt < 1 or cnt > 50:
                            errors.append(
                                f"Step '{step.id}' (press_key) count must be between 1 and 50."
                            )
                    except (TypeError, ValueError):
                        errors.append(f"Step '{step.id}' (press_key) count must be an integer.")

            elif step.action == ActionType.HANDLE_DIALOG and not step.adapter:
                decision = str(step.params.get("decision", "accept")).strip().lower()
                if decision not in ALLOWED_DIALOG_DECISIONS:
                    errors.append(
                        f"Step '{step.id}' (handle_dialog) has invalid decision '{decision}'. "
                        f"Allowed: {', '.join(sorted(ALLOWED_DIALOG_DECISIONS))}."
                    )

            elif step.action == ActionType.CLOSE_TAB and not step.adapter:
                switch_to = str(step.params.get("switch_to", "latest")).strip().lower()
                if switch_to not in ALLOWED_CLOSE_TAB_SWITCH_MODES:
                    errors.append(
                        f"Step '{step.id}' (close_tab) has invalid switch_to '{switch_to}'. "
                        f"Allowed: {', '.join(sorted(ALLOWED_CLOSE_TAB_SWITCH_MODES))}."
                    )

            elif step.action == ActionType.UPLOAD_FILE and not step.adapter:
                if not bot.allow_file_upload:
                    errors.append(
                        f"Step '{step.id}' (upload_file) is blocked because bot.allow_file_upload is false. "
                        "Enable allow_file_upload=true in bot.json only for workflows authorized to upload files."
                    )
                raw_single = step.params.get("file_path")
                raw_multi = step.params.get("file_paths")
                upload_candidates: list[str] = []
                if isinstance(raw_single, str) and raw_single.strip():
                    upload_candidates.append(raw_single)
                if isinstance(raw_multi, list):
                    for item in raw_multi:
                        if isinstance(item, str) and item.strip():
                            upload_candidates.append(item)
                if not upload_candidates:
                    errors.append(
                        f"Step '{step.id}' (upload_file) requires 'file_path' (string) or 'file_paths' (non-empty list)."
                    )
                for raw_p in upload_candidates:
                    if "{var." not in raw_p and "{item." not in raw_p:
                        try:
                            resolved_p = substitute_data_template(
                                raw_p,
                                merged_inputs,
                                default_portal_url=portal_url or bot.website,
                            )
                            _validate_local_path_value(
                                resolved_p, f"Step '{step.id}' upload file path", errors
                            )
                        except Exception as exc:
                            errors.append(f"Step '{step.id}' upload file path invalid: {exc}")
                    elif ".." in Path(raw_p).parts:
                        errors.append(
                            f"Step '{step.id}' upload file path must not contain parent traversal ('..'): {raw_p}"
                        )

            elif step.action == ActionType.SELECT_OPTION and not step.adapter:
                if not any(k in step.params for k in ("value", "label", "index")):
                    errors.append(
                        f"Step '{step.id}' (select_option) requires 'value', 'label', or 'index' in params."
                    )

            elif step.action == ActionType.WRITE_FILE and not step.adapter:
                has_path = bool(step.params.get("path"))
                has_root_and_file = bool(step.params.get("output_root")) and bool(step.params.get("filename"))
                if not (has_path or has_root_and_file):
                    errors.append(
                        f"Step '{step.id}' (write_file) requires either 'path' or both 'output_root' and 'filename'."
                    )
                for path_key in ("output_root", "path"):
                    raw_p = step.params.get(path_key)
                    if isinstance(raw_p, str) and raw_p.strip():
                        if "{var." not in raw_p and "{item." not in raw_p:
                            try:
                                resolved_p = substitute_data_template(
                                    raw_p,
                                    merged_inputs,
                                    default_portal_url=portal_url or bot.website,
                                )
                                _validate_local_path_value(
                                    resolved_p, f"Step '{step.id}' {path_key}", errors
                                )
                            except Exception as exc:
                                errors.append(f"Step '{step.id}' {path_key} invalid: {exc}")
                        elif ".." in Path(raw_p).parts:
                            errors.append(
                                f"Step '{step.id}' {path_key} must not contain parent traversal ('..'): {raw_p}"
                            )

            elif step.action == ActionType.SCROLL and not step.adapter:
                direction = str(step.params.get("direction", "into_view")).strip().lower()
                if direction not in ALLOWED_SCROLL_DIRECTIONS:
                    errors.append(
                        f"Step '{step.id}' (scroll) has invalid direction '{direction}'. "
                        f"Allowed: {', '.join(sorted(ALLOWED_SCROLL_DIRECTIONS))}."
                    )

            elif step.action == ActionType.SWITCH_TAB and not step.adapter:
                mode = str(step.params.get("mode", "latest")).strip().lower()
                if mode not in ALLOWED_SWITCH_TAB_MODES:
                    errors.append(
                        f"Step '{step.id}' (switch_tab) has invalid mode '{mode}'. "
                        f"Allowed: {', '.join(sorted(ALLOWED_SWITCH_TAB_MODES))}."
                    )

            elif step.action == ActionType.CAPTURE_PDF and not step.adapter:
                has_path = bool(step.params.get("path"))
                has_root_and_file = bool(step.params.get("output_root")) and bool(step.params.get("filename"))
                if not (has_path or has_root_and_file):
                    errors.append(
                        f"Step '{step.id}' (capture_pdf) requires either 'path' or both 'output_root' and 'filename'."
                    )
                for path_key in ("output_root", "path"):
                    raw_p = step.params.get(path_key)
                    if isinstance(raw_p, str) and raw_p.strip():
                        if "{var." not in raw_p and "{item." not in raw_p:
                            try:
                                resolved_p = substitute_data_template(
                                    raw_p,
                                    merged_inputs,
                                    default_portal_url=portal_url or bot.website,
                                )
                                _validate_local_path_value(
                                    resolved_p, f"Step '{step.id}' {path_key}", errors
                                )
                            except Exception as exc:
                                errors.append(f"Step '{step.id}' {path_key} invalid: {exc}")
                        elif ".." in Path(raw_p).parts:
                            errors.append(
                                f"Step '{step.id}' {path_key} must not contain parent traversal ('..'): {raw_p}"
                            )

            elif step.action == ActionType.FOR_EACH and not step.adapter:
                if step.loop is None:
                    errors.append(f"Step '{step.id}' (for_each) requires a 'loop' specification.")
                else:
                    if step.loop.pagination.mode == "next_button":
                        if step.loop.pagination.next_button is None:
                            errors.append(
                                f"Step '{step.id}' (for_each) pagination mode 'next_button' requires pagination.next_button."
                            )
                        else:
                            _validate_target(
                                step.loop.pagination.next_button,
                                step.id,
                                "loop.pagination.next_button",
                                errors,
                            )
                    elif step.loop.pagination.mode == "scroll_container":
                        if step.loop.pagination.scroll_container is not None:
                            _validate_target(
                                step.loop.pagination.scroll_container,
                                step.id,
                                "loop.pagination.scroll_container",
                                errors,
                            )
                if not step.sub_steps:
                    errors.append(f"Step '{step.id}' (for_each) requires at least one entry in 'sub_steps'.")

            elif step.action == ActionType.DOWNLOAD:
                dl_root_param = step.params.get("download_root")
                if dl_root_param and isinstance(dl_root_param, str):
                    if "{var." not in dl_root_param and "{item." not in dl_root_param:
                        try:
                            resolved_dl = substitute_data_template(
                                dl_root_param,
                                merged_inputs,
                                default_portal_url=portal_url or bot.website,
                            )
                            _validate_local_path_value(
                                resolved_dl, f"Step '{step.id}' download_root", errors
                            )
                        except Exception as exc:
                            errors.append(f"Step '{step.id}' download_root invalid: {exc}")

            if step.action in ACTIONS_REQUIRING_TARGET and not step.adapter:
                if step.target is None:
                    errors.append(f"Step '{step.id}' ({step.action.value}) requires a target.")
                else:
                    _validate_target(step.target, step.id, "target", errors)
            elif step.target is not None:
                _validate_target(step.target, step.id, "target", errors)

            if step.expected_result.target is not None:
                _validate_target(
                    step.expected_result.target, step.id, "expected_result.target", errors
                )

            if step.action == ActionType.WAIT_FOR_MANUAL_OTP:
                if step.expected_result.target is None and step.target is None:
                    errors.append(
                        f"Step '{step.id}' (wait_for_manual_otp) requires an authenticated indicator target."
                    )

            if step.save_as:
                known_vars.add(step.save_as)

            if step.sub_steps:
                # Snapshot outer vars so inner sub_steps can read them and declare loop-local vars
                outer_vars = set(known_vars)
                _validate_step_list(step.sub_steps, in_loop=True)
                known_vars.update(outer_vars)

    _validate_step_list(workflow.steps, in_loop=False)

    return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)

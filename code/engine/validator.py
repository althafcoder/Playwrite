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
}

ACTIONS_REQUIRING_TARGET = {
    ActionType.FILL,
    ActionType.CLICK,
    ActionType.WAIT_FOR,
    ActionType.DOWNLOAD,
    ActionType.VERIFY,
}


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
) -> str:
    """Safely substitute declared {input.<key>} and {profile.<field>} tokens as plain data.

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

    seen_step_ids: set[str] = set()
    for step in workflow.steps:
        if step.id in seen_step_ids:
            errors.append(f"Duplicate step ID '{step.id}'.")
        seen_step_ids.add(step.id)

        if step.adapter and step.adapter not in REGISTERED_ADAPTERS:
            errors.append(
                f"Step '{step.id}' references unknown adapter '{step.adapter}'. "
                f"Registered adapters: {', '.join(sorted(REGISTERED_ADAPTERS))}."
            )

        # Check all template tokens in params, target, and expected_result
        step_dump = step.model_dump()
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
            else:
                errors.append(
                    f"Step '{step.id}' uses unsupported template expression '{{{token}}}'."
                )

        # Validate action-specific parameters and targets
        if step.action == ActionType.NAVIGATE:
            raw_url = step.params.get("url")
            if not raw_url or not isinstance(raw_url, str):
                errors.append(f"Step '{step.id}' (navigate) requires a string 'url' parameter.")
            else:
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

        elif step.action == ActionType.DOWNLOAD:
            dl_root_param = step.params.get("download_root")
            if dl_root_param and isinstance(dl_root_param, str):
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

    return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)

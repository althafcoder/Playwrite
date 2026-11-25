"""Focused tests for pre-execution workflow validation."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

CODE_DIR = Path(__file__).resolve().parents[1] / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.schemas import (
    ActionType,
    BotDefinition,
    ExpectedResult,
    TargetSpec,
    WorkflowDefinition,
    WorkflowStatus,
    WorkflowStep,
)
from engine.validator import load_bot, load_workflow, validate_workflow


def test_iq_acord_and_demo_portal_workflows_are_valid() -> None:
    for bot_id in ("iq_acord", "demo_portal"):
        bot = load_bot(bot_id)
        wf, _ = load_workflow(bot)
        result = validate_workflow(bot, wf, portal_url=bot.website, require_ready=True)
        assert result.valid, f"{bot_id} validation failed: {result.errors}"


def test_template_draft_and_unresolved_targets_rejected() -> None:
    template_dir = Path(__file__).resolve().parents[1] / "bots" / "_template"
    bot = BotDefinition.model_validate_json((template_dir / "bot.json").read_text(encoding="utf-8"))
    wf = WorkflowDefinition.model_validate_json(
        (template_dir / "workflow.v1.draft.json").read_text(encoding="utf-8")
    )

    res_ready = validate_workflow(bot, wf, portal_url=bot.website, require_ready=True)
    assert not res_ready.valid
    assert any("status 'draft'" in e for e in res_ready.errors)
    assert any("unresolved" in e.lower() for e in res_ready.errors)

    res_draft = validate_workflow(bot, wf, portal_url=bot.website, require_ready=False)
    assert not res_draft.valid
    assert any("unresolved" in e.lower() for e in res_draft.errors)


def test_unknown_action_rejected_by_pydantic() -> None:
    with pytest.raises(ValidationError):
        WorkflowStep(
            id="bad_step",
            name="Bad",
            action="execute_python",  # type: ignore[arg-type]
            expected_result=ExpectedResult(description="nope"),
        )


def test_duplicate_step_ids_disallowed_domain_missing_input_and_bad_path() -> None:
    bot = BotDefinition(
        bot_id="test_bot",
        name="Test Bot",
        website="https://allowed.example.com/",
        allowed_domains=["allowed.example.com"],
        workflow_file="workflow.v1.json",
        account_profile="demo_default",
        default_inputs={"download_root": r"C:\safe\..\escape"},
    )
    step1 = WorkflowStep(
        id="dup",
        name="Navigate evil",
        action=ActionType.NAVIGATE,
        params={"url": "https://evil.otherdomain.com/login"},
        expected_result=ExpectedResult(description="Loaded"),
    )
    step2 = WorkflowStep(
        id="dup",
        name="Fill missing input",
        action=ActionType.FILL,
        params={"value": "{input.missing_key}"},
        target=TargetSpec(description="Input", selectors=["#x"]),
        expected_result=ExpectedResult(description="Filled"),
    )
    step3 = WorkflowStep(
        id="bad_expr",
        name="Unsupported template",
        action=ActionType.FILL,
        params={"value": "{os.system}"},
        target=TargetSpec(description="Input", selectors=["#y"]),
        expected_result=ExpectedResult(description="Filled"),
    )
    wf = WorkflowDefinition(
        bot_id="test_bot",
        version="1.0.0",
        status=WorkflowStatus.READY,
        required_inputs=["missing_key"],
        steps=[step1, step2, step3],
    )

    result = validate_workflow(bot, wf, portal_url=bot.website, require_ready=True)
    assert not result.valid
    joined = "\n".join(result.errors)
    assert "Duplicate step ID 'dup'" in joined
    assert "outside allowed_domains" in joined
    assert "missing_key" in joined
    assert "parent traversal" in joined
    assert "unsupported template expression" in joined.lower()

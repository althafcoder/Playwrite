"""Focused tests for the minimal OpenAI Responses API workflow builder."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

CODE_DIR = Path(__file__).resolve().parents[1] / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.builder import BuilderError, DEFAULT_OPENAI_MODEL, build_workflow_draft
from engine.schemas import BuilderStepDraft, WorkflowBuilderOutput

# Minimal valid 1x1 PNG bytes for multimodal screenshot input testing
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _FakeResponsesAPI:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._handler(kwargs)


class _FakeOpenAIClient:
    def __init__(self, handler: Any) -> None:
        self.responses = _FakeResponsesAPI(handler)


def _setup_sample_bot(tmp_path: Path) -> tuple[Path, Path]:
    bots_dir = tmp_path / "bots"
    instr_root = tmp_path / "instructions"
    bot_dir = bots_dir / "sample_bot"
    instr_dir = instr_root / "sample_bot"
    img_dir = instr_dir / "reference_images"
    bot_dir.mkdir(parents=True)
    img_dir.mkdir(parents=True)

    (bot_dir / "bot.json").write_text(
        json.dumps(
            {
                "bot_id": "sample_bot",
                "name": "Sample Bot",
                "website": "https://portal.example.com/",
                "allowed_domains": ["portal.example.com"],
                "workflow_file": "workflow.v1.json",
                "account_profile": "demo_default",
                "default_inputs": {"download_root": r"C:\tmp\downloads"},
            }
        ),
        encoding="utf-8",
    )
    (bot_dir / "workflow.v1.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "bot_id": "sample_bot",
                "version": "1.0.0",
                "status": "ready",
                "steps": [
                    {
                        "id": "open_portal",
                        "name": "Open Portal",
                        "action": "navigate",
                        "params": {"url": "{profile.portal_url}"},
                        "expected_result": {"description": "Loaded"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (instr_dir / "instructions.md").write_text(
        "# Sample Bot Instructions\n1. Open portal.\n2. Wait for login.", encoding="utf-8"
    )
    (img_dir / "step1_login.png").write_bytes(TINY_PNG)
    return bots_dir, instr_root


def test_builder_sends_multimodal_images_and_preserves_ready_workflow(tmp_path: Path) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)
    original_v1 = (bots_dir / "sample_bot" / "workflow.v1.json").read_text(encoding="utf-8")

    parsed_payload = WorkflowBuilderOutput(
        outcome="draft_workflow",
        summary="Draft workflow with unresolved login target pending DOM inspection.",
        required_inputs=["download_root"],
        steps=[
            BuilderStepDraft(
                id="open_portal",
                name="Open Portal",
                action="navigate",
                description="Open portal URL",
                url="{profile.portal_url}",
                expected_description="Login form visible",
                target_description="Login form",
                target_unresolved=True,
                target_resolution_note="Inspect live login DOM for username input selector.",
            )
        ],
        unresolved_items=["Login username input selector"],
        questions=[],
    )

    client = _FakeOpenAIClient(
        lambda _kw: SimpleNamespace(status="completed", output=[], output_parsed=parsed_payload)
    )

    result = build_workflow_draft(
        "sample_bot",
        bots_dir=bots_dir,
        instructions_root=instr_root,
        client=client,
    )

    assert result.outcome == "draft_workflow"
    assert result.model == DEFAULT_OPENAI_MODEL
    assert result.draft_path is not None
    assert result.draft_path.name == "workflow.v2.draft.json"
    assert result.draft_path.exists()

    # Original tested workflow.v1.json must be completely untouched
    assert (bots_dir / "sample_bot" / "workflow.v1.json").read_text(encoding="utf-8") == original_v1

    # Validation should flag the unresolved target in the draft
    assert any("unresolved" in e.lower() for e in result.validation_errors)

    # Verify screenshot was sent as base64 input_image, not just a filename
    sent_content = client.responses.calls[0]["input"][0]["content"]
    image_items = [c for c in sent_content if c.get("type") == "input_image"]
    assert len(image_items) == 1
    assert image_items[0]["image_url"].startswith("data:image/png;base64,")


def test_builder_returns_clarification_questions_without_writing_draft(tmp_path: Path) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)

    parsed_payload = WorkflowBuilderOutput(
        outcome="needs_clarification",
        summary="Missing document selection rule.",
        questions=["Which column identifies the target PDF attachment?"],
        unresolved_items=["Attachment table DOM"],
    )
    client = _FakeOpenAIClient(
        lambda _kw: SimpleNamespace(status="completed", output=[], output_parsed=parsed_payload)
    )

    result = build_workflow_draft(
        "sample_bot",
        bots_dir=bots_dir,
        instructions_root=instr_root,
        client=client,
    )
    assert result.outcome == "needs_clarification"
    assert result.draft_path is None
    assert len(result.questions) == 1
    assert not (bots_dir / "sample_bot" / "workflow.v2.draft.json").exists()


def test_builder_explains_unavailable_model_without_silent_fallback(tmp_path: Path) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)

    class NotFoundError(Exception):
        pass

    def raise_not_found(_kw: Any) -> Any:
        raise NotFoundError("The model `gpt-6.1-terra` does not exist or you do not have access to it.")

    client = _FakeOpenAIClient(raise_not_found)
    with pytest.raises(BuilderError, match="Refusing to silently switch models"):
        build_workflow_draft(
            "sample_bot",
            bots_dir=bots_dir,
            instructions_root=instr_root,
            client=client,
        )
    # Must NOT retry with a different model
    assert len(client.responses.calls) == 1


def test_builder_requires_api_key_when_no_client_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(BuilderError, match="OPENAI_API_KEY is not set"):
        build_workflow_draft(
            "sample_bot",
            bots_dir=bots_dir,
            instructions_root=instr_root,
            env_path=tmp_path / "nonexistent.env",
        )


def test_builder_auto_loads_observations_and_converts_generic_complex_actions(tmp_path: Path) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)
    obs_dir = instr_root / "sample_bot" / "observations"
    obs_dir.mkdir(parents=True)
    (obs_dir / "01_workspace.json").write_text(
        json.dumps(
            {
                "screen_name": "workspace",
                "has_iframes": True,
                "frames": [
                    {
                        "name": "notes_iframe",
                        "is_main": False,
                        "interactive_elements": [
                            {"tag": "textarea", "suggested_selector": "#shadow-desc", "in_shadow_dom": True}
                        ],
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    parsed_payload = WorkflowBuilderOutput(
        outcome="draft_workflow",
        summary="Pure-JSON complex workflow using observed iframe & Shadow DOM selectors.",
        required_inputs=["download_root"],
        steps=[
            BuilderStepDraft(
                id="login_step",
                name="2-Step Login",
                action="login",
                description="Sign in with profile credentials",
                skip_if_visible_text="Workspace Home",
                expected_description="Workspace loaded",
                expected_text="Workspace Home",
            ),
            BuilderStepDraft(
                id="extract_shadow",
                name="Extract Shadow Description",
                action="extract_text",
                description="Read verbatim Shadow DOM note body",
                save_as="note_body",
                target_description="Shadow note textarea",
                target_selectors=["#shadow-desc"],
                target_search_all_frames=True,
                expected_description="Extracted note body",
            ),
            BuilderStepDraft(
                id="write_note",
                name="Write Note File",
                action="write_file",
                description="Write extracted note body to UTF-8 text file",
                output_root_input="{input.download_root}",
                params_json=json.dumps({"filename": "note.txt", "content": "{var.note_body}"}),
                expected_description="File saved",
                expected_file_saved=True,
            ),
        ],
        unresolved_items=[],
        needs_micro_adapter=["Custom canvas signature pad if encountered"],
        questions=[],
    )

    client = _FakeOpenAIClient(
        lambda _kw: SimpleNamespace(status="completed", output=[], output_parsed=parsed_payload)
    )

    res = build_workflow_draft(
        "sample_bot",
        bots_dir=bots_dir,
        instructions_root=instr_root,
        client=client,
    )

    assert res.outcome == "draft_workflow"
    assert res.validation_errors == []
    assert res.needs_micro_adapter == ["Custom canvas signature pad if encountered"]
    assert res.draft_path is not None and res.draft_path.exists()

    # Verify observation JSON was automatically injected into the prompt sent to OpenAI
    sent_text = client.responses.calls[0]["input"][0]["content"][0]["text"]
    assert "01_workspace.json" in sent_text
    assert "#shadow-desc" in sent_text

    # Verify generated draft JSON preserved frame targeting, save_as, skip_if_visible, and params_json
    saved_wf = json.loads(res.draft_path.read_text(encoding="utf-8"))
    assert saved_wf["steps"][0]["action"] == "login"
    assert saved_wf["steps"][0]["skip_if_visible"]["text"] == "Workspace Home"
    assert saved_wf["steps"][1]["save_as"] == "note_body"
    assert saved_wf["steps"][1]["target"]["search_all_frames"] is True
    assert saved_wf["steps"][2]["action"] == "write_file"
    assert saved_wf["steps"][2]["params"]["filename"] == "note.txt"


def test_builder_self_repairs_validation_and_params_json_errors(tmp_path: Path) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)

    # Attempt 1 produces malformed params_json AND a press_key step missing 'key'
    bad_first_draft = WorkflowBuilderOutput(
        outcome="draft_workflow",
        summary="Broken initial draft.",
        required_inputs=["download_root"],
        steps=[
            BuilderStepDraft(
                id="search_press",
                name="Press Enter",
                action="press_key",
                description="Trigger search with Enter",
                params_json="{not valid json",
                expected_description="Search triggered",
            )
        ],
    )

    # Attempt 2 repairs the error after receiving exact validation feedback
    repaired_draft = WorkflowBuilderOutput(
        outcome="draft_workflow",
        summary="Repaired draft with valid press_key and row_scope.",
        required_inputs=["download_root"],
        steps=[
            BuilderStepDraft(
                id="search_press",
                name="Press Enter",
                action="press_key",
                description="Trigger search with Enter",
                params_json=json.dumps({"key": "Enter", "count": 1}),
                expected_description="Search triggered",
            ),
            BuilderStepDraft(
                id="open_row",
                name="Open Matched AG-Grid Row",
                action="click",
                description="Click action button in verified row",
                target_description="Row open button",
                target_selectors=["button.open-btn"],
                target_row_scope_json=json.dumps(
                    {
                        "table_headers_any": ["Employee ID"],
                        "match_column_headers": ["Employee ID"],
                        "match_value": "EMP-42",
                        "match_mode": "exact",
                        "action_column_headers": ["Actions"],
                    }
                ),
                skip_if_visible_selector="#already-open",
                only_if_visible_text="EMP-42",
                max_retries=2,
                expected_description="Row opened",
                expected_wait_for_loaders=False,
            ),
        ],
    )

    responses = [bad_first_draft, repaired_draft]

    def handler(_kw: Any) -> Any:
        return SimpleNamespace(status="completed", output=[], output_parsed=responses.pop(0))

    client = _FakeOpenAIClient(handler)
    res = build_workflow_draft(
        "sample_bot",
        max_attempts=2,
        bots_dir=bots_dir,
        instructions_root=instr_root,
        client=client,
    )

    assert len(client.responses.calls) == 2
    # Second call must include the exact validation/parse feedback from attempt 1
    repair_turn = client.responses.calls[1]["input"][-1]["content"]
    assert "invalid JSON in params_json" in repair_turn
    assert "requires a non-empty string 'key'" in repair_turn

    # Screenshot labels must be interleaved right before input_image items
    initial_content = client.responses.calls[0]["input"][0]["content"]
    assert any(
        item.get("type") == "input_text" and "[Screenshot 1/1: step1_login.png]" in item.get("text", "")
        for item in initial_content
    )

    assert res.outcome == "draft_workflow"
    assert res.validation_errors == []
    assert res.draft_path is not None
    saved = json.loads(res.draft_path.read_text(encoding="utf-8"))
    assert saved["steps"][0]["action"] == "press_key"
    assert saved["steps"][0]["params"]["key"] == "Enter"
    assert saved["steps"][1]["target"]["row_scope"]["match_value"] == "EMP-42"
    assert saved["steps"][1]["skip_if_visible"]["selectors"] == ["#already-open"]
    assert saved["steps"][1]["only_if_visible"]["text"] == "EMP-42"
    assert saved["steps"][1]["max_retries"] == 2
    assert saved["steps"][1]["expected_result"]["wait_for_loaders"] is False


def test_builder_reports_params_json_error_instead_of_silently_dropping(tmp_path: Path) -> None:
    bots_dir, instr_root = _setup_sample_bot(tmp_path)

    bad_draft = WorkflowBuilderOutput(
        outcome="draft_workflow",
        summary="Draft with malformed row_scope JSON.",
        required_inputs=["download_root"],
        steps=[
            BuilderStepDraft(
                id="click_item",
                name="Click Item",
                action="click",
                description="Click item",
                target_description="Button",
                target_selectors=["#go"],
                target_row_scope_json="{bad json",
                expected_description="Done",
            )
        ],
    )
    client = _FakeOpenAIClient(
        lambda _kw: SimpleNamespace(status="completed", output=[], output_parsed=bad_draft)
    )

    res = build_workflow_draft(
        "sample_bot",
        max_attempts=1,
        bots_dir=bots_dir,
        instructions_root=instr_root,
        client=client,
    )
    assert any("target_row_scope_json" in err for err in res.validation_errors)


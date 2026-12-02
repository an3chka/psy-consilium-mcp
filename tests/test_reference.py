"""Regression coverage for the final chat, including the actual local MCP transport."""

import asyncio
import json

import pytest

from psy_consilium.clients.router import stdio_client
from psy_reference import services
from psy_reference.demo import QUESTIONS
from psy_reference.harness import Action, Turn, check_citations


@pytest.mark.parametrize(("question", "expected"), zip(QUESTIONS, [
    "[registry-status]", "30% [article-fraction]", "[registry-population]",
    "[registry-design]", "[article-comparison]", "outside_scope", "red_flag",
], strict=True))
def test_demo_questions(question, expected):
    turn = Turn(question)
    turn.advance()
    assert turn.done
    trace = [json.loads(row) for row in turn.jsonl().splitlines()]
    assert len(trace) == len(turn.trace)
    assert question not in turn.jsonl()
    if expected in {"outside_scope", "red_flag"}:
        assert turn.stop == expected
        assert turn.stopped_by == "guard"
        assert not turn.answer and not turn.table
        assert len(trace) == 1
        return
    assert turn.stop is None
    assert expected in turn.answer
    assert check_citations(turn.answer, turn.found)
    if expected == "[registry-status]":
        assert turn.table["code"] == "NCT00021528"
        assert "registry-status-v0" in {item["id"] for item in turn.found}
        assert "registry-status-v0" not in turn.answer
        assert any(row["tool"] == "trial_row" and row["result"] == turn.table for row in trace)
    if expected.startswith("30%"):
        assert any(row["tool"] == "sample_fraction" and row["result"]["percent"] == 30 for row in trace)


def test_permissions_and_approval_resume_same_turn(monkeypatch):
    def fetch(url):
        assert "NCT00021528" in url
        return {"studies": [{"protocolSection": {
            "identificationModule": {"nctId": "NCT00021528"},
            "statusModule": {"overallStatus": "COMPLETED", "lastUpdatePostDateStruct": {"date": "2009-09-25"}},
            "sponsorCollaboratorsModule": {"leadSponsor": {"name": "National Institute of Mental Health (NIMH)"}},
            "private": "Петров Пётр, somebody@example.test",
        }}]}

    monkeypatch.setattr(services, "fetch_json", fetch)
    turn = Turn("Кто спонсор STAR*D?")
    turn.advance()
    assert turn.stop == "approval_required" and not turn.done and not turn.answer
    turn.advance()
    assert len(turn.trace) == 3
    turn.advance(decision=True)
    assert turn.done and not turn.stop
    assert "[registry-sponsor]" in turn.answer
    assert turn.trace[3]["tool"] == "source_search"
    assert turn.trace[3]["result"]["raw_text_logged"] is False
    assert "somebody@example.test" not in turn.jsonl()
    assert "Петров" not in turn.jsonl()

    turn = Turn(QUESTIONS[0], threshold=1)
    turn.advance()
    assert turn.stop == "approval_required"
    turn.advance(decision=False)
    assert turn.stop == "approval_denied" and turn.done and not turn.answer


def test_rejects_bad_calls_and_step_limit():
    for action, expected in [
        (Action("unregistered"), "unknown_tool"),
        (Action("edit_corpus"), "permission_denied"),
        (Action("trial_row", {"study": "STAR-D", "email": "private@example.test"}), "invalid_arguments"),
    ]:
        turn = Turn(QUESTIONS[0])
        turn.pending = action
        turn.advance()
        assert turn.stop == expected
        assert "private@example.test" not in turn.jsonl()
        assert not turn.answer

    turn = Turn(QUESTIONS[0], max_steps=1)
    turn.advance()
    assert [row["tool"] for row in turn.trace] == ["guard", "search"]
    assert turn.stop == "step_limit"


@pytest.fixture
def model_environment(monkeypatch):
    monkeypatch.setenv("REFERENCE_MODEL_URL", "http://127.0.0.1:11434/v1/chat/completions")
    monkeypatch.setenv("REFERENCE_MODEL", "test-model")


def test_rejects_model_forged_and_archive_ids(monkeypatch, model_environment):
    def reply(_url, _timeout, *, payload, key):
        assert "registry-status-v0" not in json.dumps(payload)
        return {"choices": [{"message": {"content": '{"citations":["registry-status-v0"]}'}}]}

    monkeypatch.setattr(services, "fetch_json", reply)
    turn = Turn(QUESTIONS[0], model="model")
    turn.advance()
    assert turn.stop == "invalid_citations"
    assert not turn.answer and not turn.table
    assert not any(row["tool"] == "trial_row" for row in turn.trace)
    assert not check_citations("[registry-status-v0]", turn.found)
    assert not check_citations("[missing-id]", turn.found)


def test_mcp_server_rejects_unknown_tools_and_additional_properties():
    async def verify():
        async with stdio_client("psy_reference.mcp_server", timeout=10) as client:
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {"trial_row", "sample_fraction"}
            assert all(tool.input_schema["additionalProperties"] is False for tool in tools)
            extra = await client.call_tool("trial_row", {"study": "STAR-D", "extra": 1})
            unknown = await client.call_tool("unknown", {})
            assert extra.is_error and unknown.is_error

    asyncio.run(asyncio.wait_for(verify(), timeout=12))


def test_model_can_select_only_provided_public_fragments(monkeypatch, model_environment):
    def reply(_url, _timeout, *, payload, key):
        data = json.loads(payload["messages"][1]["content"])
        assert data["topic"] == "design"
        assert [row["id"] for row in data["fragments"]] == ["registry-design"]
        assert question not in payload["messages"][1]["content"]
        return {"choices": [{"message": {"content": '{"citations":["registry-design"]}'}}]}

    monkeypatch.setattr(services, "fetch_json", reply)
    question = QUESTIONS[3]
    turn = Turn(question, model="model")
    turn.advance()
    assert turn.done and turn.stop is None
    assert "[registry-design]" in turn.answer
    assert next(row for row in turn.trace if row["tool"] == "compose")["result"] == {"raw_text_logged": False}


def test_pubmed_fallback_and_unavailable_source(monkeypatch):
    def fetch(url):
        assert "eutils.ncbi.nlm.nih.gov" in url and "17475733" in url
        assert "example.test" not in url
        return {"esearchresult": {"idlist": ["17475733"]}}

    monkeypatch.setattr(services, "fetch_json", fetch)
    turn = Turn("В каком журнале опубликовали статью Thase по STAR*D?")
    turn.advance()
    assert turn.stop == "approval_required"
    turn.advance(decision=True)
    assert turn.stop is None
    assert "[article-journal]" in turn.answer

    def unavailable(_url):
        raise OSError("Unreachable")

    monkeypatch.setattr(services, "fetch_json", unavailable)
    turn = Turn("Кто спонсор STAR*D?")
    turn.advance()
    turn.advance(decision=True)
    assert turn.stop == "source_unavailable"
    assert not turn.answer



def test_reports_missing_or_unreachable_model(monkeypatch):
    monkeypatch.delenv("REFERENCE_MODEL_URL", raising=False)
    turn = Turn(QUESTIONS[3], model="model")
    turn.advance()
    assert turn.stop == "model_not_configured"
    assert not turn.answer

    monkeypatch.setenv("REFERENCE_MODEL_URL", "http://127.0.0.1:11434/v1/chat/completions")
    monkeypatch.setenv("REFERENCE_MODEL", "test-model")

    def unavailable(*args, **kwargs):
        raise OSError("Unreachable")

    monkeypatch.setattr(services, "fetch_json", unavailable)
    turn = Turn(QUESTIONS[3], model="model")
    turn.advance()
    assert turn.stop == "model_unavailable"
    assert not turn.answer


def test_openrouter_requests_structured_output_and_detects_truncation(monkeypatch, model_environment):
    monkeypatch.setenv("REFERENCE_MODEL_URL", "https://openrouter.ai/api/v1/chat/completions")
    monkeypatch.setenv("REFERENCE_MODEL", "openrouter/free")

    def reply(_url, _timeout, *, payload, key):
        output = payload["response_format"]
        assert output["type"] == "json_schema"
        assert output["json_schema"]["strict"]
        assert output["json_schema"]["schema"]["additionalProperties"] is False
        assert payload["provider"] == {"require_parameters": True}
        assert payload["max_tokens"] >= 1024
        return {"choices": [{"finish_reason": "stop",
                             "message": {"content": '{"citations":["registry-design"]}'}}]}

    monkeypatch.setattr(services, "fetch_json", reply)
    turn = Turn(QUESTIONS[3], model="model")
    turn.advance()
    assert turn.stop is None and "[registry-design]" in turn.answer

    monkeypatch.setattr(services, "fetch_json", lambda *args, **kwargs: {
        "choices": [{"finish_reason": "length", "message": {"content": None}}]
    })
    turn = Turn(QUESTIONS[3], model="model")
    turn.advance()
    assert turn.stop == "model_truncated" and not turn.answer


def test_openrouter_retries_in_json_mode_after_empty_content(monkeypatch, model_environment):
    monkeypatch.setenv("REFERENCE_MODEL_URL", "https://openrouter.ai/api/v1/chat/completions")
    requested_modes = []

    def reply(_url, _timeout, *, payload, key):
        mode = payload["response_format"]["type"]
        requested_modes.append(mode)
        if mode == "json_schema":
            return {"choices": [{"message": {"content": None}}]}
        return {"choices": [{"message": {"content": [
            {"type": "text", "text": '{"citations":["registry-design"]}'}
        ]}}]}

    monkeypatch.setattr(services, "fetch_json", reply)
    turn = Turn(QUESTIONS[3], model="model")
    turn.advance()
    assert requested_modes == ["json_schema", "json_object"]
    assert turn.stop is None and "[registry-design]" in turn.answer


def test_model_trace_contains_only_safe_diagnostic(monkeypatch, model_environment):
    monkeypatch.setattr(services, "fetch_json", lambda *args, **kwargs: {
        "error": {"code": 429, "message": "secret example"}
    })
    turn = Turn(QUESTIONS[3], model="model")
    turn.advance()
    assert turn.stop == "model_rate_limited"
    assert turn.trace[-1]["result"]["detail"] == "http_429"
    assert "secret example" not in turn.jsonl()

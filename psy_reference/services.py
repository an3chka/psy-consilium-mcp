"""Controlled boundaries for skills, MCP, public source fallback and the model."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from jsonschema import validate

from psy_consilium.clients.router import stdio_client, structured_content
from psy_reference.contracts import MCP_OUTPUTS, object_schema
from psy_reference.rag import CORPUS, chunk_documents

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
PUBMED = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
TRIALS = "https://clinicaltrials.gov/api/v2/studies"


def skill_parts(name: str) -> tuple[dict, str]:
    _, frontmatter, instructions = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8").split("---", 2)
    metadata = dict(line.split(": ", 1) for line in frontmatter.strip().splitlines())
    if metadata["name"] != name or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError("Invalid skill manifest")
    return metadata, instructions.strip()


def scan() -> list[str]:
    return sorted(path.parent.name for path in SKILLS.glob("*/SKILL.md"))


def catalog() -> list[dict]:
    return [skill_parts(name)[0] for name in scan()]


def read_skill(skill: str) -> str:
    return skill_parts(skill)[1]


def run_script(skill: str, script: str, fragment_id: str) -> dict:
    # Only the named entry point in this skill is executable, including after resolving symlinks.
    if skill not in scan() or script != "prepare.py":
        raise ValueError("Unknown skill entry point")
    directory = SKILLS / skill / "scripts"
    target = directory / script
    if target.resolve() != target.absolute() or not target.is_file():
        raise ValueError("Invalid script path")
    result = subprocess.run(
        [sys.executable, "-I", str(target)], input=json.dumps({"fragment_id": fragment_id}),
        capture_output=True, text=True, timeout=4, check=True, cwd=directory,
        env={},
    )
    return json.loads(result.stdout)


async def _mcp_call(name: str, arguments: dict) -> dict:
    async with stdio_client("psy_reference.mcp_server", timeout=10) as client:
        response = await client.call_tool(name, arguments)
        if response.is_error:
            raise ValueError("MCP returned an error")
        result = structured_content(response.model_dump(mode="json", by_alias=True, exclude_none=True))
        validate(result, MCP_OUTPUTS[name])
        return result


def call_mcp(name: str, **arguments) -> dict:
    return asyncio.run(asyncio.wait_for(_mcp_call(name, arguments), timeout=12))


def fetch_json(url: str, timeout: int = 8, *, payload: dict | None = None, key: str = "") -> dict:
    headers = {"User-Agent": "psy-reference/1.0 (student project)", "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, json.dumps(payload).encode() if payload is not None else None, headers)
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read(2_000_000))


def source_search(topic: str) -> tuple[str, list[dict], str]:
    """Search the original project's public APIs with predefined, de-identified queries."""
    provider = "PubMed" if topic in {"comparison", "fraction", "journal"} else "ClinicalTrials.gov"
    try:
        if provider == "PubMed":
            term = "17475733[uid] AND Thase[Author]"
            if topic == "journal":
                term += ' AND "Am J Psychiatry"[Journal]'
            params = urlencode({"db": "pubmed", "term": term,
                                "retmax": 1, "retmode": "json", "tool": "psy-reference"})
            found = "17475733" in fetch_json(f"{PUBMED}?{params}")["esearchresult"]["idlist"]
        else:
            params = urlencode({"query.term": "NCT00021528", "pageSize": 5,
                                "fields": "NCTId,OverallStatus,LastUpdatePostDate,LeadSponsorName"})
            studies = fetch_json(f"{TRIALS}?{params}")["studies"]
            found = any(
                entry["protocolSection"]["identificationModule"]["nctId"] == "NCT00021528"
                and entry["protocolSection"]["statusModule"]["overallStatus"] == "COMPLETED"
                and entry["protocolSection"]["statusModule"]["lastUpdatePostDateStruct"]["date"] == "2009-09-25"
                and (topic != "sponsor" or
                     entry["protocolSection"]["sponsorCollaboratorsModule"]["leadSponsor"]["name"]
                     == "National Institute of Mental Health (NIMH)")
                for entry in studies
            )
    except (OSError, KeyError, TypeError, ValueError):
        return provider, [], "unavailable"
    if not found:
        return provider, [], "no_match"
    # Supplement the indexed sections with reviewed descriptions of fields
    # confirmed by searches against the same approved documents.
    supplementary = {
        "sponsor": {
            "id": "registry-sponsor", "text": "В реестре спонсором STAR*D указан Национальный институт психического здоровья США (NIMH).",
            "url": "https://clinicaltrials.gov/study/NCT00021528", "version": "2009-09-25",
        },
        "journal": {
            "id": "article-journal", "text": "Статья Thase и соавторов по STAR*D опубликована в The American Journal of Psychiatry.",
            "url": "https://pubmed.ncbi.nlm.nih.gov/17475733/", "version": "2007",
        },
    }
    if topic in supplementary:
        return provider, [dict(supplementary[topic], topic=topic, superseded=False, score=None,
                               source=provider, origin=f"Поиск · {provider}")], "verified"
    return provider, [
        dict(fragment, score=None, origin=f"Поиск · {provider}")
        for fragment in chunk_documents(CORPUS) if fragment["topic"] == topic and not fragment["superseded"]
    ], "verified"


ANSWER_PROMPT = """Ты составляешь ответ учебного справочника из предоставленных фрагментов.
Верни только JSON вида {"citations":["id"]}. Укажи ID каждого выбранного фрагмента.
Выбирай только фрагменты, которые отвечают на заданную тему. Если материала нет,
верни {"citations":[]}. Не возвращай свободный текст, числа, коды и строки таблицы.
Итоговый текст соберёт приложение из выбранных фрагментов и результата MCP."""


class ModelError(Exception):
    """Report a safe reason without including service responses or credentials."""

    def __init__(self, reason: str, detail: str):
        self.reason = reason
        self.detail = detail


def model_configured() -> bool:
    return all(os.getenv(name, "").strip() for name in ("REFERENCE_MODEL_URL", "REFERENCE_MODEL"))


def _model_service_error(code: int) -> ModelError:
    reasons = {
        400: "model_request_rejected",
        401: "model_access_denied",
        402: "model_credit_limit",
        403: "model_access_denied",
        404: "model_request_rejected",
        429: "model_rate_limited",
    }
    return ModelError(reasons.get(code, "model_unavailable"), f"http_{code}")


def _model_citations(url: str, payload: dict) -> list[str]:
    try:
        result = fetch_json(url, 20, payload=payload, key=os.getenv("REFERENCE_MODEL_KEY", ""))
    except HTTPError as exc:
        raise _model_service_error(exc.code) from None
    except OSError:
        raise ModelError("model_unavailable", "connection_failed") from None
    except ValueError:
        raise ModelError("model_invalid_response", "body_not_json") from None

    if isinstance(result, dict) and isinstance(result.get("error"), dict):
        code = result["error"].get("code")
        if type(code) is int and 400 <= code <= 599:
            raise _model_service_error(code)
        raise ModelError("model_unavailable", "provider_error")
    try:
        choice = result["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ModelError("model_truncated", "finish_length")
        if choice.get("finish_reason") in {"error", "content_filter"}:
            raise ModelError("model_unavailable", "provider_stopped")
        content = choice["message"]["content"]
    except (AttributeError, IndexError, KeyError, TypeError):
        raise ModelError("model_invalid_response", "missing_message") from None

    if isinstance(content, list):
        content = "".join(
            part["text"] for part in content if isinstance(part, dict)
            and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    if not isinstance(content, str) or not content.strip():
        raise ModelError("model_invalid_response", "empty_content")

    content = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL | re.IGNORECASE)
    try:
        selected = json.loads(fenced[1] if fenced else content)
    except ValueError:
        raise ModelError("model_invalid_response", "content_not_json") from None
    if not isinstance(selected, dict) or set(selected) != {"citations"} or not isinstance(selected["citations"], list):
        raise ModelError("model_invalid_response", "unexpected_json_shape")
    return selected["citations"]


def compose(topic: str, fragments: list[dict], model: str) -> list[str]:
    if model == "extract":
        return [fragments[0]["id"]]
    if not model_configured():
        raise ModelError("model_not_configured", "missing_settings")

    url = os.environ["REFERENCE_MODEL_URL"].strip()
    payload = {
        "model": os.environ["REFERENCE_MODEL"].strip(),
        "temperature": 0,
        "max_tokens": 1024,
        "stream": False,
        "messages": [
            {"role": "system", "content": ANSWER_PROMPT},
            {"role": "user", "content": json.dumps({"topic": topic, "fragments": fragments}, ensure_ascii=False)},
        ],
    }
    if urlsplit(url).hostname != "openrouter.ai":
        return _model_citations(url, payload)

    payload["response_format"] = {
        "type": "json_schema",
        "json_schema": {
            "name": "reference_citations",
            "strict": True,
            "schema": object_schema(citations={"type": "array", "items": {"type": "string"}}),
        },
    }
    payload["provider"] = {"require_parameters": True}
    payload["plugins"] = [{"id": "response-healing"}]
    try:
        return _model_citations(url, payload)
    except ModelError as exc:
        # Some free providers support JSON mode but reject or ignore a strict schema.
        # Retry once, preserving the prompt and the same local citation validation.
        if exc.reason not in {"model_request_rejected", "model_invalid_response", "model_truncated"}:
            raise
        if exc.detail == "body_not_json":
            raise
    payload["response_format"] = {"type": "json_object"}
    return _model_citations(url, payload)

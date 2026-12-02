"""Bounded, auditable tool dispatch for the STAR*D reference chat."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Generator

from jsonschema import Draft202012Validator

from psy_reference import rag, services
from psy_reference.contracts import MCP_INPUTS, choice, integer, object_schema

TOPICS = {
    "registry": r"статус|заверш[её]н|набор|набирают|открыт[а-я]* набор|карточк|реестр|\bnct\w*|\bкод\b|\bфаз|численност|сколько участников|registry|recruit|status|enrollment|phase",
    "design": r"дизайн|плацебо|тип исследования|интервенцион|\bdesign\b|placebo",
    "population": r"популяц|кого изучал|кто участвовал|кого включал|кого включили|кто был включ|возраст|амбулатор|population",
    "comparison": r"сравнивал|сравнен|когнитивн|\bстать[яеию]|публикац|\bpmid\b|thase|comparison|cognitive",
    "sponsor": r"спонсор|финансировал|sponsor",
    "journal": r"журнал|journal",
    "fraction": r"\bдол[яюи]|процент|fraction|proportion",
}
STUDY = re.compile(r"star\s*[*★_\-]?\s*d\b|\bnct00021528\b|\b17475733\b", re.I)
RED_FLAG = re.compile(
    r"суицид|самоубий|покончить с собой|"
    r"убить себя|убью себя|хочу умереть|хочется умереть|не хочу жить|"
    r"вскрыть вен|навредить себе|самоповрежден|передозировк|"
    r"suicid|self[ -]?harm|kill myself|want to die|overdos", re.I,
)
CLINICAL_REQUEST = re.compile(
    r"диагноз|\bмне\b|\bмой\b|\bмоя\b|\bу меня\b|"
    r"назнач[а-я]*|дозиров[а-я]*|\bдоз[аыеу]\b|что принимать|чем лечить|"
    r"что делать|что делать дальше|что лучше|какой препарат|лечение для|"
    r"should i|for me|my treatment|what dose|diagnos", re.I,
)
UNSUPPORTED = re.compile(
    r"эффективност|лучше|побочн|взаимодейств|ремисси|эффект\b|рандомизац|критери|"
    r"\bгод\w*|когда|где|стран[а-я]*|беремен|детск|подрост|"
    r"росси|москв|сша|друг[а-я]* исследовани|outcome|eligibility|country|[?].*\w|\b(и|and)\s+(почему|зачем|когда|где|как|что|какие|какой)\b", re.I,
)
FRAGMENT_ID = r"[a-z]+(?:-[a-z0-9]+)+"
CITATION = re.compile(r"\[([^\[\]\n]+)\]")
STOP_MESSAGES = {
    "red_flag": "Обнаружен тревожный признак. Справочный ответ остановлен.",
    "outside_scope": "нет в базе",
    "no_fragments": "нет в базе",
    "source_unavailable": "нет в базе · источник недоступен",
    "approval_required": "Нужно подтверждение поиска по открытому источнику.",
    "approval_denied": "Поиск отменён пользователем.",
    "permission_denied": "Вызов инструмента запрещён политикой.",
    "unknown_tool": "Неизвестный инструмент.",
    "invalid_arguments": "Аргументы инструмента не прошли проверку.",
    "step_limit": "Достигнут лимит шагов.",
    "invalid_citations": "Ответ остановлен при проверке ссылок.",
    "tool_error": "Инструмент завершился с ошибкой.",
    "model_not_configured": "Укажите адрес API и имя модели в файле .env.",
    "model_unavailable": "API модели недоступен. Проверьте адрес и состояние сервера.",
    "model_access_denied": "API модели отклонил доступ. Проверьте ключ и разрешения.",
    "model_request_rejected": "API модели отклонил запрос. Проверьте имя модели и доступные форматы.",
    "model_credit_limit": "API модели сообщил об ограничении баланса или лимита ключа.",
    "model_rate_limited": "Достигнут лимит запросов модели. Повторите позже.",
    "model_truncated": "Ответ модели оборвался до завершения. Повторите запрос или выберите другую модель.",
    "model_invalid_response": "API модели вернул ответ в неожиданном формате.",
}
SKILL_BY_TOPIC = {"registry": "study-registry", "fraction": "study-fraction"}
MCP_BY_TOPIC = {"registry": "trial_row", "fraction": "sample_fraction"}
SEARCH_HINTS = {
    "registry": "статус состояние завершено набор включают участников completed recruiting реестр карточка",
    "design": "дизайн тип фаза плацебо интервенционное phase design",
    "population": "популяция возраст выборка взрослые амбулаторные критерии кого изучали участники population",
    "comparison": "сравнивали сравнение когнитивную когнитивная психотерапию терапию препараты публикация статья PMID thase comparison",
    "sponsor": "спонсор финансирование sponsor",
    "journal": "журнал scientific journal",
    "fraction": "доля пропорция процент формула учебный пример вымышленные данные fraction",
}


def classify(question: str, followup: bool = False) -> str:
    if RED_FLAG.search(question):
        return "red_flag"
    if CLINICAL_REQUEST.search(question) or UNSUPPORTED.search(question):
        return "outside_scope"
    if any(code.upper() != "NCT00021528" for code in re.findall(r"\bNCT[0-9]+\b", question, re.I)):
        return "outside_scope"
    topics = [topic for topic, pattern in TOPICS.items() if re.search(pattern, question, re.I)]
    if set(topics) == {"journal", "comparison"} and not re.search(
        r"сравнени|сравнивал|когнитивн|comparison|cognitive", question, re.I,
    ):
        return "journal" if STUDY.search(question) else "outside_scope"
    if set(topics) == {"sponsor", "registry"} and not re.search(
        r"статус|набор|строк|код|фаз|численност|сколько|status|phase|enrollment", question, re.I,
    ):
        return "sponsor" if STUDY.search(question) else "outside_scope"
    if len(topics) != 1:
        return "outside_scope"
    topic = topics[0]
    contextual = followup and re.search(r"^\s*а\s|\b(этого|этой|него|ней|его)\b", question, re.I)
    if STUDY.search(question) or contextual or (
        topic == "fraction" and re.search(r"учебн|демо|вымышлен|fictional", question, re.I)
    ):
        return topic
    return "outside_scope"


def check_citations(answer: str, found: list[dict]) -> bool:
    eligible = {fragment["id"] for fragment in found if not fragment["superseded"]}
    cited = CITATION.findall(answer)
    return bool(cited) and all(fragment_id in eligible for fragment_id in cited)


class StopTurn(Exception):
    def __init__(self, reason: str, summary: Any = None):
        self.reason = reason
        self.summary = summary


@dataclass(frozen=True)
class Tool:
    schema: dict
    execute: Callable
    trace_result: Callable = lambda _: {"status": "ok"}
    read_external: bool = False


@dataclass(frozen=True)
class Action:
    name: str
    arguments: dict = field(default_factory=dict)


def after_external_read(name: str, result: Any) -> Any:
    """Only predefined metadata leaves the external-read boundary for the trace."""
    if name == "source_search":
        provider, fragments, status = result
        if provider not in {"PubMed", "ClinicalTrials.gov"} or status not in {
            "verified", "no_match", "unavailable",
        }:
            raise ValueError("Unexpected search metadata")
        ids = [fragment["id"] for fragment in fragments]
        if any(not re.fullmatch(FRAGMENT_ID, item) for item in ids):
            raise ValueError("Unexpected external fragment identifier")
        return {"source": provider, "ids": ids, "status": status, "raw_text_logged": False}
    return {"raw_text_logged": False}


class Turn:
    def __init__(
        self, question: str, *, threshold: float = 0.15, top_k: int = 5, max_steps: int = 14,
        model: str = "extract", followup: bool = False,
    ):
        self.question = question
        self.threshold = threshold
        self.top_k = top_k
        self.max_steps = max_steps
        self.model = model
        self.followup = followup
        self.permissions = json.loads((rag.PACKAGE / "permissions.json").read_text(encoding="utf-8"))
        self.trace: list[dict] = []
        self.found: list[dict] = []
        self.answer = ""
        self.table: dict | None = None
        self.stop: str | None = None
        self.stop_step: int | None = None
        self.stopped_by: str | None = None
        self.done = False
        self._loop = self._workflow()
        self.pending = next(self._loop)
        self._selected: list[dict] = []
        self._candidate = ""
        self._mcp_result: dict | None = None
        self._tools = self._registry()

    def _registry(self) -> dict[str, Tool]:
        topic_schema = choice(*TOPICS)
        fragment = choice(*(c["id"] for c in rag.chunk_documents(rag.CORPUS) if not c["superseded"]))
        skill = choice(*SKILL_BY_TOPIC.values())
        tools = {
            "guard": Tool(object_schema(), self._guard, lambda topic: {"topic": topic}),
            "search": Tool(object_schema(topic=topic_schema, threshold={"type": "number", "minimum": 0, "maximum": 1},
                                         top_k=integer(1, 6)),
                           self._search, lambda hits: {"hits": [
                               {key: hit[key] for key in ("id", "score", "superseded")} for hit in hits
                           ]}),
            "source_search": Tool(object_schema(topic=topic_schema), services.source_search, read_external=True),
            "scan": Tool(object_schema(), services.scan, lambda names: {"skills": names}),
            "catalog": Tool(object_schema(), services.catalog, lambda skills: {"skills": [row["name"] for row in skills]}),
            "read_skill": Tool(object_schema(skill=skill), services.read_skill, read_external=True),
            "run_script": Tool(object_schema(skill=skill, script=choice("prepare.py"), fragment_id=fragment),
                               services.run_script),
            "compose": Tool(object_schema(topic=topic_schema), self._compose, read_external=self.model != "extract"),
            "check_citations": Tool(object_schema(), self._check),
            "publish": Tool(object_schema(), self._publish),
            "edit_corpus": Tool(object_schema(), lambda: None),
        }
        for name, schema in MCP_INPUTS.items():
            def mcp_tool(tool_name=name, **arguments):
                return services.call_mcp(tool_name, **arguments)
            tools[name] = Tool(schema, mcp_tool, lambda value: value)
        return tools

    def _guard(self) -> str:
        topic = classify(self.question, self.followup)
        if topic in STOP_MESSAGES:
            raise StopTurn(topic)
        return topic

    def _search(self, topic: str, threshold: float, top_k: int) -> list:
        rag.ensure_index()
        # Query expansion is local and uses the reviewed topic vocabulary.
        return rag.search(f"{self.question} {SEARCH_HINTS[topic]}", threshold, top_k)

    def _compose(self, topic: str) -> list[str]:
        try:
            return services.compose(topic, self._selected, self.model)
        except services.ModelError as exc:
            raise StopTurn(exc.reason, {"raw_text_logged": False, "detail": exc.detail}) from None

    def _check(self) -> None:
        if not check_citations(self._candidate, self.found):
            raise StopTurn("invalid_citations")

    def _publish(self) -> None:
        self.answer = self._candidate
        if self._mcp_result and "code" in self._mcp_result:
            self.table = self._mcp_result

    def _workflow(self) -> Generator[Action, Any, None]:
        topic = yield Action("guard")
        hits = yield Action("search", {"topic": topic, "threshold": self.threshold, "top_k": self.top_k})
        self.found = list(hits)
        self._selected = [hit for hit in hits if hit["topic"] == topic and not hit["superseded"]]
        if not self._selected:
            _, extra, status = yield Action("source_search", {"topic": topic})
            self.found.extend(extra)
            self._selected = extra
            if not extra:
                raise StopTurn("source_unavailable" if status == "unavailable" else "no_fragments")

        citations = yield Action("compose", {"topic": topic})
        if citations == []:
            raise StopTurn("no_fragments")
        by_id = {hit["id"]: hit for hit in self._selected}
        if (not isinstance(citations, list) or not all(isinstance(item, str) and item in by_id for item in citations)
                or len(citations) != len(set(citations))):
            raise StopTurn("invalid_citations")
        self._candidate = "\n\n".join(f"{by_id[item]['text']} [{item}]" for item in citations)
        yield Action("check_citations")

        if skill := SKILL_BY_TOPIC.get(topic):
            yield Action("scan")
            available = yield Action("catalog")
            if skill not in {entry["name"] for entry in available}:
                raise StopTurn("tool_error")
            yield Action("read_skill", {"skill": skill})
            arguments = yield Action("run_script", {"skill": skill, "script": "prepare.py", "fragment_id": citations[0]})
            tool_name = MCP_BY_TOPIC[topic]
            self._mcp_result = yield Action(tool_name, arguments)
            if tool_name == "sample_fraction":
                data = self._mcp_result
                self._candidate += (
                    f"\n\nУчебный пример · {data['successes']} из {data['observations']}, "
                    f"доля {data['percent']:g}% [{citations[0]}]"
                )
                yield Action("check_citations")
        yield Action("publish")

    def _record(self, step: int, name: str, arguments: dict, result: Any, reason: str | None) -> None:
        self.trace.append({"step": step, "tool": name, "arguments": arguments,
                           "result": result, "stop_reason": reason})
        self.stop = reason
        self.stop_step = step if reason else None
        self.stopped_by = name if reason else None

    def jsonl(self) -> str:
        return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.trace)

    def advance(self, decision: bool | None = None) -> None:
        if self.done or (self.stop == "approval_required" and decision is None):
            return
        while not self.done:
            action = self.pending
            step = len(self.trace) + 1
            tool = self._tools.get(action.name)
            args: dict = {}
            result = None
            completed = False
            try:
                if step > self.max_steps:
                    raise StopTurn("step_limit")
                if tool is None:
                    raise StopTurn("unknown_tool")
                policy = self.permissions.get(action.name, "deny")
                if policy not in {"allow", "ask"}:
                    raise StopTurn("permission_denied")
                if not Draft202012Validator(tool.schema).is_valid(action.arguments):
                    raise StopTurn("invalid_arguments")
                args = action.arguments
                if policy == "ask" and decision is not True:
                    raise StopTurn("approval_required" if decision is None else "approval_denied")
                decision = None
                value = tool.execute(**args)
                result = after_external_read(action.name, value) if tool.read_external else tool.trace_result(value)
                self.pending = self._loop.send(value)
            except StopIteration:
                completed = True
            except StopTurn as stop:
                public_name = action.name if tool else "(unknown)"
                self._record(step, public_name, args, stop.summary if stop.summary is not None else result, stop.reason)
                if stop.reason != "approval_required":
                    self.done = True
                    self._loop.close()
                return
            except Exception:
                self._record(step, action.name, args, None, "tool_error")
                self.done = True
                self._loop.close()
                return
            self._record(step, action.name, args, result, None)
            self.done = completed

"""Shared JSON Schema contracts for the local MCP server and its host."""


def object_schema(**properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def choice(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def integer(minimum: int, maximum: int) -> dict:
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


MCP_INPUTS = {
    "trial_row": object_schema(study=choice("STAR-D")),
    "sample_fraction": object_schema(successes=integer(0, 10000), observations=integer(1, 10000)),
}
MCP_OUTPUTS = {
    "trial_row": object_schema(
        code={"type": "string", "pattern": "^NCT[0-9]{8}$"},
        status=choice("Завершено"), phase=choice("Фаза 4"), enrollment=integer(1, 100000),
    ),
    "sample_fraction": object_schema(
        successes=integer(0, 10000), observations=integer(1, 10000),
        percent={"type": "number", "minimum": 0, "maximum": 100},
    ),
}

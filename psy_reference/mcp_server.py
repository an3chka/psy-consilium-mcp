"""The reference chat's two deterministic tools, served over local MCP stdio."""

import asyncio
import os
import sys

import anyio
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from psy_reference.contracts import MCP_INPUTS, MCP_OUTPUTS


def trial_row(study: str) -> dict:
    """Return one reviewed registry row for the STAR-D alias."""
    return {"code": "NCT00021528", "status": "Завершено", "phase": "Фаза 4", "enrollment": 4000}


def sample_fraction(successes: int, observations: int) -> dict:
    """Calculate the percentage for fictional observation counts."""
    if successes > observations:
        raise ValueError("Successes cannot exceed observations")
    return {"successes": successes, "observations": observations,
            "percent": round(100 * successes / observations, 2)}


OPERATIONS = {"trial_row": trial_row, "sample_fraction": sample_fraction}


async def list_tools(_context, _params) -> types.ListToolsResult:
    return types.ListToolsResult(tools=[
        types.Tool(name=name, description=operation.__doc__, input_schema=MCP_INPUTS[name],
                   output_schema=MCP_OUTPUTS[name])
        for name, operation in OPERATIONS.items()
    ])


async def call_tool(_context, params: types.CallToolRequestParams) -> types.CallToolResult:
    arguments = params.arguments or {}
    schema = MCP_INPUTS.get(params.name)
    if schema is not None and Draft202012Validator(schema).is_valid(arguments):
        try:
            result = OPERATIONS[params.name](**arguments)
            return types.CallToolResult(content=[], structured_content=result)
        except ValueError:
            pass
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="Unknown tool or invalid arguments")], is_error=True,
    )


server = Server(
    "PsyReference STAR-D", on_list_tools=list_tools, on_call_tool=call_tool,
    get_tool_input_schema=MCP_INPUTS.get,
)


class PipeInput:
    def __init__(self, reader: asyncio.StreamReader):
        self.reader = reader

    async def __aiter__(self):
        while line := await self.reader.readline():
            yield line.decode("utf-8", errors="replace")


class PipeOutput:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer

    async def write(self, line: str) -> None:
        self.writer.write(line.encode("utf-8"))

    async def flush(self) -> None:
        await self.writer.drain()


async def serve() -> None:
    if os.name == "nt":
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
        return

    # Use the event loop's pipe readiness on POSIX. This transport also works
    # inside runtimes where a worker thread cannot wake the event loop.
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    read_pipe, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer,
    )
    write_pipe, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout.buffer)
    writer = asyncio.StreamWriter(write_pipe, protocol, None, loop)
    try:
        async with stdio_server(PipeInput(reader), PipeOutput(writer)) as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        read_pipe.close()
        writer.close()


if __name__ == "__main__":
    anyio.run(serve)

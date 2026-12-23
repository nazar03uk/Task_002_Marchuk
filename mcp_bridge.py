"""Виклик локального MCP. Перед сервером завжди ганяю tool_guardrail."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from langchain_mcp_adapters.client import MultiServerMCPClient

from guardrails import tool_guardrail
from tracing_setup import TraceRecorder

ROOT = Path(__file__).resolve().parent
SERVER = ROOT / "mcp_server.py"


def _client() -> MultiServerMCPClient:
    return MultiServerMCPClient(
        {
            "support": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(SERVER)],
            }
        }
    )


def _tool_text(result: Any) -> str:
    """Нормалізувати відповідь MCP tool до рядка."""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts = []
        for item in result:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    content = getattr(result, "content", None)
    if content is not None:
        return _tool_text(content)
    return str(result)


async def call_mcp_tool_async(
    agent_name: str,
    tool_name: str,
    args: dict[str, Any],
    trace: TraceRecorder | None = None,
) -> str:
    """Викликати MCP tool після перевірки прав агента."""
    allowed, message = tool_guardrail(agent_name, tool_name, args)
    if trace:
        trace.span(
            "tool_guardrail",
            agent=agent_name,
            tool=tool_name,
            allowed=allowed,
            detail=message,
        )
    if not allowed:
        return message

    client = _client()
    tools = await client.get_tools(server_name="support")
    matched = next((tool for tool in tools if tool.name == tool_name), None)
    if matched is None:
        return f"MCP-сервер не надав tool {tool_name}."
    raw = await matched.ainvoke(args)
    text = _tool_text(raw)
    if trace:
        trace.span("mcp_tool", agent=agent_name, tool=tool_name, args=args, result=text[:500])
    return text


def call_mcp_tool(
    agent_name: str,
    tool_name: str,
    args: dict[str, Any],
    trace: TraceRecorder | None = None,
) -> str:
    """Синхронна обгортка для вузлів LangGraph і CrewAI tools."""
    return asyncio.run(call_mcp_tool_async(agent_name, tool_name, args, trace))


async def list_mcp_tools_async() -> list[str]:
    """Повернути імена tools, які реально віддає MCP-сервер."""
    tools = await _client().get_tools(server_name="support")
    return [tool.name for tool in tools]

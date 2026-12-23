"""Той самий кейс у CrewAI. Refund моделі не віддаю, його підтверджує оператор."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

from crewai import Agent, Crew, LLM, Process, Task
from crewai.mcp import MCPServerStdio, create_static_tool_filter
from crewai.tools import tool

from guardrails import input_guardrail, output_guardrail, reset_tool_limits
from llm import get_api_key, get_model_name
from mcp_bridge import call_mcp_tool
from tracing_setup import TraceRecorder, configure_tracing

ROOT = Path(__file__).resolve().parent
ORDER_RE = re.compile(r"ORD-\d{3,8}", re.IGNORECASE)


def _llm() -> LLM:
    """CrewAI-клієнт Gemini. Ключ читається з оточення, не з коду."""
    return LLM(model=f"gemini/{get_model_name()}", api_key=get_api_key())


def _mcp_stdio(tool_filter: list[str]) -> MCPServerStdio:
    """Підключити той самий FastMCP-сервер лише з дозволеними tools ролі."""
    return MCPServerStdio(
        command=sys.executable,
        args=[str(ROOT / "mcp_server.py")],
        tool_filter=create_static_tool_filter(allowed_tool_names=tool_filter),
        cache_tools_list=True,
    )


def _mcp_tool(agent_name: str, tool_name: str, args: dict[str, Any]) -> str:
    """Локальна обгортка: CrewAI tool викликає MCP після allowlist."""
    return call_mcp_tool(agent_name, tool_name, args)


@tool("check_order_status")
def orders_check_order_status(order_id: str) -> str:
    """Перевірити статус замовлення від імені orders-спеціаліста."""
    return _mcp_tool("orders", "check_order_status", {"order_id": order_id})


@tool("search_faq")
def orders_search_faq(query: str) -> str:
    """Знайти відповідь у FAQ від імені orders-спеціаліста."""
    return _mcp_tool("orders", "search_faq", {"query": query})


@tool("billing_check_order_status")
def billing_check_order_status(order_id: str) -> str:
    """Перевірити статус замовлення від імені billing-спеціаліста."""
    return _mcp_tool("billing", "check_order_status", {"order_id": order_id})


@tool("check_payment")
def billing_check_payment(payment_id: str) -> str:
    """Перевірити статус оплати. Лише для billing-спеціаліста."""
    return _mcp_tool("billing", "check_payment", {"payment_id": payment_id})


@tool("billing_search_faq")
def billing_search_faq(query: str) -> str:
    """Знайти відповідь у FAQ від імені billing-спеціаліста."""
    return _mcp_tool("billing", "search_faq", {"query": query})


@tool("tech_search_faq")
def tech_search_faq(query: str) -> str:
    """Знайти відповідь у FAQ від імені tech-спеціаліста."""
    return _mcp_tool("tech", "search_faq", {"query": query})


@tool("tech_check_order_status")
def tech_check_order_status(order_id: str) -> str:
    """Перевірити статус замовлення від імені tech-спеціаліста."""
    return _mcp_tool("tech", "check_order_status", {"order_id": order_id})


def build_crew(trace: TraceRecorder) -> Crew:
    """Зібрати hierarchical crew з тими самими ролями, що й у LangGraph."""
    configure_tracing("practice-002-mas")
    model = _llm()

    manager = Agent(
        role="Triage Manager",
        goal="Визначити тип звернення і делегувати його orders, billing або tech",
        backstory="Координатор підтримки. Не виконує повернення коштів і не бачить платіжні tools.",
        llm=model,
        allow_delegation=True,
        verbose=False,
    )
    orders = Agent(
        role="Orders Specialist",
        goal="Пояснити статус замовлення, затримку і варіанти для клієнта",
        backstory="Спеціаліст із замовлень. Не проводить оплати і не робить refund.",
        llm=model,
        allow_delegation=False,
        tools=[orders_check_order_status, orders_search_faq],
        mcps=[_mcp_stdio(["check_order_status", "search_faq"])],
        verbose=False,
    )
    billing = Agent(
        role="Billing Specialist",
        goal="Перевірити оплату і підготувати повернення коштів лише після підтвердження",
        backstory="Спеціаліст з оплат. Повернення коштів є ризиковою дією і не виконується автоматично.",
        llm=model,
        allow_delegation=False,
        tools=[billing_check_order_status, billing_check_payment, billing_search_faq],
        mcps=[_mcp_stdio(["check_order_status", "check_payment", "search_faq"])],
        verbose=False,
    )
    tech = Agent(
        role="Technical Support Specialist",
        goal="Допомогти з технічною проблемою сайту або сервісу",
        backstory="Технічний спеціаліст. Не має доступу до оплат і повернень.",
        llm=model,
        allow_delegation=False,
        tools=[tech_search_faq, tech_check_order_status],
        mcps=[_mcp_stdio(["check_order_status", "search_faq"])],
        verbose=False,
    )
    task = Task(
        description=(
            "Оброби звернення клієнта: {query}\n"
            "1. Визнач маршрут: orders, billing або technical.\n"
            "2. Делегуй роботу відповідному спеціалісту.\n"
            "3. Якщо клієнт просить повернення, підготуй обґрунтування, але не стверджуй, "
            "що кошти вже повернуто: фінальне повернення підтверджує оператор.\n"
            "4. Поверни коротку відповідь українською."
        ),
        expected_output="Коротка відповідь українською зі статусом замовлення і наступним кроком.",
        agent=manager,
    )
    trace.span("crew_built", agents=["triage", "orders", "billing", "tech"], process="hierarchical")
    return Crew(
        agents=[orders, billing, tech],
        tasks=[task],
        process=Process.hierarchical,
        manager_agent=manager,
        verbose=False,
    )


def run_crew(
    query: str,
    *,
    approve_refund: bool = True,
    trace: TraceRecorder | None = None,
) -> dict[str, Any]:
    """Запустити CrewAI і, якщо клієнт просить refund, застосувати HITL окремим кроком."""
    reset_tool_limits()
    # Без цього CrewAI питає інтерактивно, чи показати AMP-трасу.
    os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
    recorder = trace or TraceRecorder("crewai")
    ok, processed = input_guardrail(query)
    recorder.span("input_guardrail", allowed=ok, detail=processed if not ok else "ok")
    if not ok:
        return {"status": "blocked", "answer": processed, "trace": recorder}

    crew = build_crew(recorder)
    result = crew.kickoff(inputs={"query": processed})
    answer = str(result)
    usage = getattr(crew, "usage_metrics", None)
    if usage is not None:
        recorder.add_usage(
            {
                "input_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                "output_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
            }
        )
    recorder.span("crew_result", answer=answer[:400])

    wants_refund = any(token in processed.lower() for token in ("повернен", "refund"))
    order_match = ORDER_RE.search(processed)
    if wants_refund and order_match:
        order_id = order_match.group(0).upper()
        recorder.span("hitl", action="process_refund", approved=approve_refund, order_id=order_id)
        if not approve_refund:
            answer += "\nПовернення не виконано: оператор не підтвердив операцію."
        else:
            refund = call_mcp_tool(
                "billing",
                "process_refund",
                {"order_id": order_id, "reason": "Замовлення не прийшло вчасно"},
                recorder,
            )
            answer += "\n" + refund

    safe = output_guardrail(answer)
    recorder.span("output_guardrail", chars=len(safe))
    return {"status": "done", "answer": safe, "trace": recorder}


def crew_tool_names() -> dict[str, list[str]]:
    """Допоміжний список локальних tools для README і тестів allowlist."""
    return {
        "triage": [],
        "orders": ["check_order_status", "search_faq"],
        "billing": ["billing_check_order_status", "check_payment", "billing_search_faq"],
        "tech": ["tech_search_faq", "tech_check_order_status"],
    }

"""LangGraph-версія підтримки. triage розводить тікети, refund тільки після HITL."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

from guardrails import handoff_allowed, input_guardrail, output_guardrail, reset_tool_limits
from llm import get_llm, message_text, usage_from_response
from mcp_bridge import call_mcp_tool
from mcp_server import get_order_status_payload
from tracing_setup import TraceRecorder, configure_tracing

ORDER_RE = re.compile(r"ORD-\d{3,8}", re.IGNORECASE)
PAYMENT_RE = re.compile(r"PAY-\d{3,8}", re.IGNORECASE)


class SupportState(TypedDict):
    """Стан одного тікета."""

    messages: Annotated[list[BaseMessage], add_messages]
    user_query: str
    route: str
    current_agent: str
    order_id: str
    payment_id: str
    order_snapshot: str
    order_checked: bool
    wants_refund: bool
    refund_reason: str
    hitl_approved: bool
    blocked: bool
    final_answer: str
    resolved: bool


def _extract_ids(text: str) -> tuple[str, str]:
    order = ORDER_RE.search(text)
    payment = PAYMENT_RE.search(text)
    return (
        order.group(0).upper() if order else "",
        payment.group(0).upper() if payment else "",
    )


def _wants_refund(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("повернен", "refund", "гроші назад"))


def _classify(query: str, llm: Any, trace: TraceRecorder) -> str:
    """Спочатку прості правила, LLM тільки якщо незрозуміло куди слати."""
    lowered = query.lower()
    # Спочатку перевіряємо замовлення: повернення після статусу йде в billing через triage.
    if any(word in lowered for word in ("замовлен", "достав", "трек", "накладн", "ord-")):
        route = "orders"
    elif _wants_refund(query) or any(word in lowered for word in ("оплат", "рахунк", "списан", "billing")):
        route = "billing"
    elif any(word in lowered for word in ("сайт", "помилк", "баг", "не працю", "техніч")):
        route = "tech"
    else:
        prompt = (
            "Класифікуй звернення одним словом: ORDERS, BILLING, TECHNICAL або GENERAL.\n"
            f"Запит: {query}"
        )
        response = llm.invoke(prompt)
        trace.add_usage(usage_from_response(response))
        label = message_text(response).upper()
        route = {
            "ORDERS": "orders",
            "BILLING": "billing",
            "TECHNICAL": "tech",
            "TECH": "tech",
        }.get(next((key for key in ("ORDERS", "BILLING", "TECHNICAL", "TECH") if key in label), ""), "general")
    if not handoff_allowed("triage", route):
        route = "general"
    trace.span("route", source="triage", target=route)
    return route


def build_graph(trace: TraceRecorder):
    """Зібрати граф supervisor з checkpointer для HITL."""
    configure_tracing()
    llm = get_llm()

    def input_node(state: SupportState) -> dict[str, Any]:
        ok, processed = input_guardrail(state["user_query"])
        trace.span("input_guardrail", allowed=ok, detail=processed if not ok else "ok")
        if not ok:
            return {
                "blocked": True,
                "resolved": True,
                "final_answer": processed,
                "messages": [AIMessage(content=processed)],
            }
        order_id, payment_id = _extract_ids(processed)
        return {
            "blocked": False,
            "user_query": processed,
            "order_id": order_id,
            "payment_id": payment_id,
            "wants_refund": _wants_refund(processed),
            "refund_reason": "Замовлення не прийшло вчасно",
        }

    def triage_node(state: SupportState) -> dict[str, Any]:
        # orders уже сходив по статус, тепер triage вирішує чи треба billing.
        if state.get("order_checked"):
            if state.get("wants_refund") and handoff_allowed("triage", "billing"):
                route = "billing"
                trace.span("route", source="triage", target="billing", reason="refund_after_order_check")
            else:
                route = "orders_done"
            note = f"[triage] Повторна маршрутизація: {route}."
            return {
                "route": route,
                "current_agent": "triage",
                "messages": [AIMessage(content=note)],
            }
        route = _classify(state["user_query"], llm, trace)
        note = f"[triage] Маршрут: {route}."
        return {
            "route": route,
            "current_agent": "triage",
            "resolved": route == "general",
            "messages": [AIMessage(content=note)],
            "final_answer": "Це загальне питання. Уточніть номер замовлення або опишіть проблему детальніше."
            if route == "general"
            else "",
        }

    def orders_node(state: SupportState) -> dict[str, Any]:
        order_id = state.get("order_id") or ""
        snapshot = ""
        if order_id:
            snapshot = call_mcp_tool("orders", "check_order_status", {"order_id": order_id}, trace)
        else:
            snapshot = call_mcp_tool("orders", "search_faq", {"query": "delivery tracking"}, trace)
        # orders сам у billing не ходить.
        next_route = "triage" if state.get("wants_refund") and handoff_allowed("orders", "triage") else "done"
        trace.span("handoff", source="orders", target="triage" if next_route == "triage" else "orders_answer")
        return {
            "current_agent": "orders",
            "order_snapshot": snapshot,
            "order_checked": True,
            "route": next_route,
            "messages": [AIMessage(content=f"[orders] {snapshot}")],
        }

    def billing_node(state: SupportState) -> dict[str, Any]:
        facts = [state.get("order_snapshot") or ""]
        if state.get("order_id"):
            facts.append(
                call_mcp_tool("billing", "check_order_status", {"order_id": state["order_id"]}, trace)
            )
        payment_id = state.get("payment_id") or (
            f"PAY-{state['order_id'].split('-')[-1]}" if state.get("order_id") else ""
        )
        if payment_id:
            facts.append(call_mcp_tool("billing", "check_payment", {"payment_id": payment_id}, trace))

        if state.get("wants_refund") and state.get("order_id"):
            # Без ок від оператора refund не запускаю.
            decision = interrupt(
                {
                    "action": "process_refund",
                    "order_id": state["order_id"],
                    "reason": state.get("refund_reason") or "Замовлення не прийшло вчасно",
                    "message": "Підтвердіть повернення коштів оператором.",
                }
            )
            approved = bool(isinstance(decision, dict) and decision.get("approved"))
            trace.span("hitl", action="process_refund", approved=approved)
            if not approved:
                answer = "Повернення не виконано: оператор не підтвердив операцію."
                return {
                    "current_agent": "billing",
                    "hitl_approved": False,
                    "route": "done",
                    "final_answer": answer,
                    "messages": [AIMessage(content=f"[billing] {answer}")],
                }
            refund = call_mcp_tool(
                "billing",
                "process_refund",
                {
                    "order_id": state["order_id"],
                    "reason": state.get("refund_reason") or "Замовлення не прийшло вчасно",
                },
                trace,
            )
            facts.append(refund)

        prompt = (
            "Ти billing-агент підтримки магазину. Відповідай українською коротко.\n"
            "Спирайся лише на факти нижче. Не вигадуй статуси.\n"
            f"Запит: {state['user_query']}\n"
            f"Факти:\n{chr(10).join(facts)}"
        )
        response = llm.invoke(prompt)
        trace.add_usage(usage_from_response(response))
        answer = message_text(response)
        return {
            "current_agent": "billing",
            "hitl_approved": True,
            "route": "done",
            "final_answer": answer,
            "messages": [AIMessage(content=f"[billing] {answer}")],
        }

    def tech_node(state: SupportState) -> dict[str, Any]:
        faq = call_mcp_tool("tech", "search_faq", {"query": state["user_query"]}, trace)
        prompt = (
            "Ти tech-агент підтримки. Відповідай українською короткими кроками.\n"
            f"Запит: {state['user_query']}\nFAQ: {faq}"
        )
        response = llm.invoke(prompt)
        trace.add_usage(usage_from_response(response))
        answer = message_text(response)
        return {
            "current_agent": "tech",
            "route": "done",
            "final_answer": answer,
            "messages": [AIMessage(content=f"[tech] {answer}")],
        }

    def orders_answer_node(state: SupportState) -> dict[str, Any]:
        prompt = (
            "Ти orders-агент. Поясни клієнту статус замовлення українською.\n"
            "Запропонуй очікування або повернення, якщо є затримка.\n"
            f"Запит: {state['user_query']}\nДані: {state.get('order_snapshot', '')}"
        )
        response = llm.invoke(prompt)
        trace.add_usage(usage_from_response(response))
        answer = message_text(response)
        return {
            "route": "done",
            "final_answer": answer,
            "messages": [AIMessage(content=f"[orders] {answer}")],
        }

    def finalize_node(state: SupportState) -> dict[str, Any]:
        safe = output_guardrail(state.get("final_answer") or "")
        trace.span("output_guardrail", chars=len(safe))
        return {
            "resolved": True,
            "final_answer": safe,
            "messages": [AIMessage(content=safe)],
        }

    def route_after_input(state: SupportState) -> Literal["triage", "finalize"]:
        return "finalize" if state.get("blocked") else "triage"

    def route_after_triage(state: SupportState) -> Literal["orders", "billing", "tech", "orders_answer", "finalize"]:
        route = state.get("route")
        if route in {"orders", "billing", "tech"}:
            return route  # type: ignore[return-value]
        if route == "orders_done":
            return "orders_answer"
        return "finalize"

    def route_after_orders(state: SupportState) -> Literal["triage", "orders_answer"]:
        # Якщо клієнт хоче гроші назад — знову в triage.
        if state.get("route") == "triage" and handoff_allowed("orders", "triage"):
            return "triage"
        return "orders_answer"

    graph = StateGraph(SupportState)
    graph.add_node("input_guard", input_node)
    graph.add_node("triage", triage_node)
    graph.add_node("orders", orders_node)
    graph.add_node("orders_answer", orders_answer_node)
    graph.add_node("billing", billing_node)
    graph.add_node("tech", tech_node)
    graph.add_node("finalize", finalize_node)

    graph.add_edge(START, "input_guard")
    graph.add_conditional_edges("input_guard", route_after_input)
    graph.add_conditional_edges("triage", route_after_triage)
    graph.add_conditional_edges("orders", route_after_orders)
    graph.add_edge("orders_answer", "finalize")
    graph.add_edge("billing", "finalize")
    graph.add_edge("tech", "finalize")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=InMemorySaver())


def run_support(
    query: str,
    *,
    approve_refund: bool | None = True,
    thread_id: str = "support-demo",
    trace: TraceRecorder | None = None,
) -> dict[str, Any]:
    """Запустити MAS. Якщо граф зупинився на HITL, відновити рішенням оператора."""
    reset_tool_limits()
    recorder = trace or TraceRecorder("langgraph")
    app = build_graph(recorder)
    config = {"configurable": {"thread_id": thread_id}}
    initial: SupportState = {
        "messages": [HumanMessage(content=query)],
        "user_query": query,
        "route": "",
        "current_agent": "",
        "order_id": "",
        "payment_id": "",
        "order_snapshot": "",
        "order_checked": False,
        "wants_refund": False,
        "refund_reason": "",
        "hitl_approved": False,
        "blocked": False,
        "final_answer": "",
        "resolved": False,
    }
    result = app.invoke(initial, config=config)
    snapshot = app.get_state(config)
    interrupted = bool(snapshot.tasks and any(getattr(task, "interrupts", None) for task in snapshot.tasks))
    if not interrupted and isinstance(result, dict) and result.get("__interrupt__"):
        interrupted = True
    if interrupted:
        recorder.span("hitl_pause", waiting=True)
        interrupt_value = {}
        if snapshot.tasks and getattr(snapshot.tasks[0], "interrupts", None):
            interrupt_value = snapshot.tasks[0].interrupts[0].value
        elif isinstance(result, dict):
            interrupt_value = result.get("__interrupt__")
        if approve_refund is None:
            return {
                "status": "waiting_hitl",
                "answer": "",
                "trace": recorder,
                "interrupt": interrupt_value,
            }
        result = app.invoke(Command(resume={"approved": approve_refund}), config=config)
    answer = ""
    if isinstance(result, dict):
        answer = result.get("final_answer") or ""
    recorder.span("final", answer=answer[:400])
    return {"status": "done", "answer": answer, "state": result, "trace": recorder}


def preview_order(order_id: str) -> str:
    """Локальний перегляд без MCP — лише для діагностики даних."""
    return json.dumps(get_order_status_payload(order_id), ensure_ascii=False)

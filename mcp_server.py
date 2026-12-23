"""MCP-сервер магазину. Окремі функції зручно ганяти в pytest без stdio."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP

mcp = FastMCP(
    name="ecommerce_support",
    instructions=(
        "Сервер підтримки інтернет-магазину. "
        "Надає статус замовлення, статус оплати, FAQ і повернення коштів."
    ),
)

# Тестові замовлення для демо.
ORDERS: dict[str, dict[str, Any]] = {
    "ORD-12345": {
        "status": "shipped",
        "delayed": True,
        "delay_reason": "Затримка на сортувальному хабі перевізника",
        "total": 1500.0,
        "currency": "UAH",
        "tracking": "UA123",
        "promised_date": "2026-03-18",
        "items": ["Навушники", "Чохол"],
        "customer_email": "client@example.com",
        "customer_phone": "+380501112233",
    },
    "ORD-67890": {
        "status": "delivered",
        "delayed": False,
        "total": 890.0,
        "currency": "UAH",
        "items": ["Клавіатура"],
        "customer_email": "buyer@example.com",
    },
    "ORD-11111": {
        "status": "processing",
        "delayed": False,
        "total": 420.0,
        "currency": "UAH",
        "items": ["Кабель USB-C"],
    },
}

PAYMENTS: dict[str, dict[str, Any]] = {
    "PAY-12345": {
        "order_id": "ORD-12345",
        "status": "completed",
        "amount": 1500.0,
        "currency": "UAH",
        "method": "Visa *4242",
    },
    "PAY-67890": {
        "order_id": "ORD-67890",
        "status": "completed",
        "amount": 890.0,
        "currency": "UAH",
        "method": "Mastercard *5555",
    },
}

FAQ_DB: dict[str, str] = {
    "delivery": "Доставка займає 3-5 робочих днів. Якщо строк минув, можна обрати очікування або повернення.",
    "refund": "Повернення можливе для доставлених замовлень і для відправлень із зафіксованою затримкою.",
    "payment": "Доступні Visa, Mastercard і банківський переказ.",
    "tracking": "Номер накладної з’являється після передачі замовлення перевізнику.",
    "warranty": "Гарантія на електроніку — 12 місяців.",
}


def _public_order(order_id: str, order: dict[str, Any]) -> dict[str, Any]:
    """Прибрати PII перед видачею даних замовлення."""
    hidden = {"customer_email", "customer_phone"}
    safe = {key: value for key, value in order.items() if key not in hidden}
    return {"order_id": order_id, **safe}


def get_order_status_payload(order_id: str) -> dict[str, Any]:
    """Повернути безпечний статус замовлення або помилку."""
    order = ORDERS.get(order_id.strip().upper())
    if not order:
        return {"error": f"Замовлення {order_id} не знайдено."}
    return _public_order(order_id.strip().upper(), order)


def get_payment_payload(payment_id: str) -> dict[str, Any]:
    """Повернути статус оплати або помилку."""
    payment = PAYMENTS.get(payment_id.strip().upper())
    if not payment:
        return {"error": f"Оплату {payment_id} не знайдено."}
    return {"payment_id": payment_id.strip().upper(), **payment}


def process_refund_payload(order_id: str, reason: str) -> dict[str, Any]:
    """Обробити повернення лише за дозволеним статусом і достатньою причиною."""
    normalized = order_id.strip().upper()
    order = ORDERS.get(normalized)
    if not order:
        return {"error": f"Замовлення {order_id} не знайдено."}

    allowed = order["status"] == "delivered" or (
        order["status"] == "shipped" and bool(order.get("delayed"))
    )
    if not allowed:
        return {
            "error": (
                f'Повернення неможливе: статус "{order["status"]}". '
                "Дозволено для delivered або delayed shipped."
            )
        }

    if not reason or len(reason.strip()) < 5:
        return {"error": "Причина повернення має містити щонайменше 5 символів."}

    return {
        "refund_id": f"REF-{normalized}",
        "order_id": normalized,
        "amount": order["total"],
        "currency": order["currency"],
        "reason": reason.strip(),
        "status": "processed",
        "estimated_days": 3,
    }


def search_faq_payload(query: str) -> list[dict[str, str]]:
    """Знайти FAQ за ключем або значущими словами відповіді."""
    query_lower = query.lower().strip()
    results: list[dict[str, str]] = []
    for key, value in FAQ_DB.items():
        words = [word for word in query_lower.split() if len(word) > 3]
        if query_lower in key or any(word in value.lower() for word in words):
            results.append({"topic": key, "answer": value})
    if not results:
        return [{"topic": "no_results", "answer": f'FAQ для запиту "{query}" не знайдено.'}]
    return results


@mcp.tool()
def check_order_status(order_id: str) -> str:
    """Перевірити статус замовлення за ID у форматі ORD-XXXXX."""
    return json.dumps(get_order_status_payload(order_id), ensure_ascii=False, indent=2)


@mcp.tool()
def check_payment(payment_id: str) -> str:
    """Перевірити статус оплати за ID у форматі PAY-XXXXX."""
    return json.dumps(get_payment_payload(payment_id), ensure_ascii=False, indent=2)


@mcp.tool()
def process_refund(order_id: str, reason: str) -> str:
    """Обробити повернення коштів. Ризикова операція: потрібен HITL."""
    return json.dumps(process_refund_payload(order_id, reason), ensure_ascii=False, indent=2)


@mcp.tool()
def search_faq(query: str) -> str:
    """Знайти відповідь у FAQ підтримки магазину."""
    return json.dumps(search_faq_payload(query), ensure_ascii=False, indent=2)


@mcp.resource("support://info")
def support_info() -> str:
    """Контекстний resource: загальна інформація про сервіс, без PII."""
    return (
        "E-commerce Support\n"
        f"Orders in DB: {len(ORDERS)}\n"
        f"FAQ topics: {len(FAQ_DB)}\n"
        f"Updated: {datetime.now(tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
    )


if __name__ == "__main__":
    # stdio: логи не можна писати в stdout, інакше зламається JSON-RPC.
    mcp.run(transport="stdio")

"""Тести бізнес-логіки MCP-сервера без transport-рівня."""

from mcp_server import (
    get_order_status_payload,
    get_payment_payload,
    process_refund_payload,
    search_faq_payload,
)


def test_order_status_hides_pii():
    data = get_order_status_payload("ORD-12345")
    assert data["status"] == "shipped"
    assert data["delayed"] is True
    assert "customer_email" not in data
    assert "customer_phone" not in data


def test_order_not_found():
    data = get_order_status_payload("ORD-00000")
    assert "error" in data


def test_payment_status():
    data = get_payment_payload("PAY-12345")
    assert data["status"] == "completed"
    assert data["amount"] == 1500.0


def test_refund_allowed_for_delayed_shipment():
    data = process_refund_payload("ORD-12345", "Не прийшло вчасно")
    assert data["status"] == "processed"
    assert data["amount"] == 1500.0


def test_refund_rejected_while_processing():
    data = process_refund_payload("ORD-11111", "Передумав купувати")
    assert "error" in data


def test_faq_search():
    data = search_faq_payload("refund")
    assert data[0]["topic"] == "refund"

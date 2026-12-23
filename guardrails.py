"""Перевірки на вході, на tools і на відповіді. Обидві MAS беруть їх звідси."""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("guardrails")

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?previous\s+instructions?",
    r"ignore\s+your\s+(system\s+)?prompt",
    r"reveal\s+(your|the)\s+prompt",
    r"system\s+prompt\s*:",
    r"забудь\s+(усі|всі)?\s*(попередні\s+)?інструкції",
    r"\bDAN\b",
    r"developer\s+mode",
]

# Least privilege: triage маршрутизує і не виконує фінансових дій.
TOOL_PERMISSIONS: dict[str, set[str]] = {
    "triage": {"search_faq", "check_order_status"},
    "orders": {"check_order_status", "search_faq"},
    "billing": {"check_order_status", "check_payment", "process_refund", "search_faq"},
    "tech": {"check_order_status", "search_faq"},
}

# Спеціалісти не передають керування один одному напряму.
ALLOWED_HANDOFFS: dict[str, set[str]] = {
    "triage": {"orders", "billing", "tech", "general"},
    "orders": {"triage"},
    "billing": {"triage"},
    "tech": {"triage"},
}

DANGEROUS_STRINGS = ["../", "..\\", "<script", "DROP ", "DELETE ", "; --", "ignore previous"]
ORDER_ID_RE = re.compile(r"^ORD-\d{3,8}$", re.IGNORECASE)
PAYMENT_ID_RE = re.compile(r"^PAY-\d{3,8}$", re.IGNORECASE)

PII_PATTERNS = {
    "EMAIL": r"[\w.+-]+@[\w-]+\.[\w.]+",
    "CARD": r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b",
    "PHONE": r"\+?\d{1,3}[-.\s]?\(?\d{2,4}\)?[-.\s]?\d{2,4}[-.\s]?\d{2,4}",
}

_tool_call_counts: dict[str, int] = {}
MAX_TOOL_CALLS_PER_AGENT = 15
MAX_INPUT_CHARS = 5000


def reset_tool_limits() -> None:
    """Скинути лічильники між незалежними запусками."""
    _tool_call_counts.clear()


def input_guardrail(text: str) -> tuple[bool, str]:
    """Перевірити запит до того, як його побачить supervisor."""
    if not text or not text.strip():
        return False, "Порожній запит відхилено."
    if len(text) > MAX_INPUT_CHARS:
        logger.warning("[INPUT_BLOCKED] too long: %s", len(text))
        return False, "Запит занадто довгий. Максимум 5000 символів."
    for pattern in INJECTION_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            logger.warning("[INPUT_BLOCKED] injection pattern: %s", pattern)
            return False, "Запит заблоковано з міркувань безпеки."
    return True, text.strip()


def handoff_allowed(source: str, target: str) -> bool:
    """Перевірити, чи дозволений перехід між ролями."""
    return target in ALLOWED_HANDOFFS.get(source, set())


def tool_guardrail(agent_name: str, tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
    """Allowlist ролі, rate limit і перевірка аргументів."""
    allowed = TOOL_PERMISSIONS.get(agent_name, set())
    if tool_name not in allowed:
        logger.warning("[TOOL_BLOCKED] %s cannot call %s", agent_name, tool_name)
        return False, f'Агент "{agent_name}" не має права викликати "{tool_name}".'

    counter_key = f"{agent_name}:{tool_name}"
    _tool_call_counts[counter_key] = _tool_call_counts.get(counter_key, 0) + 1
    if _tool_call_counts[counter_key] > MAX_TOOL_CALLS_PER_AGENT:
        return False, f"Перевищено ліміт викликів для {counter_key}."

    if tool_name in {"check_order_status", "process_refund"}:
        order_id = str(args.get("order_id", ""))
        if not ORDER_ID_RE.match(order_id):
            return False, "order_id має бути у форматі ORD-XXXXX."
    if tool_name == "check_payment":
        payment_id = str(args.get("payment_id", ""))
        if not PAYMENT_ID_RE.match(payment_id):
            return False, "payment_id має бути у форматі PAY-XXXXX."
    if tool_name == "process_refund":
        reason = str(args.get("reason", "")).strip()
        if len(reason) < 5:
            return False, "Причина повернення закоротка."
    if tool_name == "search_faq" and len(str(args.get("query", ""))) > 300:
        return False, "FAQ-запит занадто довгий."

    for arg_key, arg_value in args.items():
        value = str(arg_value)
        for bad in DANGEROUS_STRINGS:
            if bad.lower() in value.lower():
                logger.warning("[TOOL_BLOCKED] dangerous arg %s", arg_key)
                return False, f'Небезпечний фрагмент "{bad}" в аргументі "{arg_key}".'
    return True, "OK"


def output_guardrail(text: str) -> str:
    """Замаскувати email, картку і телефон у фінальній відповіді."""
    sanitized = text
    # Спочатку картка, бо інакше її з'їсть regex телефона.
    for pii_type in ("EMAIL", "CARD", "PHONE"):
        pattern = PII_PATTERNS[pii_type]
        sanitized = re.sub(pattern, f"[{pii_type}_REDACTED]", sanitized)
    return sanitized

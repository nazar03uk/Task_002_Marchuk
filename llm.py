"""Gemini для LangGraph. Ключ береться з .env."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")


def get_model_name() -> str:
    """Модель з оточення. Для повного прогону лишаємо flash-lite."""
    return os.getenv("LLM_MODEL", "gemini-3.5-flash-lite").strip()


def get_api_key() -> str:
    key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("Не знайдено GOOGLE_API_KEY або GEMINI_API_KEY у .env.")
    return key


def get_llm() -> Any:
    """LangChain-клієнт Gemini. Температуру для Gemini 3 не змінюємо."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(model=get_model_name(), google_api_key=get_api_key())


def message_text(response: Any) -> str:
    """Дістати текст відповіді незалежно від формату content."""
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "\n".join(parts).strip()
    return str(content).strip()


def usage_from_response(response: Any) -> dict[str, int]:
    """Зібрати token usage, якщо провайдер його повернув."""
    usage = getattr(response, "usage_metadata", None) or {}
    if not isinstance(usage, dict):
        usage = {}
    return {
        "input_tokens": int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
    }

"""Пишу трасу в LangSmith і паралельно в JSON у outputs/."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "outputs"
load_dotenv(ROOT / ".env")


def configure_tracing(project: str = "practice-002-mas") -> str:
    """Увімкнути LangSmith, лише якщо ключ заданий у середовищі."""
    api_key = os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY")
    if not api_key:
        os.environ["LANGSMITH_TRACING"] = "false"
        return "local-json"
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_PROJECT"] = project
    os.environ.setdefault("LANGCHAIN_TRACING_V2", "true")
    os.environ.setdefault("LANGCHAIN_PROJECT", project)
    return "langsmith"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TraceRecorder:
    """Збирає spans одного прогону, пише їх у LangSmith і в JSON."""

    def __init__(self, run_name: str) -> None:
        self.run_name = run_name
        self.started = time.time()
        self.spans: list[dict[str, Any]] = []
        self.tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self.backend = configure_tracing()
        self.langsmith: dict[str, Any] = {}
        self._client = None
        self._run_id: uuid.UUID | None = None
        self._project = os.getenv("LANGSMITH_PROJECT", "practice-002-mas")
        if self.backend == "langsmith":
            self._start_langsmith_run()

    def _start_langsmith_run(self) -> None:
        """Створити кореневий run у LangSmith. Помилка мережі не зриває демо."""
        try:
            from langsmith import Client

            self._client = Client()
            self._run_id = uuid.uuid4()
            self._client.create_run(
                name=self.run_name,
                inputs={"run": self.run_name},
                run_type="chain",
                project_name=self._project,
                id=self._run_id,
                start_time=_utc_now(),
            )
        except Exception as exc:  # noqa: BLE001 — tracing не має ламати MAS
            self._client = None
            self._run_id = None
            self.langsmith = {"error": type(exc).__name__}

    def span(self, name: str, **payload: Any) -> None:
        self.spans.append(
            {
                "name": name,
                "ts": round(time.time() - self.started, 3),
                **payload,
            }
        )
        self._send_child_span(name, payload)

    def _send_child_span(self, name: str, payload: dict[str, Any]) -> None:
        if not self._client or not self._run_id:
            return
        try:
            child_id = uuid.uuid4()
            now = _utc_now()
            run_type = "tool" if name in {"tool_guardrail", "mcp_tool"} else "chain"
            self._client.create_run(
                name=name,
                inputs=payload,
                run_type=run_type,
                project_name=self._project,
                id=child_id,
                parent_run_id=self._run_id,
                start_time=now,
            )
            self._client.update_run(child_id, end_time=now, outputs=payload)
        except Exception:
            return

    def add_usage(self, usage: dict[str, int]) -> None:
        for key in self.tokens:
            self.tokens[key] += int(usage.get(key) or 0)

    def save(self, filename: str) -> Path:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        self._finish_langsmith_run()
        path = OUTPUT_DIR / filename
        document = {
            "run": self.run_name,
            "backend": self.backend,
            "duration_sec": round(time.time() - self.started, 3),
            "tokens": self.tokens,
            "spans": self.spans,
            "langsmith": self.langsmith,
        }
        path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def _finish_langsmith_run(self) -> None:
        if not self._client or not self._run_id:
            return
        try:
            self._client.update_run(
                self._run_id,
                end_time=_utc_now(),
                outputs={"tokens": self.tokens, "spans": len(self.spans)},
            )
            run = self._client.read_run(self._run_id)
            self.langsmith = {
                "run_id": str(self._run_id),
                "url": self._client.get_run_url(run=run, project_name=self._project),
                "project": self._project,
            }
        except Exception as exc:  # noqa: BLE001
            self.langsmith = {"run_id": str(self._run_id), "error": type(exc).__name__}

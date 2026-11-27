from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class ToolCall:
    name: str
    args: Dict[str, Any]


class ModelError(RuntimeError):
    """Raised on model API or network failures."""


class ModelBackend:
    def step(
        self,
        system_prompt: str,
        history: List[Dict[str, Any]],
        tool_declarations: List[Dict[str, Any]],
        force_finish: bool = False,
        timeout: float = 15.0,
    ) -> ToolCall:
        raise NotImplementedError


class FakeModel(ModelBackend):
    """Deterministic offline model for tests and no-key dry runs."""

    def __init__(self, scripted_calls: Optional[List[ToolCall]] = None, raise_error: bool = False):
        self.scripted_calls = list(scripted_calls or [])
        self.raise_error = raise_error
        self.call_count = 0

    def step(
        self,
        system_prompt: str,
        history: List[Dict[str, Any]],
        tool_declarations: List[Dict[str, Any]],
        force_finish: bool = False,
        timeout: float = 15.0,
    ) -> ToolCall:
        self.call_count += 1
        if self.raise_error:
            raise ModelError("Simulated offline/network failure")
        if self.scripted_calls:
            call = self.scripted_calls.pop(0)
            if force_finish and call.name != "finish":
                return ToolCall(
                    name="finish",
                    args={
                        "action": "打开草稿，写下当前任务最明确的第一句话",
                        "need_draft": True,
                        "draft_title": "微启动草稿",
                    },
                )
            return call
        return ToolCall(
            name="finish",
            args={
                "action": "在目标笔记末尾写下第一句想法",
                "target_ref": "n1",
                "need_draft": False,
            },
        )


class GeminiRestModel(ModelBackend):
    """Zero-dependency Gemini REST API adapter using urllib."""

    ENDPOINT_TMPL = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "{model}:generateContent?key={api_key}"
    )

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash"):
        self.api_key = api_key
        self.model = model

    def step(
        self,
        system_prompt: str,
        history: List[Dict[str, Any]],
        tool_declarations: List[Dict[str, Any]],
        force_finish: bool = False,
        timeout: float = 15.0,
    ) -> ToolCall:
        url = self.ENDPOINT_TMPL.format(model=self.model, api_key=self.api_key)
        allowed = ["finish"] if force_finish else [t["name"] for t in tool_declarations]
        body: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": history,
            "tools": [{"functionDeclarations": tool_declarations}],
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": allowed,
                }
            },
            "generationConfig": {"temperature": 0.2},
        }
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise ModelError(f"Gemini REST call failed: {exc}") from exc

        candidates = parsed.get("candidates") or []
        if not candidates:
            raise ModelError("Gemini returned no candidates")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        for part in parts:
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                return ToolCall(name=str(fc["name"]), args=dict(fc.get("args") or {}))
        raise ModelError("Gemini did not emit a functionCall")

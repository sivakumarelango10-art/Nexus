"""Structured (JSON) generation on top of the router, with strict parsing."""

from __future__ import annotations

import json
import re
from typing import Any

from nexus.ai.models import AIRequest, AIResponse
from nexus.ai.router import AIRouter

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class StructuredOutputError(ValueError):
    pass


def extract_json(text: str) -> Any:
    """Parse JSON from model output: whole text, a fenced block, or the outermost object."""
    text = _THINK.sub("", text).strip()
    for candidate in (text, *(m.group(1) for m in _FENCE.finditer(text))):
        try:
            return json.loads(candidate.strip())
        except ValueError:
            continue
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            pass
    raise StructuredOutputError("model output is not valid JSON")


async def generate_json(router: AIRouter, request: AIRequest, required_keys: tuple[str, ...],
                        repo: str | None = None) -> tuple[dict[str, Any], AIResponse]:
    req = AIRequest(**{**request.__dict__, "json_mode": True})
    last_error = "unknown"
    for attempt in range(2):
        prompt = req.prompt if attempt == 0 else (
            f"{req.prompt}\n\nYour previous answer was invalid ({last_error}). "
            f"Reply with ONLY a JSON object containing the keys: {', '.join(required_keys)}.")
        response = await router.generate(AIRequest(**{**req.__dict__, "prompt": prompt}), repo)
        try:
            data = extract_json(response.text)
        except StructuredOutputError as exc:
            last_error = str(exc)
            continue
        if not isinstance(data, dict):
            last_error = "top-level value is not an object"
            continue
        missing = [k for k in required_keys if k not in data]
        if missing:
            last_error = f"missing keys {missing}"
            continue
        return data, response
    raise StructuredOutputError(f"no valid structured answer after 2 attempts: {last_error}")

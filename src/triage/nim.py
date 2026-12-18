"""NVIDIA NIM backend: structured output from an OpenAI-compatible chat endpoint.

Works with NVIDIA's hosted API (build.nvidia.com, the default) and with a self-hosted NIM container
(set NIM_BASE_URL=http://localhost:8000/v1). The response is constrained to the Pydantic model's JSON
schema with NIM's guided decoding (`nvext.guided_json`) and then validated with Pydantic, so callers
get the same typed object as from the Claude path and run the same validators on it.

Environment:
  NVIDIA_API_KEY   API key for the hosted endpoint (not needed for a local NIM)
  NIM_BASE_URL     default https://integrate.api.nvidia.com/v1
  NIM_MODEL        default nvidia/llama-3.3-nemotron-super-49b-v1.5 (any chat model the endpoint serves)
"""

from __future__ import annotations

import json
import os
import re
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_MODEL = "nvidia/llama-3.3-nemotron-super-49b-v1.5"


def model_name() -> str:
    return os.getenv("NIM_MODEL", DEFAULT_MODEL)


def _extract_json(text: str) -> str:
    """Accept a bare JSON object, or one wrapped in a ```json fence or surrounded by prose."""
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fenced:
        return fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in model output")
    return text[start:end + 1]


def chat_structured(system: str, user: str, output_model: type[T], *, max_tokens: int = 4096,
                    temperature: float = 0.2, client: httpx.Client | None = None, timeout: float = 120.0) -> T:
    base = os.getenv("NIM_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    key = os.getenv("NVIDIA_API_KEY")
    if not key and base == DEFAULT_BASE_URL:
        raise RuntimeError("NVIDIA_API_KEY is not set (needed for the hosted NIM endpoint)")
    schema = output_model.model_json_schema()
    body = {
        "model": model_name(),
        "messages": [
            {"role": "system", "content": f"{system}\n\nRespond with a single JSON object that matches this "
                                          f"JSON schema, and nothing else:\n{json.dumps(schema)}"},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "nvext": {"guided_json": schema},
    }
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        r = client.post(f"{base}/chat/completions", json=body, headers=headers)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"] or ""
    finally:
        if own:
            client.close()
    try:
        return output_model.model_validate_json(_extract_json(content))
    except (ValueError, ValidationError) as exc:
        raise RuntimeError(f"NIM output did not match {output_model.__name__}: {exc}") from exc

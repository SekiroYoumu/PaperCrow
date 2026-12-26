"""Chat Completions transport. Use only operator configuration, never MCP arguments."""

from __future__ import annotations

import json
from urllib.parse import urlsplit

import httpx

from .providers import api_root, loopback
from .source import Problem


class ChatReader:
    mode = "chat"

    def __init__(self, base_url, model, api_key="", transport=None):
        try:
            base_url = api_root(base_url)
        except ValueError:
            raise Problem("model_config_invalid") from None
        if not model or (not loopback(base_url) and not api_key):
            raise Problem("model_config_invalid")
        self.url = base_url + "/chat/completions"
        self.model = model
        self.key = api_key
        self.transport = transport

    async def complete(self, messages):
        headers = {"Authorization": "Bearer " + self.key} if self.key else {}
        # Optional JSON mode and sampling parameters are not universal. Don't retry
        # with a second billable request when a compatible provider rejects them.
        body = dict(model=self.model, messages=messages)
        if urlsplit(self.url).netloc == "api.deepseek.com" and self.model == "deepseek-flash":
            body.update(
                thinking={"type": "disabled"},
                temperature=0,
                response_format={"type": "json_object"},
                max_tokens=2048,
            )
        try:
            async with httpx.AsyncClient(
                transport=self.transport, trust_env=False, timeout=None, follow_redirects=False
            ) as client:
                async with client.stream("POST", self.url, headers=headers, json=body) as response:
                    if response.status_code in (401, 403):
                        raise Problem("model_unauthorized")
                    if response.status_code == 429:
                        raise Problem("model_rate_limited")
                    if response.status_code == 503:
                        raise Problem("model_busy")
                    response.raise_for_status()
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 256_000:
                            raise Problem("model_response_too_large")
            data = json.loads(raw)
            text = data["choices"][0]["message"]["content"]
            if not isinstance(text, str) or len(text) > 16000:
                raise Problem("invalid_note")
            text = text.strip()
            if text.startswith(("```json\n", "```\n")) and text.endswith("```"):
                text = text.split("\n", 1)[1][:-3].strip()
            return text, data.get("usage") or {}
        except httpx.TimeoutException:
            raise Problem("model_timeout") from None
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, UnicodeError):
            raise Problem("model_unavailable") from None

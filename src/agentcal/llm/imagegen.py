"""Cover-image generation over an OpenAI-compatible endpoint.

OpenRouter serves image models both through ``/images/generations`` and through
chat completions with ``modalities: ["image", "text"]``; which one works depends
on the model. Try both and take the first usable image so a model swap does not
require a code change.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

import httpx

from .. import secrets
from ..runner.protocol import AgentError

_DATA_URI = re.compile(r"data:image/[\w.+-]+;base64,([A-Za-z0-9+/=\s]+)")
_MAX_BYTES = 20 * 1024 * 1024


def cover_prompt(title: str, brief: str) -> str:
    """A text-free editorial illustration; an article body is not a prompt."""
    return (
        "Create one professional editorial cover illustration for an article. "
        f"Title: {title[:300]!r}. "
        f"Article ideas: {brief[:2000]!r}. "
        "Clean modern technology-editorial style, strong central subject, "
        "restrained palette, wide composition. Do not draw any text, letters, "
        "words, numbers, logos or watermarks."
    )


def _looks_like_image(raw: bytes) -> bool:
    return (
        raw.startswith(b"\x89PNG\r\n\x1a\n")
        or raw.startswith(b"\xff\xd8\xff")
        or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
    )


class ImageGenerator:
    def __init__(self, settings: dict | None = None, client: httpx.Client | None = None):
        settings = settings or {}
        self.base_url = str(settings.get("base_url") or "").rstrip("/")
        self.model = str(settings.get("model") or "")
        key_name = settings.get("key_name", "copywrite_key")
        self.key_name = "" if key_name is None else str(key_name)
        self.timeout_s = float(settings.get("timeout_s") or 180.0)
        self.size = str(settings.get("size") or "1024x1024")
        self._client = client

    def generate(self, *, title: str, brief: str, dest: Path) -> Path:
        """Write the generated cover to ``dest`` atomically and return the path."""
        if not self.base_url or not self.model:
            raise AgentError("policy", "imagegen_not_configured")
        client = self._client or httpx.Client(timeout=self.timeout_s)
        prompt = cover_prompt(title, brief)
        problems: list[str] = []
        for transport in ("images", "chat"):
            try:
                raw = self._images(client, prompt) if transport == "images" else self._chat(client, prompt)
            except AgentError as exc:
                problems.append(f"{transport}:{exc}")
                continue
            if not raw:
                problems.append(f"{transport}:no_image")
                continue
            if not _looks_like_image(raw):
                problems.append(f"{transport}:bad_image")
                continue
            if len(raw) > _MAX_BYTES:
                problems.append(f"{transport}:too_large")
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            tmp.write_bytes(raw)
            tmp.replace(dest)
            return dest
        raise AgentError("transient", f"imagegen_failed:{'; '.join(problems)[:240]}")

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        key = secrets.get_text(self.key_name) if self.key_name else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _post(self, client: httpx.Client, path: str, payload: dict) -> dict:
        try:
            response = client.post(
                f"{self.base_url}{path}",
                json=payload,
                headers=self._headers(),
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise AgentError("transient", f"imagegen:{type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            raise AgentError("policy", f"imagegen_auth_{response.status_code}")
        if response.status_code == 429:
            raise AgentError("transient", "imagegen_rate_limited")
        if response.status_code >= 500:
            raise AgentError("transient", f"imagegen_http_{response.status_code}")
        if response.status_code >= 400:
            # A 4xx usually means this transport is unsupported: let the caller
            # fall back to the other one rather than failing the whole task.
            return {}
        try:
            data = response.json()
        except ValueError as exc:
            raise AgentError("transient", "imagegen_bad_json") from exc
        return data if isinstance(data, dict) else {}

    def _fetch(self, client: httpx.Client, url: str) -> bytes:
        if url.startswith("data:"):
            match = _DATA_URI.search(url)
            if match is None:
                return b""
            return base64.b64decode(match.group(1), validate=True)
        if not url.startswith(("http://", "https://")):
            return b""
        try:
            response = client.get(url, timeout=self.timeout_s)
        except httpx.HTTPError as exc:
            raise AgentError("transient", f"imagegen_download:{type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise AgentError("transient", f"imagegen_download_http_{response.status_code}")
        return response.content

    def _images(self, client: httpx.Client, prompt: str) -> bytes:
        data = self._post(
            client,
            "/images/generations",
            {"model": self.model, "prompt": prompt, "n": 1, "size": self.size},
        )
        for item in data.get("data") or []:
            if not isinstance(item, dict):
                continue
            b64 = item.get("b64_json")
            if b64:
                return base64.b64decode(str(b64), validate=True)
            url = item.get("url")
            if url:
                return self._fetch(client, str(url))
        return b""

    def _chat(self, client: httpx.Client, prompt: str) -> bytes:
        data = self._post(
            client,
            "/chat/completions",
            {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "modalities": ["image", "text"],
            },
        )
        choices = data.get("choices") or []
        message = (choices[0].get("message") or {}) if choices else {}
        for image in message.get("images") or []:
            if not isinstance(image, dict):
                continue
            holder = image.get("image_url")
            url = (holder.get("url") if isinstance(holder, dict) else holder) or image.get("url")
            if url and (raw := self._fetch(client, str(url))):
                return raw
            b64 = image.get("b64_json")
            if b64:
                return base64.b64decode(str(b64), validate=True)
        content = str(message.get("content") or "")
        match = _DATA_URI.search(content)
        if match:
            return base64.b64decode(match.group(1), validate=True)
        return b""

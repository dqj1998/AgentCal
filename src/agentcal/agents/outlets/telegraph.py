"""Telegraph outlet: publishing through its HTTP API, no account and no browser."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx

from ... import secrets
from ...http import make_client as _http_client
from ...runner.protocol import AgentError, Step
from .base import Outlet, first_line_title

API = "https://api.telegra.ph"
# File upload is the one Telegraph endpoint that is not an api.telegra.ph method.
UPLOAD = "https://telegra.ph/upload"


class TelegraphOutlet(Outlet):
    name = "telegraph"
    max_chars = 20000
    content_format = "plain"

    def __init__(self, name: str = "telegraph", spec: dict | None = None, settings: dict | None = None):
        spec = spec or {}
        self.settings = settings or {}
        self.token = spec.get("telegraph_token") or secrets.get_text("telegraph_token")
        self.author = spec.get("author_name", "AgentCal")
        self.api = str(spec.get("api_url") or API).rstrip("/")
        self.upload_url = str(spec.get("upload_url") or UPLOAD)
        self.image_fallback = str(spec.get("image_fallback") or "text").strip().lower()

    def steps(self, task: dict) -> list[Step]:
        if not self.token:
            raise AgentError("policy", "telegraph_token_missing")
        return [Step("publish")]

    def perform(self, step: Step, ctx: dict) -> str | None:
        task = ctx.get("task") or {}
        text = (ctx.get("content") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        title, body = first_line_title(text, max_len=200)
        if not title:
            title = (ctx.get("title") or task.get("title") or "AgentCal").strip()[:200]
            body = text
        paragraphs = [part for part in re.split(r"\n\s*\n", body) if part.strip()] or [body]
        nodes = [{"tag": "p", "children": [line]} for line in paragraphs]
        figures, skipped = self._figures(ctx.get("images") or [])
        content = json.dumps(figures + nodes)
        payload = {
            "access_token": self.token,
            "title": title,
            "author_name": self.author,
            "content": content,
        }
        client = _http_client()
        try:
            response = client.post(f"{self.api}/createPage", data=payload, timeout=30)
        except httpx.HTTPError as exc:
            raise AgentError("transient", f"telegraph:{type(exc).__name__}") from exc
        if response.status_code >= 500:
            raise AgentError("transient", f"telegraph_http_{response.status_code}")
        if response.status_code >= 400:
            raise AgentError(
                "policy", f"telegraph_http_{response.status_code}:{_snippet(response)}"
            )
        data = _json_object(response, "telegraph")
        if not data.get("ok"):
            raise AgentError("policy", f"telegraph_error:{data.get('error', 'unknown')}")
        result = data.get("result")
        url = str(result.get("url") or "") if isinstance(result, dict) else ""
        if not url:
            raise AgentError("transient", "telegraph_no_url")
        if skipped:
            # The success card shows output_ref, so the omission stays visible to the user.
            return f"{url} (images skipped: {'; '.join(skipped)})"
        return url

    def _figures(self, images: list) -> tuple[list[dict], list[str]]:
        figures: list[dict] = []
        skipped: list[str] = []
        for image in (images or [])[:6]:
            try:
                figures.append(self._figure(image))
            except AgentError as exc:
                if self.image_fallback != "text":
                    raise
                skipped.append(str(exc)[:80])
        return figures, skipped

    def _figure(self, image: dict) -> dict:
        if not isinstance(image, dict):
            raise AgentError("policy", "image_path_missing")
        path = str(image.get("path") or "")
        mime = str(image.get("mime") or "application/octet-stream")
        src = self._upload(path, mime)
        return {"tag": "figure", "children": [{"tag": "img", "attrs": {"src": src}}]}

    def _upload(self, path: str, mime: str) -> str:
        if not path:
            raise AgentError("policy", "image_path_missing")
        client = _http_client()
        try:
            with open(path, "rb") as fh:
                response = client.post(
                    self.upload_url,
                    data={"access_token": self.token},
                    files={"file": (Path(path).name, fh, mime)},
                    timeout=60,
                )
        except OSError as exc:
            raise AgentError("policy", "image_unreadable") from exc
        except httpx.HTTPError as exc:
            raise AgentError("transient", f"telegraph_upload:{type(exc).__name__}") from exc
        if response.status_code >= 500:
            raise AgentError("transient", f"telegraph_upload_http_{response.status_code}")
        if response.status_code >= 400:
            raise AgentError(
                "policy", f"telegraph_upload_http_{response.status_code}:{_snippet(response)}"
            )
        src = _upload_src(_json_payload(response, "telegraph_upload"))
        if not src:
            raise AgentError("transient", "telegraph_upload_bad_response")
        return "https://telegra.ph" + src if src.startswith("/") else src


def _snippet(response: httpx.Response, limit: int = 160) -> str:
    try:
        text = response.text.strip()
    except Exception:  # noqa: BLE001 - a broken body must not hide the status code
        return ""
    return " ".join(text.split())[:limit]


def _json_payload(response: httpx.Response, label: str):
    try:
        return response.json()
    except ValueError as exc:
        raise AgentError("transient", f"{label}_bad_json") from exc


def _json_object(response: httpx.Response, label: str) -> dict:
    data = _json_payload(response, label)
    if not isinstance(data, dict):
        # telegra.ph answers some errors with a bare JSON string, e.g. "Unknown error".
        raise AgentError("transient", f"{label}_bad_response:{str(data)[:120]}")
    return data


def _upload_src(data) -> str:
    if isinstance(data, list):
        # Classic telegra.ph/upload answer: [{"src": "/file/..."}].
        first = data[0] if data else None
        return str(first.get("src") or "") if isinstance(first, dict) else ""
    if isinstance(data, dict):
        if not data.get("ok"):
            raise AgentError("policy", f"telegraph_upload_error:{data.get('error', 'unknown')}")
        result = data.get("result")
        if isinstance(result, list) and result and isinstance(result[0], dict):
            return str(result[0].get("src") or "")
    return ""

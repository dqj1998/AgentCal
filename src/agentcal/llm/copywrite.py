"""Marketing copy generation over an OpenAI-compatible chat endpoint."""
from __future__ import annotations

import json
import re
import time
from typing import Callable

import httpx

from .. import secrets
from ..runner.protocol import AgentError

SYSTEM = (
    "You are the author of the post itself. Write the finished, publish-ready body text in the "
    "requested language. If the brief or title explicitly asks for a different language, follow it. "
    "The brief says what the post should achieve; the source is the factual "
    "material to write from. When source material is provided, build the post out of it and do not "
    "invent facts it does not contain. Never copy, restate, summarize, or explain the brief, and "
    "never mention outlets, character limits, or what you are about to do. When format is "
    "markdown, use real Markdown structure: '##' section headings, '-' bullets and '**bold**'. "
    "Return JSON only: {\"text\": \"...\", \"title\": \"...\"}. The title must be the "
    "article's real title inferred from the source, never a PDF header/footer, page number or "
    "image caption. Do not emit image Markdown or fake image paths; covers are attached "
    "separately. Keep fenced code blocks and their backticks exactly as written. Do not add "
    "markdown fences, explanations, or a trailing newline."
)

MAX_SOURCE_CHARS = 60000
_MD_HEADING_LINE = re.compile(r"(?m)^#{1,6}[ \t]+\S")

# A generated text this close to the brief is the model restating the instruction, not writing copy.
ECHO_RATIO = 0.5
ECHO_MIN_GRAMS = 10


class Copywriter:
    def __init__(self, settings: dict | None = None, client: httpx.Client | None = None):
        settings = settings or {}
        self.base_url = str(settings.get("base_url") or "").rstrip("/")
        self.model = str(settings.get("model") or "")
        key_name = settings.get("key_name", "copywrite_key")
        self.key_name = "" if key_name is None else str(key_name)
        self.timeout_s = float(settings.get("timeout_s") or 60.0)
        self._client = client

    def write(
        self,
        *,
        brief: str,
        title: str,
        outlet: str,
        max_chars: int,
        content_format: str,
        language: str = "en",
        source: str = "",
        measure: Callable[[str], int] | None = None,
        length_note: str = "",
    ) -> dict:
        if not self.base_url or not self.model:
            raise AgentError("policy", "copywrite_not_configured")
        client = self._client or httpx.Client(timeout=self.timeout_s)
        messages = [
            {"role": "system", "content": SYSTEM},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "brief": brief,
                        "title": title,
                        "outlet": outlet,
                        "language": language,
                        "max_chars": max_chars,
                        "length_note": length_note,
                        "format": content_format,
                        "source": (source or "")[:MAX_SOURCE_CHARS],
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        started = time.monotonic()
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.7,
            "response_format": {"type": "json_object"},
        }
        problem = ""
        for _ in range(2):
            content, usage = self._chat(client, payload)
            text = self._extract(content)
            problem = self._check(text, max_chars, brief, measure)
            if not problem and content_format == "markdown" and not _MD_HEADING_LINE.search(text):
                problem = "missing_structure"
            if not problem:
                return {
                    "text": text,
                    "title": self._extract_title(content),
                    "model": self.model,
                    "prompt_tokens": usage[0],
                    "completion_tokens": usage[1],
                    "latency_ms": int((time.monotonic() - started) * 1000),
                }
            messages = messages[:2] + [
                {"role": "assistant", "content": content[:2000]},
                {
                    "role": "user",
                    "content": f"Invalid: {problem}. {_hint(problem)} Return JSON only with a corrected \"text\".",
                },
            ]
            payload["messages"] = messages
        raise AgentError("transient", f"copywrite_invalid_output:{problem}")

    def _chat(self, client: httpx.Client, payload: dict) -> tuple[str, tuple[int, int]]:
        headers = {"Content-Type": "application/json"}
        key = secrets.get_text(self.key_name) if self.key_name else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            response = client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise AgentError("transient", f"copywrite:{type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            raise AgentError("policy", f"copywrite_auth_{response.status_code}")
        if response.status_code == 429:
            raise AgentError("transient", "copywrite_rate_limited")
        if response.status_code >= 500:
            raise AgentError("transient", f"copywrite_http_{response.status_code}")
        if response.status_code >= 400:
            raise AgentError("policy", f"copywrite_http_{response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise AgentError("transient", "copywrite_bad_json") from exc
        choices = data.get("choices") or []
        if choices:
            content = ((choices[0].get("message") or {}).get("content") or "").strip()
        else:
            content = ((data.get("message") or {}).get("content") or "").strip()
        usage = data.get("usage") or {}
        return content, (
            int(usage.get("prompt_tokens") or data.get("prompt_eval_count") or 0),
            int(usage.get("completion_tokens") or data.get("eval_count") or 0),
        )

    @staticmethod
    def _parse(content: str) -> dict:
        try:
            obj = json.loads(content)
        except json.JSONDecodeError:
            return {}
        return obj if isinstance(obj, dict) else {}

    @staticmethod
    def _extract(content: str) -> str:
        return str(Copywriter._parse(content).get("text") or "").strip()

    @staticmethod
    def _extract_title(content: str) -> str:
        return str(Copywriter._parse(content).get("title") or "").strip()

    @staticmethod
    def _check(
        text: str,
        max_chars: int,
        brief: str = "",
        measure: Callable[[str], int] | None = None,
    ) -> str:
        if not text:
            return "empty_text"
        size = (measure or len)(text)
        if size > max_chars:
            return f"too_long:{size}>{max_chars}"
        if _echoes_brief(text, brief):
            return "brief_echo"
        return ""


def _bigrams(text: str) -> set[str]:
    compact = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", text or "").lower()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


HINTS = {
    "empty_text": "The text must not be empty.",
    "brief_echo": "Write the post itself; do not restate or summarize the brief.",
    "missing_structure": "Add Markdown section headings starting with ##.",
}


def _hint(problem: str) -> str:
    if problem.startswith("too_long"):
        return "Shorten the text below the limit."
    return HINTS.get(problem, "")


def _echoes_brief(text: str, brief: str) -> bool:
    text_grams = _bigrams(text)
    brief_grams = _bigrams(brief)
    if len(brief_grams) < ECHO_MIN_GRAMS or not text_grams:
        return False
    return len(text_grams & brief_grams) / len(text_grams) >= ECHO_RATIO

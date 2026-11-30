"""Calendar attachments: download Drive files into a run's artifact directory."""
from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path
from typing import Callable

import httpx
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .runner.protocol import AgentError

DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"
MAX_TEXT_CHARS = 60000
MAX_IMAGE_BYTES = 20_000_000
MAX_VIDEO_BYTES = 100_000_000
MAX_PDF_BYTES = 20_000_000
MAX_ATTACHMENTS = 8
TEXT_SUFFIXES = (
    ".md", ".markdown", ".txt", ".json", ".csv", ".html", ".htm", ".xml", ".yaml", ".yml"
)


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")[:120]


def _is_text(mime: str, title: str) -> bool:
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        return True
    return Path(title).suffix.lower() in TEXT_SUFFIXES


def _is_pdf(mime: str, title: str) -> bool:
    return mime == "application/pdf" or Path(title).suffix.lower() == ".pdf"


def _is_image(mime: str, title: str) -> bool:
    return mime.startswith("image/")


def _is_video(mime: str, title: str) -> bool:
    return mime.startswith("video/")


def _extract_pdf_text(data: bytes) -> str:
    reader = PdfReader(BytesIO(data))
    pages = (page.extract_text() or "" for page in reader.pages)
    return "\n\n".join(pages)[:MAX_TEXT_CHARS].strip()


class AttachmentFetcher:
    """Materialise one task's Drive attachments next to the run's other artifacts."""

    def __init__(
        self,
        token: Callable[[], str],
        client: httpx.Client,
        artifacts_dir: str | Path,
        timeout_s: float = 60.0,
    ):
        self.token = token
        self.client = client
        self.artifacts_dir = Path(artifacts_dir)
        self.timeout_s = timeout_s

    def materialize(self, attachments: list[dict], run_id: str) -> dict:
        """Return source text, verbatim text, media and skipped attachments."""
        dest = self.artifacts_dir / run_id / "attachments"
        texts: list[str] = []
        verbatim: list[str] = []
        images: list[dict] = []
        media: list[dict] = []
        skipped: list[str] = []
        for index, item in enumerate((attachments or [])[:MAX_ATTACHMENTS]):
            file_id = str(item.get("file_id") or "").strip()
            title = str(item.get("title") or file_id or "attachment")
            mime = str(item.get("mime_type") or "")
            if not file_id:
                continue
            if _is_text(mime, title):
                data = self._download(file_id, MAX_TEXT_CHARS * 4, title)
                body = data.decode("utf-8", "replace")
                texts.append(f"## {title}\n{body}")
                verbatim.append(body)
            elif _is_pdf(mime, title):
                data = self._download(file_id, MAX_PDF_BYTES, title)
                try:
                    body = _extract_pdf_text(data)
                except PdfReadError as exc:
                    raise AgentError("human_required", f"attachment_pdf_unreadable:{title}") from exc
                texts.append(f"## {title}\n{body}")
                verbatim.append(body)
            elif _is_image(mime, title) or _is_video(mime, title):
                video = _is_video(mime, title)
                data = self._download(file_id, MAX_VIDEO_BYTES if video else MAX_IMAGE_BYTES, title)
                dest.mkdir(parents=True, exist_ok=True)
                path = dest / f"{index:02d}-{safe_name(title)}"
                path.write_bytes(data)
                item = {"path": str(path), "mime": mime, "title": title}
                media.append(item)
                if not video:
                    images.append(item)
            else:
                skipped.append(title)
        return {
            "source_text": "\n\n".join(texts)[:MAX_TEXT_CHARS],
            "source_text_verbatim": "\n\n".join(verbatim),
            "images": images,
            "media": media,
            "skipped": skipped,
        }

    def _download(self, file_id: str, limit: int, title: str) -> bytes:
        try:
            response = self.client.get(
                f"{DRIVE_FILES}/{file_id}",
                params={"alt": "media"},
                headers={"Authorization": f"Bearer {self.token()}"},
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise AgentError("transient", f"attachment:{type(exc).__name__}") from exc
        if response.status_code == 401:
            raise AgentError("transient", "drive_unauthorized")
        if response.status_code == 403:
            if _error_reason(response) == "accessNotConfigured":
                raise AgentError("human_required", "drive_api_disabled")
            raise AgentError("human_required", "drive_scope_missing")
        if response.status_code == 404:
            raise AgentError("policy", f"attachment_missing:{title}")
        if response.status_code >= 400:
            raise AgentError("transient", f"attachment_http_{response.status_code}")
        data = response.content
        if len(data) > limit:
            raise AgentError("policy", f"attachment_too_large:{title}")
        return data


def _error_reason(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return ""
    errors = (data.get("error") or {}).get("errors") or []
    if not errors:
        return ""
    return str((errors[0] or {}).get("reason") or "")

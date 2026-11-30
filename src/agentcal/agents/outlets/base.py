"""Outlet contract: a publishing target used by role agents, never an agent itself."""
from __future__ import annotations

import re
from html import escape as _escape

from ...runner.protocol import Step

DEFAULT_LANGUAGE = "en"
OUTLET_LANGUAGES = {"note": "ja", "note.com": "ja"}

_HEADING = re.compile(r"^#{1,6}\s+")
_MD_HEADING_LINE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")
_LIST_MARKER = re.compile(r"(?m)^[ \t]*(?:\d+[.)]|[-*•])[ \t]+")
_NUMBERED_HEADING = re.compile(r"(?m)^([ \t]*)(\d+[.)])([ \t]+)(?=\S)")
_MARKDOWN_HEADING = re.compile(r"(?m)^([ \t]*)#{1,6}[ \t]+(?:\d+[.)][ \t]+)?(?=\S)")
_MARKDOWN_QUOTE = re.compile(r"(?m)^([ \t]*)>[ \t]?(?=\S)")
_HORIZONTAL_RULE = re.compile(r"(?m)^[ \t]*(?:-{2,}|\*{3,}|_{3,})[ \t]*(?:\n|$)")
_INLINE_MARKDOWN = re.compile(r"(\*\*|__|\*|_)(.+?)\1|`([^`\n]+)`")
_IMAGE_ONLY = re.compile(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$")
_ZWSP = "\u200b"

# Markdown constructs a rich editor only renders when they arrive as HTML.
_MD_HEADING = re.compile(r"^(#{1,6})[ \t]+(\S.*)$")
_MD_NUMBERED = re.compile(r"^(\d+[.)])[ \t]+(\S.*)$")
_MD_BULLET = re.compile(r"^[-*+][ \t]+(\S.*)$")
_MD_QUOTE = re.compile(r"^>[ \t]?(\S.*)$")
_MD_HR = re.compile(r"^[ \t]*(?:-{2,}|\*{3,}|_{3,})[ \t]*$")
_MD_NUMBER_PREFIX = re.compile(r"^\d+[.)][ \t]+")
_MD_CODE = re.compile(r"`([^`]+)`")
_MD_STRONG = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_MD_EMPHASIS = re.compile(
    r"(?<!\*)\*(?!\s)([^*]+?)(?<!\s)\*(?!\*)|(?<![A-Za-z0-9_])_(?!\s)([^_]+?)(?<!\s)_(?![A-Za-z0-9_])"
)
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")

# Rich editors typograph what they receive: apostrophes and quotes become curly and
# unspaced dashes gain spaces. Verification compares the words, not the typography.
_TYPOGRAPHY = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2013": "\u2014",
        "\u2026": "...",
    }
)
# Editors pad an em dash with whitespace, including hair spaces; fold after collapsing it.
_SPACED_DASH = re.compile(r"\s*\u2014\s*")


def normalize(text: str) -> str:
    folded = " ".join((text or "").translate(_TYPOGRAPHY).split())
    return _SPACED_DASH.sub("\u2014", folded)


def canonical_text(text: str) -> str:
    """Comparison form: editor list markers are CSS and absent from innerText."""
    cleaned = (text or "").replace(_ZWSP, "")
    return normalize(_LIST_MARKER.sub("", cleaned))


def strip_markdown(text: str) -> str:
    """Strip Markdown markers that rich editors reinterpret or render differently."""
    cleaned = _HORIZONTAL_RULE.sub("", text or "")
    cleaned = _MARKDOWN_HEADING.sub(lambda match: match.group(1), cleaned)
    cleaned = _MARKDOWN_QUOTE.sub(lambda match: match.group(1), cleaned)
    return _INLINE_MARKDOWN.sub(
        lambda match: match.group(2) if match.group(2) is not None else match.group(3),
        cleaned,
    )


def strip_numbered_headings(text: str) -> str:
    """Remove Markdown and list numbering from section headings before rich-editor typing."""
    cleaned = strip_markdown(text)
    return _NUMBERED_HEADING.sub(lambda match: match.group(1), cleaned)


def _inline_html(text: str) -> str:
    """Escape one line, then restore the inline Markdown it carries."""
    escaped = _escape(text, quote=False)
    escaped = _MD_CODE.sub(lambda match: f"<code>{match.group(1)}</code>", escaped)
    escaped = _MD_STRONG.sub(
        lambda match: f"<strong>{match.group(1) or match.group(2)}</strong>", escaped
    )
    escaped = _MD_EMPHASIS.sub(
        lambda match: f"<em>{match.group(1) or match.group(2)}</em>", escaped
    )
    return _MD_LINK.sub(lambda match: f'<a href="{match.group(2)}">{match.group(1)}</a>', escaped)


def markdown_to_html(text: str, levels: dict | None = None) -> str:
    """Render the copy's Markdown as the HTML a rich editor pastes as real blocks.

    Rich editors do not interpret Markdown pasted as plain text: Medium prints the
    literal "##" and "**" and even rewrites "---" into a dash. Pasting text/html
    instead yields real heading, bold, list and quote blocks. Only the constructs the
    copy actually uses are converted; anything else stays a paragraph.

    ``levels`` remaps Markdown heading depth onto the editor's own levels, so a site
    whose sub-heading style is <h4> can render "###" as one.
    """
    mapping = {int(key): int(value) for key, value in (levels or {}).items()}
    blocks: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []
    quote: list[str] = []
    ordered = False

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(f"<p>{_inline_html(' '.join(paragraph))}</p>")
            paragraph.clear()

    def flush_list() -> None:
        nonlocal ordered
        if not items:
            return
        tag = "ol" if ordered else "ul"
        body = "".join(f"<li>{_inline_html(item)}</li>" for item in items)
        blocks.append(f"<{tag}>{body}</{tag}>")
        items.clear()
        ordered = False

    def flush_quote() -> None:
        if quote:
            blocks.append(f"<blockquote>{_inline_html(' '.join(quote))}</blockquote>")
            quote.clear()

    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            # A blank line between items is a loose list, not the end of it; the
            # list closes when the next line is not a list item.
            flush_paragraph()
            flush_quote()
            continue
        if _MD_HR.match(line):
            flush_paragraph()
            flush_list()
            flush_quote()
            blocks.append("<hr>")
            continue
        heading = _MD_HEADING.match(line)
        if heading:
            flush_paragraph()
            flush_list()
            flush_quote()
            depth = len(heading.group(1))
            title = _MD_NUMBER_PREFIX.sub("", heading.group(2)).strip()
            level = mapping.get(depth, depth)
            blocks.append(f"<h{level}>{_inline_html(title)}</h{level}>")
            continue
        quoted = _MD_QUOTE.match(line)
        if quoted:
            flush_paragraph()
            flush_list()
            quote.append(quoted.group(1))
            continue
        bullet = _MD_BULLET.match(line)
        if bullet:
            flush_paragraph()
            flush_quote()
            if ordered:
                flush_list()
            items.append(bullet.group(1))
            continue
        numbered = _MD_NUMBERED.match(line)
        if numbered:
            flush_paragraph()
            flush_quote()
            if items and not ordered:
                flush_list()
            ordered = True
            items.append(numbered.group(2))
            continue
        flush_list()
        flush_quote()
        paragraph.append(line)
    flush_paragraph()
    flush_list()
    flush_quote()
    return "".join(blocks)


def rich_text(text: str) -> str:
    """Comparison form for a rich-pasted body: the words the HTML paste renders."""
    return canonical_text(strip_markdown(text))


def markdown_has_heading(text: str) -> bool:
    """Whether copy carries a Markdown heading for the rich paste to render."""
    return bool(_MD_HEADING_LINE.search(text or ""))


def draft_text(text: str) -> str:
    """Strict editor comparison form: tolerate rendered Markdown, keep literal list markers."""
    cleaned = strip_markdown((text or "").replace(_ZWSP, ""))
    return normalize(cleaned)


def first_line_title(text: str, *, max_len: int = 0) -> tuple[str, str]:
    """Split an article whose first line is its own title into (title, body).

    A blank line after the first line is required, so a hard-wrapped first
    paragraph is never mistaken for a heading. Returns ("", text) otherwise.
    """
    parts = re.split(r"\n\s*\n", text or "", maxsplit=1)
    if len(parts) != 2:
        return "", text
    head, body = parts[0].strip(), parts[1].strip()
    head = _HEADING.sub("", head).strip()
    # A generated PDF header often arrives as a standalone image line. It is not
    # an article title; try the next text block instead of stealing that line.
    while head and _IMAGE_ONLY.match(head):
        parts = re.split(r"\n\s*\n", body, maxsplit=1)
        if len(parts) != 2:
            return "", text
        head, body = parts[0].strip(), parts[1].strip()
        head = _HEADING.sub("", head).strip()
    if "\n" in head or not head or not body or (max_len and len(head) > max_len):
        return "", text
    return head, body


def outlet_language(name: str, spec: dict | None = None) -> str:
    configured = str((spec or {}).get("language") or "").strip()
    if configured:
        return configured
    return OUTLET_LANGUAGES.get(str(name or "").lower(), DEFAULT_LANGUAGE)


class Outlet:
    name = "abstract"
    needs_profile = False
    max_chars = 20000
    content_format = "plain"
    length_note = ""

    def measure(self, text: str) -> int:
        return len(text)

    def steps(self, task: dict) -> list[Step]:
        raise NotImplementedError

    def perform(self, step: Step, ctx: dict) -> str | None:
        raise NotImplementedError

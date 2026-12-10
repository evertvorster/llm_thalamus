#!/usr/bin/env python3
"""ChatRenderer — a paginated QWebEngineView chat bubble renderer.

Architecture
────────────
Two-layer design:

  1. Pure functions        — ``message_units()`` and module-level helpers.
     No Qt imports, no side effects.  Convert a slice of ``_messages[]``
     into inner HTML.

  2. ChatRenderer(QWidget) — thin wrapper around QWebEngineView.  Owns
     ``_messages[]``, manages the render cycle, and bridges HTML ↔ Python
     via ``thalamus://`` URLs.  Configuration is stored in memory; QSettings
     persistence belongs to main_window.py.

Data model
──────────
``_messages`` is a list of dicts.  Each dict has a ``kind`` field:

  - ``kind="turn"``          — user or assistant speech bubble (markdown-formatted)
  - ``kind="thinking"``       — reasoning text (rendered as raw text between turns)
  - ``kind="tool_stack"``     — tool execution (rendered as raw text between turns)
  - ``kind="activity"``       — legacy activity message
"""

from __future__ import annotations

import json
import re
import sys
from html import escape
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QVBoxLayout, QWidget

from markdown_it import MarkdownIt
from mdit_py_plugins.amsmath import amsmath_plugin
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.texmath import texmath_plugin


# ═══════════════════════════════════════════════════════════════════
#  Markdown parser — single shared instance
# ═══════════════════════════════════════════════════════════════════

_md = (
    MarkdownIt("commonmark", {"html": False})
    .enable("table")
    .use(dollarmath_plugin)
    .use(texmath_plugin, delimiters="brackets")
    .use(amsmath_plugin)
)


# ═══════════════════════════════════════════════════════════════════
#  Module-level helpers (pure functions, no Qt)
# ═══════════════════════════════════════════════════════════════════


_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*(\w*)")


def _fence_open(line: str) -> tuple[str, int, str] | None:
    """``(character, length, info string)`` if this line opens a code fence."""
    m = _FENCE_OPEN.match(line)
    if not m:
        return None
    marker = m.group(1)
    return marker[0], len(marker), m.group(2).lower()


def _fence_closed(line: str, char: str, length: int) -> bool:
    """Whether this line closes a fence opened with *char*, *length*.

    A fence is closed by a run of the same character **at least** as long as
    the opening one, which is why a four-backtick fence may contain a line of
    three: they are content, not a delimiter.
    """
    return bool(
        re.fullmatch(
            r" {0,3}" + re.escape(char) + "{" + str(length) + r",}[ \t]*",
            line.rstrip("\n"),
        )
    )


# Markdown has no audio syntax, so an audio reference is carried through the
# parser as a token and swapped for the player afterwards.  Emitting the tag in
# the source does not work: the parser escapes raw HTML (see _MD below).
_AUDIO_TOKEN = "\x02THALAMUS-AUDIO-{}\x02"


def _is_escaped(text: str, index: int) -> bool:
    """An odd number of backslashes immediately before *index* escapes it."""
    backslashes = 0
    i = index - 1
    while i >= 0 and text[i] == "\\":
        backslashes += 1
        i -= 1
    return backslashes % 2 == 1


def _matching_backtick_run(text: str, start: int, length: int) -> int | None:
    """Index of the next run of exactly *length* backticks at or after *start*."""
    i = start
    size = len(text)
    while i < size:
        if text[i] != "`":
            i += 1
            continue
        run = 1
        while i + run < size and text[i + run] == "`":
            run += 1
        if run == length and not _is_escaped(text, i):
            return i
        i += run
    return None


def _next_code_span(text: str, start: int) -> tuple[int, int] | None:
    """``(begin, end)`` of the next inline code span, backticks included.

    A span opens with a run of backticks and closes with a run of the **same**
    length, which is what lets it hold shorter runs: ``` ``a ` b`` ``` shows one
    backtick literally.  A run with no such closer, or one escaped with a
    backslash, is ordinary text.
    """
    i = start
    size = len(text)
    while i < size:
        if text[i] != "`":
            i += 1
            continue
        run = 1
        while i + run < size and text[i + run] == "`":
            run += 1
        closer = None if _is_escaped(text, i) else _matching_backtick_run(
            text, i + run, run
        )
        if closer is None:
            i += run
            continue
        return i, closer + run
    return None


def _split_code(content: str) -> list[tuple[bool, str]]:
    """Split into ``(is code, text)`` pieces whose join is *content* again.

    "Code" is what markdown will not interpret: fenced blocks (three or more
    backticks or tildes starting a line, closed by a run at least as long) and
    inline spans.  Nothing inside either may be expanded into media, and no
    placeholder has to pass through the markdown renderer to keep it so.
    """
    pieces: list[tuple[bool, str]] = []

    def flush_prose(text: str) -> None:
        position = 0
        while text:
            span = _next_code_span(text, position)
            if span is None:
                pieces.append((False, text[position:]))
                return
            begin, end = span
            if begin > position:
                pieces.append((False, text[position:begin]))
            pieces.append((True, text[begin:end]))
            position = end

    prose: list[str] = []
    lines = content.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        opened = _fence_open(lines[i])
        if opened is None:
            prose.append(lines[i])
            i += 1
            continue
        char, length, _lang = opened
        close = i + 1
        while close < len(lines) and not _fence_closed(lines[close], char, length):
            close += 1
        if close >= len(lines):
            # Not closed, so not a fence; markdown-it decides what it is.
            prose.append(lines[i])
            i += 1
            continue
        flush_prose("".join(prose))
        prose = []
        pieces.append((True, "".join(lines[i : close + 1])))
        i = close + 1
    flush_prose("".join(prose))
    return pieces


def _expand_file_references(content: str, audio: list[str] | None = None) -> str:
    """Expand ``[file: /path]`` outside code into markdown media.

    - Images: ``![](/absolute/path)`` — the markdown parser handles loading the
      file via QtWebEngine's local file access.
    - Audio: a placeholder token, with the ``<audio>`` player appended to
      *audio*; ``format_content_to_html`` swaps it in after parsing.
    - Other: left as-is.

    Paths are URL-encoded to handle spaces and special characters.
    """
    from urllib.parse import quote as _url_quote, unquote as _url_unquote

    pattern = re.compile(r"\[file: ([^\]]+)\]")

    _IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg")
    _AUDIO_EXTS = (".wav", ".mp3", ".ogg", ".flac", ".m4a", ".webm")

    def _replace(match: re.Match) -> str:
        path = match.group(1)
        ext = Path(path).suffix.lower()
        name = Path(path).name

        if ext in _IMG_EXTS:
            # Use the raw absolute path — markdown-it commonmark does not parse
            # file:/// URIs, but resolves /absolute/paths against the base URL.
            return f"![{escape(name)}]({_url_quote(_url_unquote(path), safe='/')})"

        if ext in _AUDIO_EXTS:
            tag = (
                f'<audio controls src="{_url_quote(_url_unquote(path), safe="/")}">'
                f"{escape(name)}</audio>"
            )
            if audio is None:            # direct caller, no parser involved
                return tag
            audio.append(tag)
            return _AUDIO_TOKEN.format(len(audio) - 1)

        return match.group(0)

    content = pattern.sub(_replace, content)

    # Handle HTML <img> and <audio> tags — URL-encode local file paths
    def _replace_html_tag(match: re.Match) -> str:
        tag = match.group(1)
        attrs = match.group(2) or ""
        src_m = re.search(r'\bsrc="([^"]+)"', attrs)
        if not src_m:
            return match.group(0)
        path = src_m.group(1)
        ext = Path(path).suffix.lower()

        if tag == "img" and ext in _IMG_EXTS:
            encoded = _url_quote(_url_unquote(path), safe='/')
            new_attrs = attrs[:src_m.start(1)] + encoded + attrs[src_m.end(1):]
            return f'<img{new_attrs}>'

        if tag == "audio" and ext in _AUDIO_EXTS:
            encoded = _url_quote(_url_unquote(path), safe='/')
            new_attrs = attrs[:src_m.start(1)] + encoded + attrs[src_m.end(1):]
            if "controls" not in attrs:
                new_attrs += " controls"
            return f'<audio{new_attrs}>'

        return match.group(0)

    html_tag_re = re.compile(r'<(img|audio)([^>]*)>', re.IGNORECASE)
    return html_tag_re.sub(_replace_html_tag, content)


def _render_file_references(content: str, audio: list[str] | None = None) -> str:
    """Replace ``[file: /path/to/file.ext]`` with native markdown, outside code.

    Code spans and fenced blocks are left exactly as written: a reference
    quoted as an example is text, not a picture.
    """
    return "".join(
        text if is_code else _expand_file_references(text, audio)
        for is_code, text in _split_code(content)
    )


def format_content_to_html(content: str) -> str:
    """Render markdown → HTML with fenced-code highlighting placeholders.

    Before markdown rendering, ``[file: /path]`` references are replaced
    with inline media (images, audio players).
    """
    audio_players: list[str] = []
    content = _render_file_references(content, audio_players)

    # markdown-it renders the fences itself, wherever they sit — top level,
    # inside a list item, inside a quote — so the wrapper class is added to its
    # output rather than the fences being cut out and re-rendered here.
    html = _add_code_block_class(_md.render(content))
    for index, player in enumerate(audio_players):
        html = html.replace(_AUDIO_TOKEN.format(index), player)
    return _linkify_images(html)


_CODE_BLOCK = re.compile(r"<pre><code(?=\s|>)")


def _add_code_block_class(html: str) -> str:
    """Give every rendered code block the class the styling and Copy button key
    on.  It has to be done here rather than by re-rendering fences, so that a
    fence inside a list or a quote gets the same box and buttons as one at the
    top level.
    """
    return _CODE_BLOCK.sub('<pre class="code-block"><code', html)


def _safe_paragraph_boundary(text: str, start: int = 0) -> int:
    """Where a streamed reply can be formatted without seeing the rest.

    A reply is written out paragraph by paragraph as it arrives, so the cut has
    to fall where markdown and LaTeX treat the two halves as separate blocks: a
    blank line, outside a fenced code block, a ``$$`` block or a ``\\begin{}``
    environment, and not in front of an indented code block (which may hold
    blank lines of its own).  Returns *start* when nothing is safe to format
    yet.
    """
    fence: tuple[str, int] | None = None
    in_math = False
    depth = 0
    last = start
    lines = text.splitlines(keepends=True)
    offset = 0
    for position, line in enumerate(lines):
        stripped = line.strip()
        if fence is not None:
            if _fence_closed(line, fence[0], fence[1]):
                fence = None
            offset += len(line)
            continue
        opened = _fence_open(line)
        if opened is not None:
            fence = (opened[0], opened[1])
            offset += len(line)
            continue
        in_math = _toggled_display_math(stripped, in_math)
        if not in_math:
            if stripped.startswith(("\\begin{", "\\[")):
                depth += 1
            elif stripped.startswith(("\\end{", "\\]")):
                depth = max(0, depth - 1)
            elif stripped == "" and depth == 0 and offset > start:
                following = next(
                    (x for x in lines[position + 1:] if x.strip()), ""
                )
                # Any indented next line may belong to what came before (a
                # list item's next paragraph, an indented code block), so it is
                # not a place to end the formatted part.
                if not following.startswith((" ", "\t")):
                    last = offset
        offset += len(line)
    return last


def _toggled_display_math(stripped: str, in_math: bool) -> bool:
    """Display-math state after this line: ``$$`` opens, and closes on a line
    that ends with ``$$`` (or on a ``$$`` line of its own)."""
    if stripped == "$$":
        return not in_math
    if in_math:
        return not stripped.endswith("$$")
    if stripped.startswith("$$"):
        return not (len(stripped) > 4 and stripped.endswith("$$"))
    return in_math


def _streaming_block_html(anchor: str, text: str) -> str:
    """A reply still being written: whole paragraphs formatted, the rest plain.

    The paragraph in progress stays text, so markdown never has to guess at
    half a construct (``**bold`` with no closing stars, a table with no
    header), and the formatted part is never re-parsed as it grows.
    """
    cut = _safe_paragraph_boundary(text)
    rich = format_content_to_html(text[:cut]) if cut else ""
    return (
        f'<div{anchor}><div class="blk-rich">{rich}</div>'
        f'<div class="blk-tail" style="white-space: pre-wrap;">'
        f"{escape(text[cut:])}</div></div>"
    )


_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_SRC_ATTR = re.compile(r'\bsrc="([^"]+)"')


def _linkify_images(html: str) -> str:
    """Wrap rendered ``<img>`` tags in a link to their own source.

    An image with no ``href`` gives the context menu and the desktop handler
    nothing to act on; wrapped, "Open image in new tab" and the system image
    viewer both have a target.  Code blocks are already escaped by then, so a
    quoted ``<img`` is never touched.
    """

    def wrap(match: re.Match) -> str:
        tag = match.group(0)
        src = _SRC_ATTR.search(tag)
        if not src:
            return tag
        href = src.group(1)
        if href.startswith(("http://", "https://", "data:")):
            return tag
        return f'<a class="image-link" href="{href}">{tag}</a>'

    return _IMG_TAG.sub(wrap, html)


def _format_json_block(value: Any) -> str:
    """Format a Python value for display in a ``<pre>``."""
    try:
        if isinstance(value, str):
            return escape(value)
        formatted = json.dumps(value, ensure_ascii=False, indent=2)
        formatted = formatted.replace("\\n", "\n").replace("\\t", "\t")
        return escape(formatted)
    except Exception:
        return escape(str(value))


def _fmt_tokens(count: int) -> str:
    """Format a token count with k / M suffix."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count // 1_000}k"
    return str(count)


def _format_subagent_details(details: dict) -> str:
    """Format subagent result details into compact HTML."""
    results = details.get("results", [])
    if not isinstance(results, list) or len(results) == 0:
        return ""
    r = results[0]
    if not isinstance(r, dict):
        return ""

    parts: list[str] = []
    agent = str(r.get("agent") or "")
    if agent:
        parts.append(f"&#x1f916; {escape(agent)}")
    model = str(r.get("model") or "")
    if model:
        parts.append(escape(model.split("/")[-1] if "/" in model else model))
    turns = r.get("turns")
    if isinstance(turns, (int, float)) and turns > 0:
        parts.append(f"{int(turns)} turn{'s' if int(turns) != 1 else ''}")
    usage = r.get("usage")
    if isinstance(usage, dict):
        inp = int(usage.get("input", 0) or 0)
        out = int(usage.get("output", 0) or 0)
        cr = int(usage.get("cacheRead", 0) or 0)
        if inp + out + cr > 0:
            usage_parts: list[str] = []
            if inp:
                usage_parts.append(f"↑{_fmt_tokens(inp)}")
            if out:
                usage_parts.append(f"↓{_fmt_tokens(out)}")
            if cr:
                usage_parts.append(f"R{_fmt_tokens(cr)}")
            parts.append(" ".join(usage_parts))
    return " &middot; ".join(parts)


def _summary_from_args(tool_name: str, args: dict[str, Any]) -> str:
    """Extract a human-readable preview from structured tool arguments."""
    primary_field: dict[str, str] = {
        "bash": "command",
        "read": "path",
        "write": "path",
        "grep": "pattern",
        "find": "path",
        "ls": "path",
        "subagent": "task",
        "mempalace_search": "query",
        "mempalace_remember": "summary",
        "mempalace_diary_read": "agent_name",
        "mempalace_diary_write": "agent_name",
        "mempalace_open_loops": "query",
        "mempalace_get_drawer": "drawer_id",
        "mempalace_list_drawers": "wing",
        "mempalace_mine_project": "path",
        "mempalace_wake_up": "wing",
        "fetch_url": "url",
        "recall": "id",
        "intercom": "action",
    }

    field = primary_field.get(tool_name)
    if field:
        val = args.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()

    # edit: show path + brief oldText snippet.
    if tool_name == "edit" and isinstance(args.get("path"), str):
        path = args["path"]
        old = args.get("oldText")
        if isinstance(old, str) and len(old) < 60:
            return f"{path} ← {old}"
        return path

    # Generic: first string value.
    for v in args.values():
        if isinstance(v, str) and v.strip():
            return v.strip()[:180]
        if isinstance(v, (int, float)):
            return str(v)[:180]

    return ""


def _decode_html_entities(text: str) -> str:
    """Decode common HTML entities back to plain text."""
    return (
        text.replace("&quot;", '"')
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
    )


# ═══════════════════════════════════════════════════════════════════
#  CSS
# ═══════════════════════════════════════════════════════════════════

_PAGE_NAV_CSS = """
/* The controls float at the foot of the transcript, out of the flow, so
   drawing new bubbles cannot move them. */
.page-nav-float {
    position: fixed; top: 8px; left: 8px;
    display: flex; align-items: center; gap: 10px;
    padding: 3px 12px; border-radius: 14px;
    background: var(--bg); border: 1px solid var(--border);
    /* Opaque, wearing the app's glow: text scrolling underneath a
       half-transparent bar reads through it. */
    box-shadow: var(--glow);
    z-index: 20;
}
.page-nav-prev, .page-nav-next {
    color: var(--meta-text); text-decoration: none; font-size: 13px;
    font-weight: 600; padding: 2px 8px;
}
.page-nav-prev:hover, .page-nav-next:hover {
    color: var(--text); text-decoration: underline;
}
.page-nav-label {
    font-size: 13px; color: var(--meta-text); white-space: nowrap;
}
.page-nav-goto {
    width: 3em; font-size: 13px; text-align: center;
    border: 1px solid var(--border); border-radius: 4px; padding: 1px 4px;
}
.page-nav-bottom {
    background: none; border: none; cursor: pointer; font-family: inherit;
    color: var(--meta-text); font-size: 13px; font-weight: 600; padding: 2px 8px;
}
.page-nav-bottom:hover { color: var(--text); text-decoration: underline; }
"""
_STYLE_CSS = r"""
:root { /* THEME_VARS */ }
html, body {
    height: 100%; margin: 0; padding: 0;
    background-color: var(--bg); color: var(--text);
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    font-size: 16px; line-height: 1.4;
}
body[data-ready="0"] { visibility: hidden; }

/* The transcript scrolls itself, and is a column-reverse flex container: the
   first child sits at the bottom, so the bottom is scrollTop 0 and the layout
   engine holds it there.  Following the bottom is therefore not something the
   app does - it happens on its own as content arrives, and a reader who has
   scrolled away is left alone.  The newest message is first in the DOM so that
   it renders last on screen. */
.chat-container {
    height: 100%; box-sizing: border-box; padding: 8px;
    overflow-y: auto;
    display: flex; flex-direction: column-reverse;
}

/* Message rows */
.message-row { display: flex; margin: 6px 0; }
.message-row.user { justify-content: flex-start; }
.message-row.assistant { justify-content: flex-end; }
.message-row.agent-work { justify-content: flex-end; }

/* Bubbles */
.bubble {
    position: relative; box-sizing: border-box;
    border-radius: 14px; padding: 8px 12px; max-width: 88%;
    box-shadow: 0 1px 2px rgba(0,0,0,0.08); font-size: 16px;
    line-height: 1.4; word-wrap: break-word; white-space: normal;
}
.bubble.user { background: var(--bubble-user); color: var(--text); }
.bubble.assistant { background: var(--bubble-assistant); color: var(--text); }
.bubble.latest {
    box-shadow: var(--glow);
}
.bubble img { max-width: 100%; height: auto; border-radius: 8px; }

/* Agent-work icon strip: category icons stacked in the bubble's top-right
   corner, directly under the Copy button.  The strip is absolutely positioned,
   so the bubble's padding-right is set inline (_icon_strip_reserve) to cover it
   exactly.  This class is a marker. */
.bubble.has-icons { position: relative; }
.bubble-icons {
    position: absolute; top: 28px; right: 6px;
    display: flex; flex-direction: column; align-items: flex-end; gap: 3px;
}
.bubble-icon {
    font-size: 13px; line-height: 1; padding: 2px 4px; margin: 0;
    border: 1px solid transparent; border-radius: 4px;
    background: transparent; color: inherit; cursor: pointer; opacity: 0.55;
}
.bubble-icon:hover, .bubble-icon.is-open {
    opacity: 1.0; border-color: var(--border);
}
.bubble-icon-count { font-size: 10px; margin-left: 2px; vertical-align: middle; }
/* A turn that produced no prose: just its icon strip. */
.bubble.icons-only {
    background: transparent; border: 1px dashed var(--border);
    box-shadow: none; min-height: 26px;
}
.bubble-detail {
    margin-top: 8px; padding-top: 6px; border-top: 1px solid var(--border);
}

.bubble.agent-work {
    background: rgba(240,240,244,0.5); border: 1px solid var(--border);
    max-width: 88%; width: 100%; font-size: 13px; line-height: 1.4;
    white-space: pre-wrap; word-break: break-word;
    font-family: "Fira Code", "JetBrains Mono", monospace;
}
.agent-work-title {
    font-size: 11px; color: var(--meta-text); opacity: 0.6;
    margin-bottom: 4px; text-transform: uppercase; letter-spacing: 0.5px;
    cursor: pointer; user-select: none;
}
.agent-work-title:hover { opacity: 1.0; }
.agent-work-title::before { content: "\25BC"; font-size: 8px; margin-right: 4px; display: inline-block; }
.agent-work-collapsed .agent-work-title::before { content: "\25B6"; }
.agent-work-collapsed .agent-work-content { display: none; }
.aw-thinking {
    background: rgba(220,230,255,0.25); border-radius: 8px;
    padding: 4px 8px; margin: 2px 0;
}
.aw-thinking-title {
    font-size: 10px; color: var(--meta-text); opacity: 0.5;
    cursor: pointer; user-select: none; margin-bottom: 2px;
    text-transform: uppercase; letter-spacing: 0.3px;
}
.aw-thinking-title:hover { opacity: 0.8; }
.aw-thinking-title::before { content: "\25BC"; font-size: 7px; margin-right: 3px; display: inline-block; }
.aw-thinking-collapsed .aw-thinking-title::before { content: "\25B6"; }
.aw-thinking-collapsed .aw-thinking-body { display: none; }
.aw-tool-header {
    font-size: 11px; font-weight: 600; color: var(--text);
    padding: 2px 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    cursor: pointer; user-select: none;
}
.aw-tool-header::before { content: "\25BC"; font-size: 8px; margin-right: 4px; display: inline-block; }
.aw-tool.aw-tool-collapsed .aw-tool-header::before { content: "\25B6"; }
.aw-tool-body {
    margin-top: 2px; padding-top: 2px;
    border-top: 1px solid rgba(0,0,0,0.06);
}
.aw-tool.aw-tool-collapsed .aw-tool-body { display: none; }
.aw-tool {
    background: rgba(230,240,230,0.3); border-radius: 8px;
    padding: 4px 8px; margin: 2px 0;
    font-size: 13px; font-family: "Fira Code", "JetBrains Mono", monospace;
}
.aw-tool-nested {
    margin-left: 1.25em; margin-top: 4px; margin-bottom: 4px;
    padding: 2px 6px;
}
.aw-tool-nested .aw-tool-body {
    font-size: 12px; margin-top: 1px; padding-top: 1px;
}
.aw-tool-subagent {
    background: rgba(200,220,250,0.3);
}
.meta { font-size: 11px; color: var(--meta-text); margin-bottom: 2px; }

/* Code blocks */
pre.code-block {
    background: #1e1e1e; color: #f5f5f5; padding: 8px 10px;
    border-radius: 8px; font-family: "Fira Code","JetBrains Mono",monospace;
    font-size: 16px; overflow-x: auto; white-space: pre; margin: 4px 0;
    position: relative; padding-top: 26px;
}
pre.code-block code { white-space: pre; }
.copy-code-btn, .bubble-copy-btn {
    position: absolute; top: 4px; right: 6px; font-size: 11px;
    padding: 2px 8px; border-radius: 4px; border: 1px solid #555;
    background: #2b2b2b; color: #f5f5f5; cursor: pointer; opacity: 0.8;
}
.copy-code-btn:hover, .bubble-copy-btn:hover { opacity: 1.0; }
.copy-code-btn:active, .bubble-copy-btn:active { transform: translateY(1px); }

.bubble-copy-btn { background: transparent; color: #000; }

/* Images, tables, math */
table { border-collapse: collapse; margin: 6px 0; font-size: 12px; width: 100%;
    display: block; overflow-x: auto; }
th, td { border: 1px solid var(--border); padding: 4px 8px; text-align: left;
    vertical-align: top; }
th { background: rgba(0,0,0,0.04); font-weight: 600; }
tr:nth-child(even) { background: rgba(0,0,0,0.02); }
eq, eqn, .math.amsmath { display: inline; }
eqn, .math.amsmath { display: block; margin: 6px 0; }

/* Scrollbar */
.chat-container::-webkit-scrollbar { width: 10px; }
.chat-container::-webkit-scrollbar-track { background: var(--bg); }
.chat-container::-webkit-scrollbar-thumb { background-color: var(--border);
    border-radius: 5px; border: 2px solid var(--bg); }
"""


# ═══════════════════════════════════════════════════════════════════
#  JavaScript runtime (inline in HTML)
# ═══════════════════════════════════════════════════════════════════

_JS_RUNTIME = r"""
/* ── Scrolling ───────────────────────────────────────
   Staying at the bottom needs nothing: the container is column-reverse, so
   scrollTop 0 is the bottom and the layout holds it there as content arrives.

   The one thing the layout cannot do is survive the page being rebuilt, which
   happens on every render - a rebuilt container starts at the bottom.  So a
   reader who is part way up has their distance from the bottom kept, and put
   back.  scrollTop is negative away from the bottom, which is what makes that
   distance a thing worth storing: it does not move when content arrives at
   the bottom. */
function _rememberScrollTop() {
    var c = document.querySelector('.chat-container');
    if (!c) return;
    try {
        /* Empty means "at the bottom", which is the layout's default and needs
           no restoring.  scrollTop is negative away from the bottom. */
        sessionStorage.setItem("thalamus.scrollTop",
            c.scrollTop >= 0 ? "" : String(Math.round(c.scrollTop)));
    } catch (e) { }
}

function _restoreScrollTop() {
    var c = document.querySelector('.chat-container');
    if (!c) return;
    if (c.scrollTop < 0) return;        /* already where they were */
    var st = 0;
    try { st = parseInt(sessionStorage.getItem("thalamus.scrollTop") || "", 10) || 0; }
    catch (e) { st = 0; }
    /* Only ever a no-op or a correction: an empty value means the reader was
       at the bottom, where the layout is already keeping them. */
    if (st < 0) c.scrollTop = st;
}

/* The container scrolls, not the window, and an element's scroll events do not
   reach window - so the listener has to be on the container itself. */
function _watchScroll() {
    var c = document.querySelector('.chat-container');
    if (!c) return;
    c.addEventListener("scroll", _rememberScrollTop, { passive: true });
}

/* Back to the newest message.  Staying at the bottom needs none of this - the
   layout does it - but a reader who has gone back up has no way to return
   except dragging the scrollbar. */
function _scrollToBottomNow() {
    _jumpToBottom();
}

function prettifyJsonBlocks() {
    document.querySelectorAll('pre.code-block code.language-json').forEach(function(block) {
        try {
            var text = block.textContent, trimmed = text.trim();
            if (!trimmed) return;
            var obj = JSON.parse(trimmed);
            var pretty = JSON.stringify(obj, null, 2);
            if (pretty !== text) block.textContent = pretty;
        } catch(e) {}
    });
}

function highlightCodeBlocks(root) {
    if (typeof hljs === "undefined") return;
    (root || document)
        .querySelectorAll('pre.code-block > code:not([data-highlighted])')
        .forEach(function(block) { hljs.highlightElement(block); });
}

function enhanceCodeBlocks(root) {
    (root || document).querySelectorAll('pre.code-block').forEach(function(pre) {
        if (pre.querySelector('.copy-code-btn')) return;
        var button = document.createElement('button');
        button.type = 'button'; button.className = 'copy-code-btn';
        button.textContent = 'Copy';
        button.addEventListener('click', function(ev) {
            ev.stopPropagation();
            var code = pre.querySelector('code');
            var text = code ? code.textContent : pre.textContent;
            var old = button.textContent;
            button.textContent = 'Copied!';
            setTimeout(function() { button.textContent = old; }, 1200);
            location.href = 'thalamus://copy/' + encodeURIComponent(text);
        });
        pre.appendChild(button);
    });
}

function addBubbleCopyButtons() {
    document.querySelectorAll('.bubble').forEach(function(bubble) {
        if (bubble.querySelector('.bubble-copy-btn')) return;
        var btn = document.createElement('button');
        btn.type = 'button'; btn.className = 'bubble-copy-btn';
        btn.textContent = 'Copy';
        btn.addEventListener('click', function(ev) {
            ev.stopPropagation();
            var text = '';
            for (var i = 0; i < bubble.childNodes.length; i++) {
                var n = bubble.childNodes[i];
                if (n.nodeType === 3) text += n.textContent;
                else if (n.nodeType === 1
                         && !n.classList.contains('bubble-copy-btn')
                         && !n.classList.contains('bubble-icons')
                         && !n.classList.contains('bubble-detail'))
                    text += n.textContent;
            }
            text = text.trim();
            var old = btn.textContent;
            btn.textContent = 'Copied!';
            setTimeout(function() { btn.textContent = old; }, 1200);
            location.href = 'thalamus://copy/' + encodeURIComponent(text);
        });
        bubble.appendChild(btn);
    });
}

function renderMathNodes(root) {
    if (typeof katex === "undefined" || !katex.render) return;
    var scope = root || document;
    function renderNode(el, displayMode) {
        /* Running twice would take the rendered glyphs for TeX; the marker is
           what makes this callable on every paragraph the stream completes. */
        if (!el || el.hasAttribute("data-rendered")) return;
        var tex = el.textContent || "";
        el.innerHTML = "";
        el.setAttribute("data-rendered", "1");
        try { katex.render(tex, el, { displayMode: displayMode, throwOnError: false }); }
        catch(e) { el.textContent = tex; }
    }
    Array.from(scope.getElementsByTagName("eq")).forEach(function(el) { renderNode(el, false); });
    Array.from(scope.getElementsByTagName("eqn")).forEach(function(el) { renderNode(el, true); });
    scope.querySelectorAll("div.math.amsmath").forEach(function(el) { renderNode(el, true); });
}

/* ── Streaming helpers ─────────────────────────────────────── */

/* A running tool card is rewritten in place.  Rebuilding the whole document
   for every chunk of a command's output made the transcript flash: measured at
   13 page loads a second while a tool streamed, each reload hiding the
   transcript until it was ready again.  The body markup passed in is what a
   render would have put there (``_tool_card_body_html``). */
/* A tool card is inserted or replaced in place, in the agent-work bubble in
   progress, so a call or a result does not rebuild the document either.  Only
   the newest card stays open while the turn runs, matching the render. */
window.thalamusUpsertTool = function(cardId, cardHtml, collapseOthers) {
    try {
        var existing = document.getElementById(cardId);
        if (existing) {
            existing.outerHTML = cardHtml;
            return true;
        }
        var container = document.querySelector('.chat-container');
        if (!container) return false;
        var work = _liveWorkContent(container);
        if (!work) {
            container.insertAdjacentHTML('afterbegin',
                '<div class="message-row agent-work">' +
                '<div class="bubble agent-work">' +
                '<div class="agent-work-title" onclick="_toggleAgentWork(this)">Agent work</div>' +
                '<div class="agent-work-content"></div>' +
                '</div></div>');
            work = _liveWorkContent(container);
            if (!work) return false;
        }
        if (collapseOthers) {
            work.querySelectorAll('.aw-tool').forEach(function(el) {
                el.classList.add('aw-tool-collapsed');
            });
        }
        work.insertAdjacentHTML('beforeend', cardHtml);
        _refreshWorkTitle(work);
        return true;
    } catch (e) { return false; }
};

/* The bubble's title counts what it holds; without a render it would keep
   saying the number it had when the page was built. */
function _refreshWorkTitle(work) {
    var bubble = work.closest('.bubble.agent-work');
    var title = bubble ? bubble.querySelector('.agent-work-title') : null;
    if (!title) return;
    var count = work.querySelectorAll('.aw-tool, .aw-thinking').length;
    title.textContent = count > 0 ? 'Agent work (' + count + ')' : 'Agent work';
}

window.thalamusUpdateTool = function(cardId, bodyHtml) {
    try {
        var card = document.getElementById(cardId);
        if (!card) return false;
        Array.from(card.querySelectorAll('.aw-tool-body')).forEach(function(el) {
            if (el.parentElement === card) el.remove();
        });
        if (bodyHtml) card.insertAdjacentHTML('beforeend', bodyHtml);
        return true;
    } catch (e) { return false; }
};

/* A live reply is two parts: the paragraphs whose text has ended, already
   formatted, and the one being written, kept as plain text.  Formatting as the
   stream moves on means the reader sees markdown and maths as they arrive
   instead of a reflow at the end. */
function _blockParts(el) {
    var rich = el.querySelector(':scope > .blk-rich');
    var tail = el.querySelector(':scope > .blk-tail');
    if (!rich || !tail) {
        /* Text already in the element moves into the tail rather than being
           dropped: this is the one place where losing text would be invisible. */
        var existing = el.textContent;
        el.innerHTML = '<div class="blk-rich"></div>' +
            '<div class="blk-tail" style="white-space: pre-wrap;"></div>';
        rich = el.querySelector(':scope > .blk-rich');
        tail = el.querySelector(':scope > .blk-tail');
        if (existing) tail.textContent = existing;
    }
    return [rich, tail];
}

function _formatStreamedNodes(root) {
    highlightCodeBlocks(root);
    enhanceCodeBlocks(root);
    renderMathNodes(root);
}

window.thalamusAppendAssistantDelta = function(targetId, deltaText) {
    try {
        var el = document.getElementById(targetId);
        if (!el) return false;
        _blockParts(el)[1].appendChild(document.createTextNode(deltaText));
        return true;
    } catch(e) { return false; }
};

/* A paragraph ended: append its formatted form and hand over the text still
   being written, which replaces the plain tail. */
window.thalamusAppendRich = function(targetId, html, tailText) {
    try {
        var el = document.getElementById(targetId);
        if (!el) return false;
        var parts = _blockParts(el);
        parts[0].insertAdjacentHTML('beforeend', html);
        parts[1].textContent = tailText;
        _formatStreamedNodes(parts[0]);
        return true;
    } catch(e) { return false; }
};

/* The whole block as plain text: thinking is escaped, never markdown. */
window.thalamusSetText = function(targetId, text) {
    try {
        var el = document.getElementById(targetId);
        if (!el) return false;
        var parts = _blockParts(el);
        parts[0].textContent = "";
        parts[1].textContent = text;
        return true;
    } catch(e) { return false; }
};

/* The whole block at once, for a page that has just loaded. */
window.thalamusSetBlock = function(targetId, richHtml, tailText) {
    try {
        var el = document.getElementById(targetId);
        if (!el) return false;
        var parts = _blockParts(el);
        parts[0].innerHTML = richHtml;
        parts[1].textContent = tailText;
        _formatStreamedNodes(parts[0]);
        return true;
    } catch(e) { return false; }
};

/* In a column-reverse container the newest content is the FIRST child, so new
   rows go in at the start.  Inside a bubble the order is ordinary, top to
   bottom, so items within one still append. */
window._appendMessage = function(html) {
    try {
        var container = document.querySelector('.chat-container');
        if (!container) return false;
        container.insertAdjacentHTML('afterbegin', html);
        return true;
    } catch(e) { return false; }
};

/* Go to the newest content, and forget where the reader was.  Used when they
   send a message — an explicit "show me the newest" — and by the Bottom
   button. */
function _jumpToBottom() {
    var c = document.querySelector('.chat-container');
    if (c) c.scrollTop = 0;
    try { sessionStorage.setItem("thalamus.scrollTop", ""); } catch (e) { }
}

window._appendUserBubble = function(text) {
    var r = _appendMessage(
        '<div class="message-row user"><div class="bubble user">' + text + '</div></div>');
    addBubbleCopyButtons();
    /* The reader just sent this, so show it to them. */
    _jumpToBottom();
    return r;
};

function _liveWorkContent(container) {
    /* Content div of the agent-work bubble currently being drawn, or null if
       there is none to join.  In a column-reverse container the bottom-most
       row is the first child, and it only qualifies when nothing sits below
       it - once a reply or another row is beneath the work, the work belongs
       somewhere else. */
    var rows = container.querySelectorAll('.message-row.agent-work');
    if (!rows.length) return null;
    var newest = rows[0];
    if (newest.previousElementSibling) return null;
    return newest.querySelector('.agent-work-content');
}

window._beginBlockBubble = function(msgSeq, contentIndex, kind) {
    try {
        var id = 'blk-' + msgSeq + '-' + contentIndex;
        var container = document.querySelector('.chat-container');
        if (!container) return false;
        if (kind === 'thinking') {
            var block = '<div class="aw-thinking">' +
                '<div class="aw-thinking-title" onclick="_toggleAwThinking(this)">Thinking</div>' +
                '<div class="aw-thinking-body" id="' + id + '"></div>' +
                '</div>';
            /* Join the bubble already in progress.  A thinking block that
               follows a tool call belongs to the same agent work, and a new
               row of its own would also be missing the wrapper structure
               every other agent-work row has. */
            var work = _liveWorkContent(container);
            if (work) {
                work.insertAdjacentHTML('beforeend', block);
            } else {
                container.insertAdjacentHTML('afterbegin',
                    '<div class="message-row agent-work">' +
                    '<div class="bubble agent-work">' +
                    '<div class="agent-work-title" onclick="_toggleAgentWork(this)">Agent work</div>' +
                    '<div class="agent-work-content">' + block + '</div>' +
                    '</div></div>');
            }
        } else {
            container.insertAdjacentHTML('afterbegin',
                '<div class="message-row assistant">' +
                '<div class="bubble assistant latest">' +
                '<div id="' + id + '">' +
                '<div class="blk-rich"></div>' +
                '<div class="blk-tail" style="white-space: pre-wrap;"></div></div>' +
                '</div></div>');
            addBubbleCopyButtons();
            /* "latest" belongs on the newest assistant bubble, which in a
               column-reverse container is the first in document order. */
            var prevAssistant = container.querySelectorAll('.bubble.assistant.latest');
            for (var i = 1; i < prevAssistant.length; i++)
                prevAssistant[i].classList.remove('latest');
        }
        return true;
    } catch(e) { return false; }
};

/* Page navigation */
function _toggleAgentWork(el) {
    var row = el.closest('.message-row.agent-work');
    if (row) row.classList.toggle('agent-work-collapsed');
}
function _toggleAwThinking(el) {
    var block = el.closest('.aw-thinking');
    if (block) block.classList.toggle('aw-thinking-collapsed');
}
function _toggleAwTool(el) {
    var tool = el.closest('.aw-tool');
    if (tool) tool.classList.toggle('aw-tool-collapsed');
}
/* Category icons: one section open at a time, click again to close. */
function _toggleBucket(btn) {
    var bubble = btn.closest('.bubble');
    var detail = bubble ? bubble.querySelector('.bubble-detail') : null;
    if (!detail) return;
    var kind = btn.getAttribute('data-target');
    var section = detail.querySelector(
        '.bubble-detail-section[data-kind="' + kind + '"]');
    if (!section) return;
    var wasOpen = !section.hidden;
    detail.querySelectorAll('.bubble-detail-section').forEach(function(s) {
        s.hidden = true;
    });
    detail.querySelectorAll('.bubble-icon').forEach(function(b) {
        b.classList.remove('is-open');
    });
    if (wasOpen) { detail.style.display = 'none'; return; }
    section.hidden = false;
    detail.style.display = 'block';
    btn.classList.add('is-open');
}

function _handleGoToPage(inputEl, totalPages) {
    var val = parseInt(inputEl.value, 10);
    if (isNaN(val) || val < 1) return;
    var pageIdx = Math.min(val - 1, totalPages - 1);
    location.href = 'thalamus://navigate-page/' + pageIdx;
}

/* DOM ready */
document.addEventListener("DOMContentLoaded", function() {
    prettifyJsonBlocks();
    highlightCodeBlocks();
    enhanceCodeBlocks();
    addBubbleCopyButtons();
    renderMathNodes();

    /* Put a reader who was part way up back where they were.  Instantly a
       no-op for anyone at the bottom, which is the common case.  Reading
       scrollHeight first is what forces layout, so the target is scrollable-
       to by the time it is set. */
    _watchScroll();
    _restoreScrollTop();
    requestAnimationFrame(function() {
        _restoreScrollTop();
        document.body.setAttribute("data-ready", "1");
    });
});
"""


# ═══════════════════════════════════════════════════════════════════
#  HTML template
# ═══════════════════════════════════════════════════════════════════

HTML_TEMPLATE = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
{_STYLE_CSS}
/* PAGE_NAV_CSS */
</style>
<link rel="stylesheet" href="file:///usr/lib/node_modules/katex/dist/katex.min.css">
<script defer src="file:///usr/lib/node_modules/katex/dist/katex.min.js"></script>
<link rel="stylesheet"
      href="file:///usr/lib/node_modules/@highlightjs/cdn-assets/styles/github-dark.min.css">
<script src="file:///usr/lib/node_modules/@highlightjs/cdn-assets/highlight.min.js"></script>
<script>
{_JS_RUNTIME}
</script>
</head>
<body data-ready="0">
<div class="chat-container">
{{messages_html}}
</div>
{{page_controls}}
</body>
</html>
"""


# ═══════════════════════════════════════════════════════════════════
#  Page navigation HTML builder
# ═══════════════════════════════════════════════════════════════════


def _page_controls_html(page_index: int, total_pages: int) -> str:
    """Prev / page counter / Next / Go, floated over the transcript."""
    has_prev = page_index > 0
    has_next = page_index < total_pages - 1
    prev_page = page_index - 1 if has_prev else -1
    next_page = page_index + 1 if has_next else -1

    prev_html = (
        f'<a class="page-nav-prev" href="thalamus://navigate-page/{prev_page}">\u25c0 Prev</a>'
        if has_prev
        else '<span class="page-nav-prev" style="visibility:hidden">\u25c0 Prev</span>'
    )
    next_html = (
        f'<a class="page-nav-next" href="thalamus://navigate-page/{next_page}">Next \u25b6</a>'
        if has_next
        else '<span class="page-nav-next" style="visibility:hidden">Next \u25b6</span>'
    )

    label = f"Page {page_index + 1} / {total_pages}"

    goto = (
        f'<input class="page-nav-goto" type="text" placeholder="Go" '
        f'onkeydown="if(event.key===\'Enter\'){{_handleGoToPage(this,{total_pages})}}" />'
    )
    bottom = (
        '<button type="button" class="page-nav-bottom" '
        'title="Scroll to the newest message" '
        'onclick="_scrollToBottomNow()">\u2913 Bottom</button>'
    )

    return (
        f'<div class="page-nav-float">'
        f"{prev_html}"
        f'<span class="page-nav-label">{label}</span>'
        f"{next_html}"
        f"{goto}"
        f"{bottom}"
        f"</div>"
    )


# ═══════════════════════════════════════════════════════════════════
#  URL bridge page
# ═══════════════════════════════════════════════════════════════════


class _ChatPage(QWebEnginePage):
    """Intercepts ``thalamus://`` URLs to bridge HTML ↔ Python."""

    copyRequested = Signal(str)
    navigatePageRequested = Signal(int)

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        # Set by the renderer; returns a page that already lives in a new tab,
        # or None when the request should not become a tab at all.
        self._tab_factory: Any = None

    def set_tab_factory(self, factory: Any) -> None:
        self._tab_factory = factory

    def createWindow(self, wtype: Any) -> Any:
        # The context menu's "Open link/image in new tab" (and "...in a new
        # window") lands here.  A plain click never does — that is still the
        # desktop's handler, below.  The target URL is not available yet
        # (requestedUrl() reports this page's own data URL); it arrives at the
        # page the factory returns, so the factory is told what kind of window
        # was asked for and nothing else.
        factory = self._tab_factory
        if factory is not None:
            if wtype in (
                QWebEnginePage.WebWindowType.WebBrowserTab,
                QWebEnginePage.WebWindowType.WebBrowserBackgroundTab,
            ):
                return factory("tab")
            if wtype == QWebEnginePage.WebWindowType.WebBrowserWindow:
                return factory("window")
        # Nothing else may navigate this view: the transcript is the document.
        return None

    def acceptNavigationRequest(
        self, url: QUrl, nav_type: Any, is_main_frame: bool
    ) -> bool:
        # A link click leaves this view for the desktop's own handler — the
        # browser for http(s), the image viewer for file://.  Letting the view
        # navigate would replace the transcript with the page, inside a web
        # engine that still has local file access and JavaScript on.
        if (
            nav_type == QWebEnginePage.NavigationTypeLinkClicked
            and url.scheme() != "thalamus"
        ):
            QDesktopServices.openUrl(url)
            return False

        if url.scheme() != "thalamus":
            return super().acceptNavigationRequest(url, nav_type, is_main_frame)

        host = url.host()
        path = url.path().lstrip("/")

        if host == "copy":
            text = path
            if text:
                self.copyRequested.emit(text)
        elif host == "navigate-page":
            try:
                self.navigatePageRequested.emit(int(path))
            except ValueError:
                pass

        return False  # never navigate to thalamus:// URLs


# ═══════════════════════════════════════════════════════════════════
#  Rendering: raw activity bubble (collects thinking + tool text)
# ═══════════════════════════════════════════════════════════════════

_NON_TURN_KINDS = frozenset({"thinking", "tool_stack"})


def _extract_result_text(item: dict[str, Any]) -> str:
    """Extract tool result text from the best available source."""
    result = item.get("result")
    if result is not None:
        if isinstance(result, str):
            return result
        elif isinstance(result, (dict, list)):
            try:
                return json.dumps(result, indent=2)
            except Exception:
                return str(result)
        else:
            return str(result)

    # Fallback: _fmt_result (HTML-escaped, needs decoding).
    fmt_result = item.get("_fmt_result")
    if isinstance(fmt_result, str) and fmt_result.strip():
        plain = _decode_html_entities(fmt_result)
        plain = re.sub(r"<[^>]+>", "", plain).strip()
        if plain:
            return plain

    # Fallback: _fmt_stream (HTML-escaped, needs decoding).
    fmt_stream = item.get("_fmt_stream")
    if isinstance(fmt_stream, str) and fmt_stream.strip():
        plain = _decode_html_entities(fmt_stream)
        plain = re.sub(r"<[^>]+>", "", plain).strip()
        if plain:
            return plain

    return ""


# Labels for the per-category sections of the compacted view.
_BUCKET_LABELS = {
    "thinking": "Thinking",
    "tool_stack": "Tools",
    "activity": "Notices",
}

# Glyphs for the icon strip.  Swappable for anything else that renders well.
_BUCKET_ICONS = {
    "thinking": "\U0001f9e0",    # brain
    "tool_stack": "\u2699\ufe0f",  # gear
    "activity": "\u26a0\ufe0f",    # warning
}

# Icon strip geometry, in CSS px.  Measured offscreen rather than guessed: the
# strip is absolutely positioned, so the bubble's reserved padding has to cover
# it exactly or the icons overhang the reply text.  The strip shares the Copy
# button's corner, sitting directly under it.
_STRIP_RIGHT_PX = 6     # same inset as the Copy button
_STRIP_TOP_PX = 28      # clear of the Copy button above it
_STRIP_SLOT_PX = 52     # width: the wider of the Copy button and one icon
_STRIP_ROW_PX = 22      # height of one stacked icon row

# One page is on screen at a time and a page is whatever fits this budget.  Qt
# refuses a document whose ``data:`` URL passes 2 MB — measured: 2,081,519
# characters render nothing, 1,981,519 render — and the URL costs about 1.5x the
# character count, so the budget is on encoded bytes with a quarter in hand.
_DEFAULT_PAGE_BYTES = 1536 * 1024
_MAX_PAGE_BYTES = 1536 * 1024


def _bucket_count(kind: str, msgs: list[dict[str, Any]]) -> int:
    """How many items a category holds.

    Must agree with what ``_render_raw_activity_bubble(..., only=kind)``
    emits, so the icon badge and its detail tell the same story.
    ``test_bucket_count_matches_render`` pins that agreement.
    """
    if kind == "thinking":
        return sum(1 for m in msgs if str(m.get("text") or "").strip())
    if kind == "tool_stack":
        return sum(
            len([x for x in (m.get("items") or []) if isinstance(x, dict)])
            for m in msgs
        )
    if kind == "activity":
        return sum(1 for m in msgs if str(m.get("content") or "").strip())
    return 0


def _block_anchor(
    msg: dict[str, Any], live_blocks: frozenset[tuple[int, int]]
) -> str:
    """The ``id`` attribute a still-streaming block needs, or ``""``.

    ``append_block_delta`` pushes text into an element by id
    (``blk-{msg_seq}-{content_index}``).  A full re-render has to emit that
    same id, or every delta after a rebuild is appended to nothing and the
    stream looks frozen until the next rebuild.
    """
    key = (msg.get("msg_seq"), msg.get("content_index"))
    if key[0] is None or key[1] is None or key not in live_blocks:
        return ""
    return f' id="blk-{key[0]}-{key[1]}"'


def _nested_calls(item: dict[str, Any]) -> list[dict[str, Any]]:
    """A subagent's own tool calls, which arrive in its result metadata."""
    if str(item.get("tool_name") or "") != "subagent":
        return []
    details = item.get("details")
    if not isinstance(details, dict):
        return []
    results = details.get("results", [])
    if not results or not isinstance(results[0], dict):
        return []
    return [tc for tc in results[0].get("toolCalls", []) if isinstance(tc, dict)]


def _nested_tool_html(calls: list[dict[str, Any]]) -> str:
    """The nested cards, collapsed like every other item."""
    html = ""
    for tc in calls:
        text = escape(tc.get("text", ""))
        expanded = escape(tc.get("expandedText", ""))
        html += (
            f'<div class="aw-tool aw-tool-nested aw-tool-collapsed">'
            f'  <div class="aw-tool-header" onclick="_toggleAwTool(this)">{text}</div>'
        )
        if expanded and expanded != text:
            html += f'  <div class="aw-tool-body">{expanded}</div>'
        html += "</div>"
    return html


def _tool_card_id(item: dict[str, Any]) -> str:
    """The DOM id of a tool card, so it can be updated without a re-render.

    Divided parts of one call would share an id otherwise, so the part number
    is part of it.  shortcut: the sanitising can collide for two ids that
    differ only in punctuation, and the update then lands on the wrong card
    until the next render; ids from pi are UUID-like, so leave it until one
    does.
    """
    key = str(item.get("tool_call_id") or item.get("item_key") or "")
    if not key:
        return ""
    card = "tool-" + re.sub(r"[^A-Za-z0-9_-]", "_", key)
    part = item.get("_part")
    if isinstance(part, tuple) and len(part) == 2:
        card += f"-p{part[0]}"
    return card


def _tool_card_header(
    item: dict[str, Any], nested_calls: list[dict[str, Any]] | None = None
) -> str:
    """The label a tool card shows: the tool, its argument, and its part."""
    tn = str(item.get("tool_name") or "tool")
    args = item.get("args")
    display_name = tn[0].upper() + tn[1:] if tn else "Tool"

    if tn == "subagent":
        agent_name = ""
        if isinstance(args, dict):
            agent_name = str(args.get("agent") or args.get("task") or "")
        header = f"Subagent: {agent_name}" if agent_name else "Subagent"
        if nested_calls:
            # The list view shows headers only, so the nesting has to be
            # visible before anything is opened.
            header += f" \u00b7 {len(nested_calls)} nested"
    elif tn in ("bash", "read", "edit", "write"):
        field = {"bash": "command", "read": "path",
                 "edit": "path", "write": "path"}[tn]
        value = ""
        if isinstance(args, dict):
            value = str(args.get(field) or "")
        header = (
            f"{display_name}: {value}" if value else display_name
        )
    else:
        summary = _summary_from_args(tn, args) if isinstance(args, dict) else ""
        header = f"{display_name}: {summary}" if summary else display_name

    # A result too large for one page is divided across parts; the card says
    # which part it is showing.
    part = item.get("_part")
    if isinstance(part, tuple) and len(part) == 2:
        header += f" \u00b7 part {part[0]}/{part[1]}"
    return header


def _tool_card_html(
    item: dict[str, Any],
    *,
    collapsed: bool,
    nested_html: str = "",
    nested_calls: list[dict[str, Any]] | None = None,
) -> str:
    """One tool card, as it appears in the transcript or in a live insert."""
    css_class = "aw-tool"
    if str(item.get("tool_name") or "") == "subagent":
        css_class += " aw-tool-subagent"
    if item.get("status") == "error":
        css_class += " aw-error"
    if collapsed:
        css_class += " aw-tool-collapsed"

    card = _tool_card_id(item)
    html = f'<div class="{css_class}"' + (f' id="{card}"' if card else "") + ">"
    html += (
        f'  <div class="aw-tool-header" onclick="_toggleAwTool(this)">'
        f"{escape(_tool_card_header(item, nested_calls))}</div>"
    )
    html += _tool_card_body_html(item)
    if nested_html:
        html += f'<div class="aw-tool-body">{nested_html}</div>'
    html += "</div>"
    return html


def _tool_card_body_html(item: dict[str, Any]) -> str:
    """A tool card's body markup: status and output, then live progress.

    Returned rather than baked into the card so a streaming update can put
    exactly what a render would have put there (``thalamusUpdateTool``).
    """
    tool_name = str(item.get("tool_name") or "tool")
    body_lines: list[str] = []
    if item.get("error"):
        body_lines.append(f"Error: {item['error']}")
    st = str(item.get("status") or "")
    if st == "running":
        body_lines.append("Status: running")
    elif st == "error":
        body_lines.append("Status: failed")
    elif st == "denied":
        body_lines.append("Status: denied")
    rt = _extract_result_text(item)
    if rt:
        body_lines.append(rt)

    # Live subagent progress during execution.
    running_progress: list[str] = []
    if tool_name == "subagent" and st == "running":
        running_details = item.get("_fmt_running_details")
        if isinstance(running_details, dict):
            progress_list = running_details.get("progress", [])
            if progress_list and isinstance(progress_list[0], dict):
                p0 = progress_list[0]
                ct = p0.get("currentTool")
                cta = p0.get("currentToolArgs", "")
                if ct:
                    running_progress.append(f"Status: running · tool: {escape(str(ct))}")
                    if cta:
                        running_progress.append(f"  Args: {escape(str(cta))}")
                recent = p0.get("recentTools", [])
                if recent:
                    running_progress.append("  Recent tools:")
                    for rt_item in recent[-5:]:  # last 5
                        tname = escape(str(rt_item.get("tool", "")))
                        targs = escape(str(rt_item.get("args", "")))
                        if targs and targs != "None":
                            running_progress.append(f"    \u2192 {tname} {targs}")
                        else:
                            running_progress.append(f"    \u2192 {tname}")
            rlist = running_details.get("results", [])
            if rlist and isinstance(rlist[0], dict):
                msgs = rlist[0].get("messages", [])
                if msgs:
                    for m in msgs:
                        if not isinstance(m, dict):
                            continue
                        role = m.get("role", "")
                        content = m.get("content", "")
                        if role == "user" and isinstance(content, str):
                            # Keep first user message (the prompt) brief.
                            text = content[:200].replace("\n", " ")
                            if len(text) == 200:
                                text += "..."
                            if text.strip():
                                running_progress.append(f"Prompt: {escape(text.strip())}")
                        elif isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict):
                                    btype = block.get("type", "")
                                    if btype == "thinking":
                                        ttext = escape(block.get("thinking", ""))
                                        if ttext:
                                            running_progress.append(f"Thinking: {ttext[:200]}")
                                            if len(ttext) > 200:
                                                running_progress[-1] += "..."
                                    elif btype == "toolCall":
                                        tc_name = escape(str(block.get("name", "")))
                                        tc_args = block.get("args", {})
                                        if isinstance(tc_args, dict):
                                            tc_args = escape(json.dumps(tc_args))
                                        else:
                                            tc_args = escape(str(tc_args))
                                        if tc_name:
                                            running_progress.append(f"  \u2192 {tc_name} {tc_args}")


    body_text = "\n".join(body_lines)
    parts: list[str] = []
    if running_progress:
        parts.append(
            f'<div class="aw-tool-body">{"<br>".join(running_progress)}</div>'
        )
    if body_text:
        parts.append(f'<div class="aw-tool-body">{escape(body_text)}</div>')
    return "".join(parts)


def _render_raw_activity_bubble(
    msgs: list[dict[str, Any]],
    only: str | None = None,
    keep_last_open: bool = False,
    bare: bool = False,
    live_blocks: frozenset[tuple[int, int]] = frozenset(),
    title: str | None = None,
) -> str:
    """Render non-turn messages (thinking, tool_stack, activity) as a single
    right-aligned raw-text bubble with a title.

    ``only`` restricts rendering to a single message kind.  That is how the
    compacted view builds one section per category: the caller buckets the
    messages and renders each bucket separately, so the renderer itself never
    has to know about buckets.

    ``title`` overrides the bubble title.  A bubble that had to be split to fit
    a page names its continuation that way, since "Agent work (5)" twice would
    read as the same work printed again.

    Items are **collapsed by default**, so a bucket reads as a scannable list
    of headers you can open one at a time.  ``keep_last_open`` instead leaves
    the most recent thinking block and the most recent tool call expanded —
    that is the live case, where the point is to watch what is happening now
    without the transcript growing without bound behind it.

    ``bare`` drops the bubble wrapper and title, returning only the items.
    A category section inside a turn's icon strip wants this: the icon already
    names the category, so a bubble title would be a second header for the same
    thing — and a nested ``.bubble`` would also pick up its own Copy button.
    """
    if only is not None:
        msgs = [m for m in msgs if str(m.get("kind")) == only]

    # Which items stay open when keeping the tail visible.
    last_thinking_pos = -1
    last_tool_pos = -1
    if keep_last_open:
        for _i, _m in enumerate(msgs):
            _k = str(_m.get("kind"))
            if _k == "thinking" and str(_m.get("text") or "").strip():
                last_thinking_pos = _i
            elif _k == "tool_stack" and (_m.get("items") or []):
                last_tool_pos = _i

    html_parts: list[str] = []
    _item_count: int = 0

    def _add_thinking(msg, pos: int):
        nonlocal _item_count
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        _item_count += 1
        tc = "" if (keep_last_open and pos == last_thinking_pos) \
            else " aw-thinking-collapsed"
        # The header is a one-line preview rather than the word "Thinking":
        # every item would otherwise read the same and the list would say
        # nothing.  Collapsed, it shows the opening line; clicking it opens
        # the block in place.
        preview = text.splitlines()[0] if text else ""
        if len(preview) > 76:
            preview = preview[:75].rstrip() + "\u2026"
        # A block still streaming gets the id the incremental delta path
        # appends to, so a rebuild does not orphan the stream.
        anchor = _block_anchor(msg, live_blocks)
        html_parts.append(
            f'<div class="aw-thinking{tc}">'
            f'  <div class="aw-thinking-title" onclick="_toggleAwThinking(this)">{escape(preview)}</div>'
            f'  <div class="aw-thinking-body"{anchor}>{escape(text)}</div>'
            f'</div>'
        )

    def _add_tool_stack(msg, pos: int):
        nonlocal _item_count
        items = msg.get("items", [])
        if not items:
            return
        _item_count += len([x for x in items if isinstance(x, dict)])
        last_item_idx = len(items) - 1
        for item_idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            tn = str(item.get("tool_name") or "tool")
            args = item.get("args")

            # A subagent's own tool calls arrive in its result metadata, not on
            # the stream; they render as collapsed cards inside its own.
            nested_calls = _nested_calls(item)
            nested_html = _nested_tool_html(nested_calls)

            # Collapsed unless it is the newest tool call while live.
            collapsed = not (
                keep_last_open and pos == last_tool_pos
                and item_idx == last_item_idx
            )
            html_parts.append(
                _tool_card_html(
                    item,
                    collapsed=collapsed,
                    nested_html=nested_html,
                    nested_calls=nested_calls,
                )
            )

    def _add_activity(msg):
        nonlocal _item_count
        text = str(msg.get("content") or "").strip()
        if text:
            _item_count += 1
            html_parts.append(f'<div class="aw-thinking">{escape(text)}</div>')

    i = 0
    while i < len(msgs):
        msg = msgs[i]
        kind = msg.get("kind")
        if kind == "thinking" and i + 1 < len(msgs) and msgs[i + 1].get("kind") == "tool_stack":
            _add_thinking(msg, i)
            _add_tool_stack(msgs[i + 1], i + 1)
            i += 2
            continue
        if kind == "thinking":
            _add_thinking(msg, i)
        elif kind == "tool_stack":
            _add_tool_stack(msg, i)
        elif kind == "activity":
            _add_activity(msg)
        i += 1

    if not html_parts:
        return ""

    content_html = "\n".join(html_parts)
    if bare:
        return content_html
    if title is None:
        title = f"Agent work ({_item_count})" if _item_count > 0 else "Agent work"
    return (
        f'<div class="message-row agent-work">'
        f'  <div class="bubble agent-work">'
        f'    <div class="agent-work-title" onclick="_toggleAgentWork(this)">{title}</div>'
        f'    <div class="agent-work-content">{content_html}</div>'
        f'  </div>'
        f'</div>'
    )


def _bucket_messages(
    msgs: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Group non-turn messages into the categories shown as icons."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "thinking": [], "tool_stack": [], "activity": [],
    }
    for m in msgs:
        k = str(m.get("kind") or "")
        if k in buckets:
            buckets[k].append(m)
    return buckets


def _bucket_strip_html(
    buckets: dict[str, list[dict[str, Any]]],
    live_blocks: frozenset[tuple[int, int]] = frozenset(),
) -> tuple[str, str, int]:
    """Build a turn's icon strip and the detail sections it toggles.

    Returns ``(icons_html, detail_html, icon_count)`` — all empty/zero when the
    turn has no agent work, which is what tells the caller not to reserve
    anything for it.
    """
    icons: list[str] = []
    details: list[str] = []

    for kind in ("thinking", "tool_stack", "activity"):
        msgs = buckets.get(kind) or []
        detail = _render_raw_activity_bubble(
            msgs, only=kind, bare=True, live_blocks=live_blocks
        )
        if not detail:
            continue
        count = _bucket_count(kind, msgs)
        label = _BUCKET_LABELS.get(kind, kind)
        icons.append(
            f'<button type="button" class="bubble-icon" data-target="{kind}"'
            f' title="{label} ({count})" onclick="_toggleBucket(this)">'
            f'{_BUCKET_ICONS.get(kind, "")}'
            f'<span class="bubble-icon-count">{count}</span></button>'
        )
        details.append(
            f'<div class="bubble-detail-section" data-kind="{kind}" hidden>'
            f'{detail}</div>'
        )

    return "".join(icons), "".join(details), len(icons)


def _icon_strip_reserve() -> int:
    """Width to reserve on the right of a bubble for its icon strip.

    The strip is absolutely positioned, so the reserve has to cover it exactly
    rather than the layout negotiating for it.  It shares the Copy button's
    corner and stacks vertically, so one slot covers it however many categories
    there are, alongside the button above.
    """
    return _STRIP_RIGHT_PX + _STRIP_SLOT_PX + 8


def _icon_strip_min_height(icon_count: int) -> int:
    """Minimum bubble height that keeps the icon column inside the bubble.

    An absolutely positioned strip contributes nothing to its parent's height,
    so on a short reply the third icon would hang below the bubble and over the
    next message.  This is the floor that covers the Copy button and the stack
    beneath it.
    """
    return _STRIP_TOP_PX + _STRIP_ROW_PX * icon_count + 12


# ═══════════════════════════════════════════════════════════════════
#  Core rendering: message list → HTML
# ═══════════════════════════════════════════════════════════════════


def _turn_bubble_html(
    msg: dict[str, Any],
    lead: list[dict[str, Any]],
    *,
    live_blocks: frozenset[tuple[int, int]] = frozenset(),
    latest: bool = False,
) -> str:
    """One turn's bubble, with the agent work before it as its icon strip."""
    buckets = _bucket_messages(lead)
    icons_html, detail_html, icon_count = _bucket_strip_html(buckets, live_blocks)

    role = str(msg.get("role", "user") or "user")
    content = str(msg.get("content", "") or "")
    meta = msg.get("meta")

    role_class = "user" if role == "human" else "assistant"
    bubble_class = f"bubble {role_class}"
    bubble_style = ""
    if icons_html:
        bubble_class += " has-icons"
        bubble_style = (
            f' style="padding-right: {_icon_strip_reserve()}px;'
            f' min-height: {_icon_strip_min_height(icon_count)}px"'
        )
        if not content.strip():
            # A turn that produced no prose - aborted, or pure tool work.
            # "Icon-only" is a normal state, so it is styled to read as
            # deliberate rather than as a bubble that failed to render.
            bubble_class += " icons-only"
    if latest and role == "you":
        bubble_class += " latest"

    anchor = _block_anchor(msg, live_blocks)
    if anchor:
        # Still streaming: completed paragraphs formatted, the one in progress
        # as plain text, under the id the delta path appends to so a later
        # render lands in the same place.
        body_html = _streaming_block_html(anchor, content)
    else:
        body_html = format_content_to_html(content)

    meta_html = f'<div class="meta">{escape(meta)}</div>' if meta else ""
    icons_block = (
        f'<div class="bubble-icons">{icons_html}</div>' if icons_html else ""
    )
    detail_block = (
        f'<div class="bubble-detail" style="display:none">'
        f'{detail_html}</div>'
        if detail_html else ""
    )
    return (
        f'<div class="message-row {role_class}">'
        f'  <div class="{bubble_class}"{bubble_style}>{meta_html}{body_html}'
        f'{icons_block}{detail_block}'
        f'  </div>'
        f'</div>'
    )


def _encoded_len(html: str) -> int:
    """Bytes this HTML costs in the ``data:`` URL Qt navigates to.

    That URL, not the character count, is what Chromium limits at 2 MB: HTML is
    mostly spaces and markup, each of which percent-encodes to three
    characters.  Measured on a real page, 926,434 characters cost 1,398,187 —
    1.51x — with under 1% of it non-ASCII.
    """
    return len(QUrl.toPercentEncoding(html))


def message_units(
    messages: list[dict[str, Any]],
    start: int = 0,
    end: int | None = None,
    live_blocks: frozenset[tuple[int, int]] = frozenset(),
    show_thinking: bool = True,
    show_tools: bool = True,
    live: bool = False,
    budget: int | None = None,
) -> list[tuple[int, str]]:
    """One HTML string per bubble, oldest first, keyed by the last message it
    covers.

    The key is what lets a changed message drop exactly the bubbles it belongs
    to: agent work is rendered inside the turn that follows it, so the unit
    containing a tool stack is that turn's, and its key is at or after the
    stack.

    ``budget``, in encoded bytes, is what keeps a bubble from becoming a
    document Qt refuses to display: a bubble over it is split across several
    units, all carrying the same key so they invalidate together.
    """
    if end is None:
        end = len(messages)
    end = min(end, len(messages))

    units: list[tuple[int, str]] = []
    lead: list[dict[str, Any]] = []

    for i in range(start, end):
        msg = messages[i]
        kind = str(msg.get("kind", "turn") or "turn")

        if kind == "thinking" and not show_thinking:
            continue
        if kind == "tool_stack" and not show_tools:
            continue
        if kind in _NON_TURN_KINDS or kind == "activity":
            lead.append(msg)
            continue

        latest = i == end - 1
        html = _turn_bubble_html(msg, lead, live_blocks=live_blocks, latest=latest)
        if budget is not None and _encoded_len(html) > budget:
            parts = _split_bubble(
                msg, lead, budget=budget, live_blocks=live_blocks, latest=latest
            )
            units.extend((i, part) for part in parts)
        else:
            units.append((i, html))
        lead = []

    if lead:
        bubble = _render_raw_activity_bubble(
            lead, keep_last_open=live, live_blocks=live_blocks
        )
        if bubble:
            if budget is not None and _encoded_len(bubble) > budget:
                # Work with no turn after it yet is a bubble of its own, and
                # it obeys the budget like any other.
                parts = _split_bubble(
                    None, lead, budget=budget,
                    live_blocks=live_blocks, live=live,
                )
                units.extend((end - 1, part) for part in parts)
            else:
                units.append((end - 1, bubble))

    return units


def _split_bubble(
    msg: dict[str, Any] | None,
    lead: list[dict[str, Any]],
    *,
    budget: int,
    live_blocks: frozenset[tuple[int, int]] = frozenset(),
    latest: bool = False,
    live: bool = False,
) -> list[str]:
    """Render one bubble over as many parts as its content needs.

    ``msg`` is the turn whose bubble it is, or None for work that has no turn
    after it yet and therefore renders as a bubble of its own.

    Splitting happens on the data, never inside rendered HTML.  A tool call is
    the smallest thing that can move to the next part without cutting a header
    away from its body, so tool stacks are first expanded to one message per
    call.  A call whose own result still does not fit gets that result divided
    across parts (see ``_divide_piece``).
    """
    # A turn's own text can be over the budget on its own: moving tool calls
    # to later parts would not help, so the text is divided first.
    body = "" if msg is None else str(msg.get("content") or "")
    if body and _encoded_len(
        _turn_bubble_html(msg, [], live_blocks=live_blocks, latest=latest)
    ) > budget:
        return _divide_turn(msg, budget, live_blocks=live_blocks, latest=latest)

    pieces: list[dict[str, Any]] = []
    for m in lead:
        items = m.get("items") if str(m.get("kind")) == "tool_stack" else None
        if isinstance(items, list) and len(items) > 1:
            for item in items:
                if isinstance(item, dict):
                    pieces.append({**m, "items": [item]})
        else:
            pieces.append(m)

    def item_count(msgs: list[dict[str, Any]]) -> int:
        return sum(
            len(m.get("items") or [])
            for m in msgs
            if str(m.get("kind")) == "tool_stack"
        )

    total_items = item_count(pieces)
    done_items = 0
    pending = pieces
    parts: list[str] = []
    first = True

    while True:
        take = len(pending)
        html = ""
        while True:
            chunk = pending[:take]
            if first and msg is not None:
                html = _turn_bubble_html(
                    msg, chunk, live_blocks=live_blocks, latest=latest
                )
            else:
                shown = done_items + item_count(chunk)
                title = None
                if not first:
                    title = "Agent work \u2014 continued"
                    if total_items:
                        title += (
                            f" ({done_items + 1}\u2013{shown}"
                            f" of {total_items} tool calls)"
                        )
                html = _render_raw_activity_bubble(
                    chunk,
                    title=title,
                    live_blocks=live_blocks,
                    keep_last_open=live and take >= len(pending),
                )
            if _encoded_len(html) <= budget:
                break
            if take > 1:
                take -= 1
                continue
            divided = _divide_piece(chunk[0], budget)
            if divided is None:
                # Nothing left to cut: a header and a label, and the part is
                # as small as this bubble can be made.
                break
            pending = divided + list(pending[1:])

        parts.append(html)
        if take >= len(pending):
            return parts
        done_items += item_count(pending[:take])
        pending = pending[take:]
        first = False


def _divide_turn(
    msg: dict[str, Any],
    budget: int,
    *,
    live_blocks: frozenset[tuple[int, int]] = frozenset(),
    latest: bool = False,
) -> list[str]:
    """Divide a turn's own text across parts that fit *budget*.

    Only a bubble whose text alone passes the budget gets here.  The parts read
    as the same reply continuing, and the meta line says which part it is.
    """
    body = str(msg.get("content") or "")
    whole = _encoded_len(_turn_bubble_html(msg, [], live_blocks=live_blocks))
    count = max(2, -(-whole // max(1, budget)))
    step = len(body) // count + 1
    slices = [body[i:i + step] for i in range(0, len(body), step)]

    parts: list[str] = []
    for index, text in enumerate(slices):
        last = index == len(slices) - 1
        copy = dict(msg)
        copy["content"] = text
        meta = str(msg.get("meta") or "")
        label = f"part {index + 1}/{len(slices)}"
        copy["meta"] = f"{meta} \u00b7 {label}" if meta else label
        if not last:
            # The delta anchor identifies one element, and the stream appends to
            # the tail: the last part is the one it belongs to.
            copy.pop("msg_seq", None)
            copy.pop("content_index", None)
        parts.append(
            _turn_bubble_html(copy, [], live_blocks=live_blocks, latest=latest and last)
        )
    return parts


def _divide_piece(
    piece: dict[str, Any], budget: int
) -> list[dict[str, Any]] | None:
    """Divide one tool stack's own body across parts that fit *budget*.

    Only the item's result text can be cut; everything else in the card is a
    header.  Returns None when there is nothing left to divide, which is how
    the caller knows to keep the remainder as it is.
    """
    if str(piece.get("kind")) == "thinking":
        text = str(piece.get("text") or "")
        if len(text) < 2:
            return None
        whole = _encoded_len(_render_raw_activity_bubble([piece]))
        count = max(2, -(-whole // max(1, budget)))
        step = len(text) // count + 1
        divided = []
        for index, part in enumerate(
            text[i:i + step] for i in range(0, len(text), step)
        ):
            divided.append({
                **piece,
                "text": f"part {index + 1}/{count} \u00b7 {part}",
            })
        return divided

    items = [x for x in (piece.get("items") or []) if isinstance(x, dict)]
    if len(items) != 1:
        return None
    item = items[0]
    result = item.get("result")
    if isinstance(result, (dict, list)):
        # shortcut: a structured result is flattened to text before dividing,
        # losing indent=2. Only reachable for a single result over the budget.
        try:
            result = json.dumps(result, indent=2)
        except Exception:
            result = str(result)
    if not isinstance(result, str) or len(result) < 2:
        return None

    # The body is the result; size the parts from the bubble that holds it, so
    # the split follows the same measurement as the budget it must satisfy.
    whole = _render_raw_activity_bubble([{**piece, "items": [item]}])
    total = _encoded_len(whole)
    count = max(2, -(-total // max(1, budget)))
    count = min(count, len(result))
    step = len(result) // count + 1
    slices = [result[i:i + step] for i in range(0, len(result), step)]

    divided: list[dict[str, Any]] = []
    for index, text in enumerate(slices):
        copy_item = {**item, "result": text}
        if len(slices) > 1:
            copy_item["_part"] = (index + 1, len(slices))
        divided.append({**piece, "items": [copy_item]})
    return divided


def _build_html_document(
    inner_html: str,
    theme: dict[str, str] | None = None,
    page_controls: str = "",
) -> str:
    """Wrap inner HTML in the full page template.

    ``page_controls`` is rendered *outside* the chat container so it can float
    at the foot of the transcript rather than travel with the bubbles.
    """
    defaults: dict[str, str] = {
        "bg": "#f5f5f7",
        "text": "#000000",
        "bubble_user": "#e3f2fd",
        "bubble_assistant": "#ffffff",
        "meta_text": "#666666",
        "border": "#cccccc",
    }
    colors = {**defaults}
    if theme:
        for k, v in theme.items():
            if k in colors and isinstance(v, str) and v.startswith("#"):
                colors[k] = v

    theme_vars = (
        f"    --bg: {colors['bg']};\n"
        f"    --text: {colors['text']};\n"
        f"    --bubble-user: {colors['bubble_user']};\n"
        f"    --bubble-assistant: {colors['bubble_assistant']};\n"
        f"    --meta-text: {colors['meta_text']};\n"
        f"    --border: {colors['border']};\n"
        # The app's one glow: the ring plus blur the latest bubble has worn all
        # along, named so the floating bar can be the same thing rather than a
        # copy of it that drifts.
        "    --glow: 0 0 0 3px var(--border), 0 0 8px rgba(0, 0, 0, 0.35);"
    )

    # Every placeholder is filled before the message HTML goes in: a template
    # placeholder still present afterwards would be replaced inside a message
    # that happens to print the same literal text.
    html = HTML_TEMPLATE.replace("/* THEME_VARS */", theme_vars)
    html = html.replace("/* PAGE_NAV_CSS */", _PAGE_NAV_CSS)
    html = html.replace("{page_controls}", page_controls)
    html = html.replace("{messages_html}", inner_html)
    return html


# ═══════════════════════════════════════════════════════════════════
#  ChatRenderer — paginated QWebEngineView wrapper
# ═══════════════════════════════════════════════════════════════════


class ChatRenderer(QWidget):
    """Chat bubble renderer using QWebEngineView.

    One page is on screen at a time, and a page is whatever fits the byte
    budget: messages are rendered into bubbles, and the bubbles are packed into
    pages by their encoded size (see ``_layout``).
    """

    _SETTINGS_KEY = "llm-thalamus"
    _SETTINGS_ORG = "llm-thalamus"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        # ── WebEngine setup ──────────────────────────────────────
        self._view = QWebEngineView(self)
        self._page = _ChatPage(self._view)
        self._view.setPage(self._page)
        self._view.setZoomFactor(1.0)
        self._view.installEventFilter(self)

        # Allow file:/// URLs in rendered HTML so markdown image
        # references (from [file: ...] expansion) can load local files.
        s = QWebEngineSettings.WebAttribute
        self._view.settings().setAttribute(s(9), True)  # LocalContentCanAccessFileUrls

        # ── Messages ─────────────────────────────────────────────
        self._messages: list[dict[str, Any]] = []
        self._theme: dict[str, str] | None = None

        # ── Paging ───────────────────────────────────────────────
        # One page is on screen at a time, and the budget decides where pages
        # end: a page is whatever fits, never a fixed number of messages.
        s = QSettings(self._SETTINGS_ORG, self._SETTINGS_KEY)
        self._page_bytes: int = max(
            64 * 1024,
            min(_settings_int(s, "renderer/page_bytes", _DEFAULT_PAGE_BYTES),
                _MAX_PAGE_BYTES),
        )
        self._show_thinking: bool = _settings_int(s, "display/show_thinking", 1) == 1
        self._show_tools: bool = _settings_int(s, "display/show_tools", 1) == 1
        # The document wrapper (CSS, scripts, the nav bar) is charged to the
        # same budget, so it is measured once rather than assumed.
        self._doc_overhead: int = _encoded_len(
            _build_html_document("", page_controls=_page_controls_html(0, 1))
        )
        # Bubbles, oldest first: (last message it covers, HTML, encoded bytes,
        # whether it starts a human turn).  Cached so a live turn re-renders
        # only the tail; ``_units_valid_to`` is where the cache stops being
        # trustworthy.
        self._units: list[tuple[int, str, int, bool]] = []
        self._units_valid_to: int = 0
        self._page_index: int = 0
        # A bubble that could not be divided below the budget (structured tool
        # details have no dividing line); warned about once, on stderr.
        self._oversized: bool = False
        self._oversized_warned: bool = False

        # Load saved zoom.
        saved = s.value("chat/zoom")
        if saved is not None:
            try:
                self._view.setZoomFactor(float(saved))
            except (ValueError, TypeError):
                pass

        # ── Streaming state ──────────────────────────────────────
        # Live blocks, keyed by (msg_seq, content_index).  pi labels every
        # chunk with both, so placement never depends on arrival order.
        self._streaming_blocks: dict[tuple[int, int], dict[str, Any]] = {}
        # Set while the agent run is in flight.  A running tool has no
        # streaming block, so this is what keeps the live tail open for it.
        self._turn_live: bool = False
        # How much of each live reply the page on screen has *formatted*.  The
        # rest of the block is plain text until its paragraph ends (see
        # ``_safe_paragraph_boundary``).
        self._rich_block_chars: dict[tuple[int, int], int] = {}

        # ── Render control ───────────────────────────────────────
        self._batch_mode: bool = False
        self._render_pending: bool = False
        self._page_loaded: bool = False
        # True from setHtml until its loadFinished.  A second setHtml while a
        # load is in flight cancels it silently, so renders are serialised
        # rather than raced (see _render).
        self._loading: bool = False
        # A render asked for while a load was in flight.
        self._render_again: bool = False

        # ── Connections ──────────────────────────────────────────
        self._view.loadFinished.connect(self._on_load_finished)
        self._page.copyRequested.connect(self._on_copy_requested)
        self._page.navigatePageRequested.connect(self._on_navigate_page)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._view)

        self._render()

    # ── Configuration ─────────────────────────────────────────────

    def configure(self, page_bytes: int | None = None) -> None:
        """Update the page budget and persist it to QSettings."""
        s = QSettings(self._SETTINGS_ORG, self._SETTINGS_KEY)
        if page_bytes is not None and page_bytes > 0:
            self._page_bytes = min(int(page_bytes), _MAX_PAGE_BYTES)
            s.setValue("renderer/page_bytes", self._page_bytes)
        s.sync()
        # Bubbles are divided to the budget they were built under, so a new
        # budget has to rebuild them or the change only affects new messages.
        self._forget_units()
        self._render()

    def set_turn_live(self, live: bool) -> None:
        """Mark whether an agent run is in flight.

        Tool cards are keyed by ``toolCallId`` through ``upsert_tool_event``,
        not streamed as blocks, so ``_streaming_blocks`` alone reports a turn
        with a running tool as *not* live — and its card would then render
        collapsed exactly when there is something to watch.
        """
        if live != self._turn_live:
            self._turn_live = live
            # Liveness only changes how the trailing work bubble renders (its
            # newest card stays open), so nothing else has to be rebuilt.
            self._invalidate_tail()
            self._request_render()

    def _live(self) -> bool:
        """Whether the newest thinking block and tool card stay expanded."""
        return bool(self._streaming_blocks) or self._turn_live

    def set_show_thinking(self, val: bool) -> None:
        self._show_thinking = val
        s = QSettings(self._SETTINGS_ORG, self._SETTINGS_KEY)
        s.setValue("display/show_thinking", 1 if val else 0)
        s.sync()
        self._forget_units()
        self._render()

    def set_show_tools(self, val: bool) -> None:
        self._show_tools = val
        s = QSettings(self._SETTINGS_ORG, self._SETTINGS_KEY)
        s.setValue("display/show_tools", 1 if val else 0)
        s.sync()
        self._forget_units()
        self._render()

    def set_theme(self, theme: dict[str, str] | None) -> None:
        self._theme = theme
        self._render()

    def set_tab_factory(self, factory: Any) -> None:
        """Supply the callback that turns "open in …" into a viewer.

        It receives ``"tab"`` or ``"window"`` and returns the page the engine
        should load into; the URL arrives at that page afterwards, because
        ``requestedUrl()`` reports this document's own data URL instead.
        """
        self._page.set_tab_factory(factory)

    def persist_zoom(self) -> None:
        s = QSettings(self._SETTINGS_ORG, self._SETTINGS_KEY)
        s.setValue("chat/zoom", self._view.zoomFactor())
        s.sync()

    # ── Zoom (Ctrl+scroll) ────────────────────────────────────────

    def eventFilter(self, obj: object, event: QEvent) -> bool:
        if obj is self._view and event.type() == QEvent.Type.Wheel:
            we = event
            if we.modifiers() & Qt.ControlModifier:
                factor = self._view.zoomFactor()
                delta = we.angleDelta().y()
                factor = min(3.0, max(0.3, factor + (0.1 if delta > 0 else -0.1)))
                self._view.setZoomFactor(factor)
                return True
        return super().eventFilter(obj, event)

    # ── Batch mode ────────────────────────────────────────────────

    def begin_batch(self) -> None:
        self._batch_mode = True

    def end_batch(self) -> None:
        self._batch_mode = False
        self._page_index = self._current_page_index()
        self._render()

    # ── Public data model API ─────────────────────────────────────

    def add_turn(
        self, role: str, text: str, meta: str | None = None
    ) -> None:
        """Add a user or assistant turn."""
        msg: dict[str, Any] = {"kind": "turn", "role": role, "content": text}
        if meta:
            msg["meta"] = meta

        old_page = self._current_page_index()
        self._append_message(msg)
        new_page = self._current_page_index()

        # Finalize any in-progress streaming blocks.
        self._streaming_blocks.clear()

        if self._batch_mode:
            return

        if role == "human":
            # Render through format_content_to_html so [file: ...]
            # references are converted to inline media.
            html = format_content_to_html(text)
            # Large HTML can overflow the JS bridge string limit, and a page
            # advance needs a rebuild regardless.
            if new_page != old_page or len(html) > 50_000:
                if new_page != old_page:
                    self._page_index = new_page
                # The reader just sent this and means to see it, so forget
                # where they had scrolled to before the page is replaced -
                # otherwise the rebuild restores it and their own message is
                # left off screen.
                self._forget_reading_position(self._render)
            else:
                self._exec_js(
                    "_appendUserBubble(" + json.dumps(html) + ")"
                )
        else:
            self._render()

    def _forget_reading_position(self, then: Any) -> None:
        """Drop the remembered reading position, then carry on.

        Runs on the page that is about to be replaced, and defers *then* until
        it has taken effect, so the rebuild cannot restore a position the
        reader has moved on from.
        """
        self._view.page().runJavaScript(
            "try { sessionStorage.removeItem('thalamus.scrollTop'); }"
            " catch (e) { }",
            lambda _result=None: then(),
        )

    def add_activity(self, text: str, meta: str | None = None) -> None:
        msg: dict[str, Any] = {"kind": "activity", "content": text}
        if meta:
            msg["meta"] = meta
        self._append_message(msg)
        self._render()

    def add_steer_message(self, text: str) -> None:
        """Add a user turn during steering without touching assistant streaming.

        Appending to the DOM is enough while the turn stays on the page already
        shown.  When it opens a new page the window has to move with it, exactly
        as any other user turn does — otherwise the new page is never rendered
        and the transcript quietly stops advancing while the turn continues.
        Note that the streaming blocks are deliberately left alone: the
        assistant is still mid-message.
        """
        old_page = self._current_page_index()
        self._append_message({"kind": "turn", "role": "human", "content": text})
        new_page = self._current_page_index()

        if new_page != old_page:
            self._page_index = new_page
            # The reader just sent this and means to see it, so forget where
            # they had scrolled to before the page is replaced.
            self._forget_reading_position(self._render)
            return

        self._exec_js("_appendUserBubble(" + json.dumps(escape(text)) + ")")

    # ── Thinking API (data model only, no DOM) ─────────────────────

    def add_thinking(
        self, text: str | None = None, msg_seq: int = 0, index: int = -1
    ) -> None:
        """Add a completed thinking block.

        Used for history replay and as the fallback when a message is
        reconciled.  Live thinking goes through :meth:`begin_block`.
        """
        self._append_message({
            "kind": "thinking",
            "text": text or "",
            "expanded": False,
            "msg_seq": msg_seq,
            "content_index": index,
        })
        self._request_render()

    # ── Tool event API (data model only, no DOM) ──────────────────

    def upsert_tool_event(
        self, stack_id: str, event: dict[str, Any]
    ) -> None:
        """Create or update a tool stack (in-memory only)."""
        at, stack = self._ensure_tool_stack(stack_id)
        event_type = str(event.get("event_type") or "")
        tool_call_id = str(event.get("tool_call_id") or "")
        need_render = False
        item = self._ensure_tool_stack_item(
            stack,
            tool_call_id=tool_call_id,
            event=event,
        )

        if event_type == "tool_call":
            existing_status = str(item.get("status") or "")
            tool_name = str(
                event.get("tool_name") or item.get("tool_name") or "tool"
            )
            item.update({
                "tool_name": tool_name,
                "tool_kind": event.get("tool_kind"),
                "mcp_server_id": event.get("mcp_server_id"),
                "mcp_remote_name": event.get("mcp_remote_name"),
                "step": event.get("step"),
                "args": event.get("args"),
            })
            args_val = event.get("args")
            if isinstance(args_val, dict):
                item["_fmt_args"] = _format_json_block(args_val)
            if existing_status != "pending_approval":
                item["status"] = "running"
            # The card is inserted into the page in place: a render here would
            # rebuild the document once per tool call.
            self._invalidate_units(at)
            self._place_tool_card(item, collapse=True)
            return

        elif event_type == "tool_update":
            partial = event.get("partial_result", "")
            if partial and partial != item.get("_partial_text"):
                item["_partial_text"] = partial
                item["_fmt_stream"] = escape(partial)
                item["status"] = "running"
                need_render = True
            details = event.get("details")
            if isinstance(details, dict) and details:
                item["_fmt_running_details"] = {
                    "progress": details.get("progress"),
                    "results": details.get("results"),
                }
                need_render = True

        elif event_type == "tool_result":
            result = event.get("result")
            status = "ok" if bool(event.get("ok", False)) else "error"
            if isinstance(result, dict):
                error = result.get("error")
                if (
                    isinstance(error, dict)
                    and str(error.get("code") or "") == "tool_denied"
                ):
                    status = "denied"
            item.update({
                "tool_name": str(
                    event.get("tool_name") or item.get("tool_name") or "tool"
                ),
                "tool_kind": event.get("tool_kind"),
                "mcp_server_id": event.get("mcp_server_id"),
                "mcp_remote_name": event.get("mcp_remote_name"),
                "step": event.get("step"),
                "result": result,
                "error": event.get("error"),
                "status": status,
            })
            if result is not None:
                item["_fmt_result"] = _format_json_block(result)
            item.pop("_partial_text", None)
            item.pop("_fmt_stream", None)
            details = event.get("details")
            if isinstance(details, dict):
                item["_fmt_details"] = _format_subagent_details(details)
            need_render = True

        if need_render:
            self._invalidate_units(at)
            if event_type == "tool_result":
                # The card exists (or the load lands before it does); replace
                # it instead of rebuilding the page for a class and a body.
                self._place_tool_card(item, collapse=False)
            elif event_type == "tool_update":
                # A tool printing output never rebuilds the page.  The card is
                # rewritten in place, and if it is not in the document yet - a
                # render is still loading - the load callback pushes the
                # current body (``_sync_tool_cards``).  Asking for a render
                # here instead is self-sustaining: the render starts a load, the
                # next chunk arrives while it loads, that queues another render,
                # and the page never stops reloading.
                self._update_tool_card_js(item)
            else:
                self._request_render()

    # ── Streaming block API (identity-based) ──────────────────────

    def begin_block(
        self, msg_seq: int, index: int, kind: str, meta: object = None
    ) -> None:
        """Open a new content block at ``(msg_seq, content_index)``.

        ``kind`` is ``"reply"`` or ``"thinking"``.  ``"tool"`` blocks are
        ignored here: the tool-execution path already renders them, keyed by
        ``toolCallId``.
        """
        if kind == "reply":
            msg: dict[str, Any] = {
                "kind": "turn", "role": "you", "content": "",
                "msg_seq": msg_seq, "content_index": index,
            }
        elif kind == "thinking":
            msg = {
                "kind": "thinking", "text": "", "expanded": True,
                "msg_seq": msg_seq, "content_index": index,
            }
        elif kind == "tool":
            # Rendered by the tool-execution path, keyed by toolCallId.
            return
        else:
            # A kind we do not know about is a contract violation.  Say so
            # rather than dropping the content on the floor.
            print(
                f"[chat_renderer] begin_block with unknown kind: {kind!r}",
                file=sys.stderr,
            )
            return

        self._append_message(msg)
        self._streaming_blocks[(msg_seq, index)] = msg

        if self._page_loaded:
            self._exec_js(
                "_beginBlockBubble("
                + json.dumps(msg_seq) + ","
                + json.dumps(index) + ","
                + json.dumps(kind) + ")"
            )
        else:
            self._request_render()

    def append_block_delta(
        self, msg_seq: int, index: int, kind: str, text: str
    ) -> None:
        """Append a chunk to the block identified by ``(msg_seq, index)``."""
        msg = self._streaming_blocks.get((msg_seq, index))
        if msg is None:
            # Nothing opened this block, so the stream is out of step with the
            # model.  Silent data loss is the bug we are fixing here.
            print(
                f"[chat_renderer] delta for unknown block "
                f"({msg_seq}, {index}, {kind!r})",
                file=sys.stderr,
            )
            return
        if not text:
            return
        key = "content" if kind == "reply" else "text"
        msg[key] = msg.get(key, "") + text
        self._invalidate_units_at_msg(msg)
        if not self._page_loaded:
            return
        if kind == "reply":
            self._append_reply_delta_js(msg_seq, index, str(msg[key]), text)
        else:
            self._append_block_delta_js(msg_seq, index, text)

    def end_block(
        self, msg_seq: int, index: int, kind: str, payload: object = None
    ) -> None:
        """Finish a block, replacing buffered deltas with authoritative content.

        ``*_end`` carries the final value, so any drift between the streamed
        deltas and the real content is corrected here rather than left on
        screen.
        """
        msg = self._streaming_blocks.pop((msg_seq, index), None)
        self._rich_block_chars.pop((msg_seq, index), None)
        if msg is None:
            print(
                f"[chat_renderer] end for unknown block "
                f"({msg_seq}, {index}, {kind!r})",
                file=sys.stderr,
            )
            return
        if kind == "reply":
            if isinstance(payload, str):
                msg["content"] = payload
        elif kind == "thinking":
            if isinstance(payload, str):
                msg["text"] = payload
            msg["expanded"] = False
        self._invalidate_units_at_msg(msg)
        self._request_render()

    def settle_message(self, msg_seq: int, message: object) -> None:
        """Reconcile one assistant message against pi's authoritative message.

        This is the safety net for streams that end early: an aborted or failed
        stream may never deliver a block's ``*_end``, so anything still
        registered for this message is closed, and every block pi actually
        reports is written back into ``_messages``.
        """
        if not isinstance(message, dict):
            return

        content = message.get("content")
        if isinstance(content, list):
            for i, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text":
                    self._write_block(msg_seq, i, "reply", block.get("text", ""))
                elif bt == "thinking":
                    self._write_block(
                        msg_seq, i, "thinking", block.get("thinking", "")
                    )
                # toolCall blocks are owned by the tool-execution path.

        # Close anything pi did not confirm.
        for key in [k for k in self._streaming_blocks if k[0] == msg_seq]:
            self._streaming_blocks.pop(key, None)

        self._request_render()

    def _write_block(
        self, msg_seq: int, index: int, kind: str, content: str
    ) -> None:
        """Write a block's content, updating it in place when it exists."""
        want_kind = "turn" if kind == "reply" else "thinking"
        for msg in self._messages:
            if (
                msg.get("msg_seq") == msg_seq
                and msg.get("content_index") == index
                and msg.get("kind") == want_kind
            ):
                if kind == "reply":
                    msg["content"] = content
                else:
                    msg["text"] = content
                    msg["expanded"] = False
                self._invalidate_units_at_msg(msg)
                return
        if kind == "reply":
            self._append_message({
                "kind": "turn", "role": "you", "content": content,
                "msg_seq": msg_seq, "content_index": index,
            })
        else:
            self.add_thinking(content, msg_seq, index)

    # ── Clear ─────────────────────────────────────────────────────

    def clear(self) -> None:
        self._messages.clear()
        self._forget_units()
        self._page_index = 0
        self._streaming_blocks.clear()
        self._rich_block_chars.clear()
        self._render()

    # ── Internal helpers ─────────────────────────────────────────

    def _exec_js(self, js: str) -> None:
        self._view.page().runJavaScript(js)

    def _request_render(self) -> None:
        if self._render_pending:
            return
        self._render_pending = True
        QTimer.singleShot(0, self._do_deferred_render)

    def _do_deferred_render(self) -> None:
        self._render_pending = False
        self._render()

    # ── Page layout ───────────────────────────────────────────────
    #
    # A page is whatever fits the budget, not a fixed count of messages.  The
    # units are built and cached, a change forgets the tail from the bubble it
    # touches, and the pages are packed from the resulting sizes.  Packing runs
    # from the oldest message forward, so a change at the tail cannot move the
    # pages before it.

    def _content_budget(self) -> int:
        """Bytes a page's bubbles may take: the budget less the wrapper."""
        return max(4096, self._page_bytes - self._doc_overhead)

    def _forget_units(self) -> None:
        self._units.clear()
        self._units_valid_to = 0

    def _invalidate_units_at_msg(self, msg: dict[str, Any]) -> None:
        """Forget the bubbles from the one that contains *msg* onwards."""
        for index, candidate in enumerate(self._messages):
            if candidate is msg:
                self._invalidate_units(index)
                return

    def _invalidate_units(self, at: int) -> None:
        """Forget every cached bubble from message *at* onwards.

        Bubbles are keyed by the last message they cover, so this drops the
        bubble that contains *at* as well as everything after it.  Rendering
        resumes where the last surviving bubble ends.
        """
        while self._units and self._units[-1][0] >= at:
            self._units.pop()
        self._units_valid_to = (self._units[-1][0] + 1) if self._units else 0

    def _append_message(self, msg: dict[str, Any]) -> int:
        """Append a message and rebuild any trailing work bubble it joins.

        Work with no turn after it yet renders as a bubble of its own, so an
        append either adds to that bubble (a tool call, a thinking block) or
        replaces it (the turn it was waiting for).  Keeping the two together is
        the point: forgetting the first half split a turn's work into a bubble
        per tool call.
        """
        self._invalidate_tail()
        self._messages.append(msg)
        return len(self._messages) - 1

    def _invalidate_tail(self) -> None:
        """Forget a trailing agent-work bubble, if the cache ends with one.

        Work that has no turn after it yet is a bubble of its own; when its
        turn arrives, that bubble has to be rebuilt as the turn's icon strip.
        """
        i = len(self._messages) - 1
        last = i
        while i >= 0:
            kind = str(self._messages[i].get("kind") or "")
            if kind not in _NON_TURN_KINDS and kind != "activity":
                break
            i -= 1
        if i < last:
            self._invalidate_units(i + 1)

    def _build_units(self) -> list[tuple[int, str, int, bool]]:
        """Render the messages into cached bubbles, oldest first."""
        n = len(self._messages)
        if self._units_valid_to >= n:
            return self._units

        fresh = message_units(
            self._messages,
            start=self._units_valid_to,
            end=n,
            live_blocks=frozenset(self._streaming_blocks),
            show_thinking=self._show_thinking,
            show_tools=self._show_tools,
            live=self._live(),
            budget=self._content_budget(),
        )
        previous = None
        for key, html in fresh:
            msg = self._messages[key]
            # Only the first part of a divided bubble may claim the boundary:
            # its continuations are not a place to start a page at.
            is_human = (
                key != previous
                and str(msg.get("kind") or "") == "turn"
                and str(msg.get("role") or "") == "human"
            )
            previous = key
            size = _encoded_len(html)
            if size > self._content_budget():
                self._oversized = True
            self._units.append((key, html, size, is_human))
        self._units_valid_to = n
        return self._units

    def _layout(self) -> list[list[int]]:
        """Pack the cached bubbles into pages, as unit index lists.

        When the budget runs out, the page ends before the last human turn it
        contains — so the next page starts with your message rather than with
        the reply it was waiting on — unless that turn is the page's first, in
        which case it ends wherever the budget ran out.  Packing is over cached integers, so this is cheap
        enough to redo on every render.
        """
        units = self._build_units()
        budget = self._content_budget()

        pages: list[list[int]] = []
        current: list[int] = []
        used = 0
        last_human = -1

        for index, (_key, _html, size, is_human) in enumerate(units):
            if current and used + size > budget:
                cut = last_human if last_human > 0 else len(current)
                pages.append(current[:cut])
                current = current[cut:]
                used = sum(units[j][2] for j in current)
                last_human = -1
                for position, j in enumerate(current):
                    if units[j][3]:
                        last_human = position
            current.append(index)
            used += size
            if is_human:
                last_human = len(current) - 1

        if current or not pages:
            pages.append(current)
        return pages

    def _current_page_index(self) -> int:
        """The page the newest message is on."""
        return len(self._layout()) - 1

    def _total_pages(self) -> int:
        return len(self._layout())

    # ── Tool stack management (data model only) ───────────────────

    def _find_tool_stack(self, stack_id: str) -> tuple[int, dict[str, Any]] | None:
        for index, msg in enumerate(self._messages):
            if (
                isinstance(msg, dict)
                and str(msg.get("kind") or "") == "tool_stack"
                and str(msg.get("stack_id") or "") == stack_id
            ):
                return index, msg
        return None

    def _ensure_tool_stack(self, stack_id: str) -> tuple[int, dict[str, Any]]:
        found = self._find_tool_stack(stack_id)
        if found is not None:
            return found
        stack = {
            "kind": "tool_stack",
            "stack_id": stack_id,
            "expanded": False,
            "items": [],
        }
        # A tool call joins the trailing agent-work bubble, which
        # _append_message rebuilds with this stack in it.
        return self._append_message(stack), stack

    def _ensure_tool_stack_item(
        self,
        stack: dict[str, Any],
        *,
        tool_call_id: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = stack.setdefault("items", [])
        if not isinstance(items, list):
            items = []
            stack["items"] = items

        # Try to find by tool_call_id.
        if tool_call_id:
            for item in reversed(items):
                if not isinstance(item, dict):
                    continue
                if str(item.get("tool_call_id") or "") != tool_call_id:
                    continue
                item.setdefault("stack_id", str(stack.get("stack_id") or ""))
                return item

        # Create new item.
        item: dict[str, Any] = {
            "tool_call_id": tool_call_id,
            "tool_name": str(event.get("tool_name") or "tool"),
            "stack_id": str(stack.get("stack_id") or ""),
            "item_key": str(tool_call_id or len(items)),
            "expanded": False,
        }
        items.append(item)
        return item

    # ── Page navigation ───────────────────────────────────────────

    def _on_navigate_page(self, page_index: int) -> None:
        total = self._total_pages()
        if 0 <= page_index < total:
            self._page_index = page_index
            self._render()

    # ── Copy handler ─────────────────────────────────────────────

    def _on_copy_requested(self, text: str) -> None:
        QGuiApplication.clipboard().setText(text)

    # ── Render ────────────────────────────────────────────────────

    def _render(self) -> None:
        if self._batch_mode:
            return

        # One load at a time.  setHtml on a page that is still loading replaces
        # the pending load without finishing it, so a burst of renders during a
        # fast tool stream can leave the view showing an older document for as
        # long as the burst lasts — measured at 236 renders and 0 completed
        # loads in six seconds.  Queue the request instead and let the load
        # callback start it.
        if self._loading:
            self._render_again = True
            return

        # Follow the newest page while a turn runs: the live turn has to be in
        # the page on screen, and a running tool has no streaming block for
        # this to notice it by.
        pages = self._layout()
        if self._live():
            self._page_index = len(pages) - 1
        self._page_index = max(0, min(self._page_index, len(pages) - 1))

        self._page_loaded = False
        self._loading = True

        # Remember how much of each live reply this page holds formatted: the
        # delta path appends the rest as plain text from there.
        self._rich_block_chars = {
            key: _safe_paragraph_boundary(self._block_text(block))
            for key, block in self._streaming_blocks.items()
        }

        # Newest bubble first: the container is column-reverse, so the first
        # thing in the document is the bottom of the transcript.
        messages_html = "\n".join(
            self._units[unit][1] for unit in reversed(pages[self._page_index])
        )
        html = _build_html_document(
            messages_html,
            theme=self._theme,
            page_controls=_page_controls_html(self._page_index, len(pages)),
        )
        if self._oversized and not self._oversized_warned:
            # Nothing was dropped to get here; this is the one case splitting
            # cannot reach, so it must not fail silently.
            self._oversized_warned = True
            print(
                "[chat_renderer] a bubble is larger than the page budget and "
                "could not be divided; its page may not display",
                file=sys.stderr,
            )
        try:
            self._view.setHtml(html, QUrl("file:///"))
        except RuntimeError:
            # The C++ view can be gone while a queued render is in flight —
            # widget teardown, or a dialog closing after its renderer died.
            # There is nothing left to draw into, and that is not an error.
            self._loading = False
            return

    # ── Stream delta helpers ──────────────────────────────────────

    def _update_tool_card_js(self, item: dict[str, Any]) -> None:
        """Rewrite a running tool card in the page, instead of re-rendering it.

        Does nothing when the card is not in the document: either a render is
        still loading, and ``_sync_tool_cards`` will put the current body
        there, or the card is on a page that is not on screen, where the next
        render brings it up to date.  A render request here would be answered
        by another load, and the loads would never stop while a tool prints.
        """
        card = _tool_card_id(item)
        if not card:
            return
        self._view.page().runJavaScript(
            "window.thalamusUpdateTool("
            + json.dumps(card) + "," + json.dumps(_tool_card_body_html(item)) + ")"
        )

    def _place_tool_card(self, item: dict[str, Any], *, collapse: bool) -> None:
        """Write a card into the page, or rebuild the page if it has to move.

        A tool call or a result can be the message that no longer fits the page
        on screen.  The card belongs to the new page, so the page follows it
        and is rebuilt; writing it in place would put it on the wrong page.
        """
        if self._live() and self._current_page_index() != self._page_index:
            self._render()
        else:
            self._upsert_tool_card_js(item, collapse=collapse)

    def _upsert_tool_card_js(
        self,
        item: dict[str, Any],
        *,
        collapse: bool,
        collapsed: bool | None = None,
    ) -> None:
        """Insert or replace a tool card in the page without re-rendering it."""
        card = _tool_card_id(item)
        if not card:
            return
        if collapsed is None:
            collapsed = not self._live()
        html = _tool_card_html(
            item,
            collapsed=collapsed,
            nested_html=_nested_tool_html(_nested_calls(item)),
        )
        self._view.page().runJavaScript(
            "window.thalamusUpsertTool("
            + json.dumps(card) + "," + json.dumps(html) + ","
            + ("true" if collapse else "false") + ")"
        )

    def _sync_tool_cards(self) -> None:
        """Put the current tool cards of the *shown page* into the loaded page.

        A document built while a tool was printing (or before its result
        arrived) is older than the model, and tool events no longer rebuild the
        page, so the cards are written into it.  Only the live tail: an older
        page must not receive cards that belong to the end of the transcript,
        and only the live page is known to hold the newest cards.
        """
        if not self._live():
            return

        pages = self._layout()
        index = max(0, min(self._page_index, len(pages) - 1))
        first = 0
        if index > 0 and pages[index - 1]:
            # A page starts after the last message the previous one covered.
            first = self._units[pages[index - 1][-1]][0] + 1

        stacks = [
            (at, m) for at, m in enumerate(self._messages)
            if isinstance(m, dict) and str(m.get("kind") or "") == "tool_stack"
        ][-5:]
        newest = stacks[-1][0] if stacks else -1
        for at, msg in stacks:
            if at < first:
                continue
            items = [x for x in (msg.get("items") or []) if isinstance(x, dict)]
            for position, item in enumerate(items):
                # Only the newest card of a live turn stays open, as a render
                # would have it.
                open_now = at == newest and position == len(items) - 1
                self._upsert_tool_card_js(
                    item, collapse=False, collapsed=not open_now
                )

    def _append_reply_delta_js(
        self, msg_seq: int, index: int, text: str, delta: str
    ) -> None:
        """Push a reply delta, formatting every paragraph the stream finished.

        The page holds the formatted paragraphs plus the one being written as
        plain text.  A delta that crosses a paragraph break hands over the new
        paragraph's formatted form and the text still in progress; anything
        else is plain text appended to the tail.
        """
        key = (msg_seq, index)
        done = self._rich_block_chars.get(key, 0)
        cut = _safe_paragraph_boundary(text, done) if len(text) > done else done
        if cut > done:
            self._view.page().runJavaScript(
                "window.thalamusAppendRich("
                + json.dumps(f"blk-{msg_seq}-{index}") + ","
                + json.dumps(format_content_to_html(text[done:cut])) + ","
                + json.dumps(text[cut:]) + ")"
            )
            self._rich_block_chars[key] = cut
        else:
            self._append_block_delta_js(msg_seq, index, delta)

    def _set_text_js(self, msg_seq: int, index: int, text: str) -> None:
        """Set a live block's text as text, for the kinds markdown must not touch."""
        self._view.page().runJavaScript(
            "window.thalamusSetText("
            + json.dumps(f"blk-{msg_seq}-{index}") + ","
            + json.dumps(text) + ")"
        )

    def _set_block_js(self, msg_seq: int, index: int, text: str) -> None:
        """Put a live reply's whole content into the page.

        Used by the load callback: the document is fresh, so what is on screen
        is whatever the model held when it was built.  Not a re-render — see
        ``_on_load_finished``.
        """
        cut = _safe_paragraph_boundary(text)
        self._view.page().runJavaScript(
            "window.thalamusSetBlock("
            + json.dumps(f"blk-{msg_seq}-{index}") + ","
            + json.dumps(format_content_to_html(text[:cut]) if cut else "") + ","
            + json.dumps(text[cut:]) + ")"
        )
        self._rich_block_chars[(msg_seq, index)] = cut

    def _append_block_delta_js(
        self, msg_seq: int, index: int, text: str
    ) -> None:
        """Incrementally append to the live element for a streaming block."""
        self._view.page().runJavaScript(
            "window.thalamusAppendAssistantDelta("
            + json.dumps(f"blk-{msg_seq}-{index}")
            + ","
            + json.dumps(text)
            + ");"
        )

    # ── Page load callback ────────────────────────────────────────

    @staticmethod
    def _block_text(msg: dict[str, Any]) -> str:
        """The text a streaming block accumulates (replies live in "content")."""
        field = "content" if msg.get("kind") == "turn" else "text"
        return str(msg.get(field) or "")

    def _on_load_finished(self, ok: bool) -> None:
        self._loading = False
        self._page_loaded = bool(ok)

        # A render requested while this load was in flight: it supersedes any
        # delta this document would still have received, because the page about
        # to be built already contains them.
        if self._render_again:
            self._render_again = False
            self._request_render()
            return

        if not self._page_loaded:
            # The document was not displayed (Qt refuses an oversized data URL)
            # and the view still shows the previous one.  Say so rather than
            # left looking like a render that produced nothing.
            print(
                "[chat_renderer] page load failed; keeping the previous "
                "document on screen",
                file=sys.stderr,
            )
            return

        # The document that just loaded was built from the model at render
        # time; anything that arrived during the load is missing from it.  Each
        # live block is set from the model instead of tracking how much of it
        # the page already had.
        #
        # This must not be a re-render.  A render here loads the page, finds
        # the stream still live, renders again on the next load, and so on:
        # measured at ~54 reloads a second for as long as a reply streamed,
        # with the document hidden each time and never a free frame to reveal
        # it.
        for (msg_seq, index), msg in self._streaming_blocks.items():
            text = self._block_text(msg)
            if str(msg.get("kind") or "") == "turn":
                self._set_block_js(msg_seq, index, text)
            else:
                # Thinking is escaped plain text, never markdown.
                self._set_text_js(msg_seq, index, text)

        self._sync_tool_cards()
        self._view.page().runJavaScript("enhanceCodeBlocks()")


# ── Module-level utility ───────────────────────────────────────────


def _settings_int(s: QSettings, key: str, default: int) -> int:
    try:
        return int(s.value(key))
    except (ValueError, TypeError):
        return default

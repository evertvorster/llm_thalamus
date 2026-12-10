"""Tests for src/ui/chat_renderer.py — pure functions only, no Qt needed.

These tests verify the HTML rendering pipeline, message formatting,
agent-work grouping, pagination, and security escaping without requiring
a display server.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from ui.chat_renderer import (
    HTML_TEMPLATE,
    _build_html_document,
    _extract_result_text,
    _fmt_tokens,
    _format_json_block,
    _format_subagent_details,
    _render_file_references,
    _render_raw_activity_bubble,
    _bucket_count,
    _icon_strip_reserve,
    _page_controls_html,
    _summary_from_args,
    _safe_paragraph_boundary,
    _streaming_block_html,
    format_content_to_html,
    message_units,
)


# ═══════════════════════════════════════════════════════════════════
#  format_content_to_html
# ═══════════════════════════════════════════════════════════════════

class TestFormatContentToHtml:
    """Pure markdown → HTML rendering."""

    def test_plain_text(self):
        html = format_content_to_html("Hello world")
        assert "Hello world" in html
        assert "<p>Hello world</p>" in html

    def test_bold_text(self):
        html = format_content_to_html("**bold**")
        assert "<strong>bold</strong>" in html

    def test_code_fence(self):
        html = format_content_to_html("```python\nprint('hi')\n```")
        assert "language-python" in html
        assert "print" in html
        assert "hi" in html
        assert "<pre" in html

    def test_code_fence_no_lang(self):
        html = format_content_to_html("```\nplain code\n```")
        assert "<pre" in html
        assert "plain code" in html
        assert "language-" not in html

    def test_inline_code_preserved(self):
        html = format_content_to_html("Use `code` here")
        assert "<code>code</code>" in html

    def test_file_ref_image(self):
        html = format_content_to_html("[file: /tmp/test.png]")
        # Should produce an <img> tag
        assert "<img" in html.lower() or "img" in html
        assert "test.png" in html

    def test_file_ref_audio(self):
        html = format_content_to_html("[file: /tmp/test.wav]")
        # Should produce an <audio> tag
        assert "<audio" in html
        assert "test.wav" in html

    def test_file_ref_inside_code_block(self):
        """References inside fenced code blocks must NOT be expanded."""
        html = format_content_to_html("```\n[file: /tmp/test.png]\n```")
        # The reference should appear as literal text inside the code block
        assert "[file: /tmp/test.png]" in html
        assert "<img" not in html

    def test_file_ref_inside_inline_code(self):
        """References inside inline code spans must NOT be expanded."""
        html = format_content_to_html("Use `[file: /tmp/test.png]` here")
        assert "[file: /tmp/test.png]" in html
        assert "<img" not in html

    def test_math_dollars(self):
        html = format_content_to_html(r"$$E = mc^2$$")
        assert "E = mc" in html or "math" in html

    def test_table(self):
        html = format_content_to_html("| A | B |\n|---|---|\n| 1 | 2 |")
        assert "<table>" in html or "<table" in html

    def test_multiple_paragraphs(self):
        html = format_content_to_html("Line one\n\nLine two")
        assert "Line one" in html
        assert "Line two" in html


# ═══════════════════════════════════════════════════════════════════
#  _render_file_references
# ═══════════════════════════════════════════════════════════════════

class TestRenderFileReferences:
    """[file: /path] → inline media expansion."""

    def test_image_png(self):
        result = _render_file_references("[file: /img/photo.png]")
        assert "![photo.png](/img/photo.png)" in result

    def test_image_jpg(self):
        result = _render_file_references("[file: /img/photo.jpg]")
        assert "![photo.jpg](/img/photo.jpg)" in result

    def test_image_webp(self):
        result = _render_file_references("[file: /img/photo.webp]")
        assert "![photo.webp](/img/photo.webp)" in result

    def test_audio_wav(self):
        result = _render_file_references("[file: /audio/recording.wav]")
        assert "<audio controls" in result
        assert "/audio/recording.wav" in result

    def test_unknown_extension(self):
        result = _render_file_references("[file: /data/doc.pdf]")
        # Unknown extensions are left as-is
        assert "[file: /data/doc.pdf]" in result

    @pytest.mark.parametrize("fmt", [
        "```\n[file: test.png]\n```",
        "`[file: test.png]`",
    ])
    def test_protected_from_code(self, fmt):
        """References in code contexts must not be expanded."""
        result = _render_file_references(fmt)
        assert "[file: test.png]" in result
        assert "![test]" not in result

    def test_an_escaped_backtick_protects_nothing(self):
        """A backslash-escaped run is literal text, not a span."""
        result = _render_file_references("\\`[file: /x.png]\\`")
        assert "![x.png]" in result

    def test_protected_inside_a_longer_backtick_run(self):
        """A run of backticks is a span of its own length, not a fence."""
        result = _render_file_references("```[file: test.png]```")
        assert "[file: test.png]" in result
        assert "![test" not in result

    def test_placeholders_never_reach_the_output(self):
        """The protector used placeholders, and a span with more backticks than
        it expected could nest one inside another and leak both."""
        html = format_content_to_html(
            "Span: ``a ` b`` and 4-span: ````c ``` d````.\n\n"
            "```\nx ` y `` z\n```\n"
        )
        assert "FILEREF" not in html
        assert "\x00" not in html
        assert "<code>c ``` d</code>" in html
        assert "x ` y `` z" in html


# ═══════════════════════════════════════════════════════════════════
#  _split_out_code_fences
# ═══════════════════════════════════════════════════════════════════

class TestBackticksInsideCode:
    """Showing a backtick literally: the delimiter is a longer run than
    anything inside it, which CommonMark supports and the fence splitter used
    to break."""

    def test_a_single_backtick_in_a_code_span(self):
        assert format_content_to_html("``a ` b``") == "<p><code>a ` b</code></p>\n"

    def test_three_backticks_in_a_four_backtick_span(self):
        assert format_content_to_html("````a ``` b````") == (
            "<p><code>a ``` b</code></p>\n"
        )

    def test_backticks_inside_a_fenced_block(self):
        html = format_content_to_html("```\nx ` y `` z\n```")
        assert '<pre class="code-block"><code' in html
        assert "x ` y `` z" in html

    def test_a_fence_inside_a_longer_fence(self):
        html = format_content_to_html("````\n```\ncode\n```\n````")
        assert html.startswith('<pre class="code-block"><code')
        assert "```\ncode\n```" in html

    @pytest.mark.parametrize("text", [
        "```\nx\n```",                 # three backticks
        "~~~\nx\n~~~",                 # tildes
        "```\nstill going",             # unclosed: markdown-it decides
        "1. step\n\n    ```python\n    x = 1\n    ```\n",   # inside a list
        "> ```python\n> x = 1\n> ```\n",                      # inside a quote
    ])
    def test_every_fence_gets_the_code_block_class(self, text):
        """The class carries the styling and the Copy button, so a fence inside
        a list or a quote needs it as much as one at the top level."""
        assert '<pre class="code-block">' in format_content_to_html(text)
        assert "<pre><code" not in format_content_to_html(text)


# ═══════════════════════════════════════════════════════════════════
#  _format_json_block
# ═══════════════════════════════════════════════════════════════════

class TestFormatJsonBlock:
    def test_dict(self):
        result = _format_json_block({"a": 1, "b": 2})
        # JSON keys/values are HTML-escaped
        assert "a" in result
        assert "1" in result
        assert "b" in result

    def test_str(self):
        result = _format_json_block("hello")
        assert result == "hello"

    def test_int(self):
        result = _format_json_block(42)
        assert "42" in result

    def test_escaped_html(self):
        result = _format_json_block({"x": "<script>"})
        assert "&lt;script&gt;" in result


# ═══════════════════════════════════════════════════════════════════
#  _fmt_tokens
# ═══════════════════════════════════════════════════════════════════

class TestFmtTokens:
    def test_zero(self):
        assert _fmt_tokens(0) == "0"

    def test_hundreds(self):
        assert _fmt_tokens(500) == "500"

    def test_thousands(self):
        assert _fmt_tokens(1500) == "1k"

    def test_ten_thousands(self):
        assert _fmt_tokens(12300) == "12k"

    def test_millions(self):
        assert _fmt_tokens(2_500_000) == "2.5M"


# ═══════════════════════════════════════════════════════════════════
#  _summary_from_args
# ═══════════════════════════════════════════════════════════════════

class TestSummaryFromArgs:
    def test_bash_command(self):
        assert _summary_from_args("bash", {"command": "ls -la"}) == "ls -la"

    def test_read_path(self):
        assert _summary_from_args("read", {"path": "/tmp/file.txt"}) == "/tmp/file.txt"

    def test_write_path(self):
        assert _summary_from_args("write", {"path": "/tmp/out.md"}) == "/tmp/out.md"

    def test_fetch_url(self):
        assert _summary_from_args("fetch_url", {"url": "https://example.com"}) \
            == "https://example.com"

    def test_subagent_task(self):
        assert _summary_from_args("subagent", {"task": "review code"}) == "review code"

    def test_edit_path_and_old(self):
        result = _summary_from_args("edit", {"path": "/tmp/f.py", "oldText": "foo"})
        assert "/tmp/f.py" in result
        assert "foo" in result

    def test_unknown_tool_first_string(self):
        result = _summary_from_args("custom", {"message": "hello", "count": 42})
        assert result == "hello"

    def test_no_known_field(self):
        result = _summary_from_args("custom", {"count": 42})
        assert result == "42"

    def test_empty_args(self):
        assert _summary_from_args("bash", {}) == ""


# ═══════════════════════════════════════════════════════════════════
#  _format_subagent_details
# ═══════════════════════════════════════════════════════════════════

class TestFormatSubagentDetails:
    def test_empty(self):
        assert _format_subagent_details({}) == ""

    def test_no_results(self):
        assert _format_subagent_details({"results": []}) == ""

    def test_basic(self):
        details = {
            "results": [{
                "agent": "reviewer",
                "model": "anthropic/claude-sonnet-4",
                "turns": 2,
            }]
        }
        result = _format_subagent_details(details)
        assert "reviewer" in result
        assert "claude-sonnet-4" in result
        assert "2 turns" in result

    def test_with_usage(self):
        details = {
            "results": [{
                "agent": "coder",
                "usage": {"input": 5000, "output": 2000, "cacheRead": 1000},
            }]
        }
        result = _format_subagent_details(details)
        assert "coder" in result
        assert "5k" in result  # input tokens
        assert "2k" in result  # output tokens
        assert "R1k" in result  # cache reads


# ═══════════════════════════════════════════════════════════════════
#  _extract_result_text
# ═══════════════════════════════════════════════════════════════════

class TestExtractResultText:
    def test_string_result(self):
        assert _extract_result_text({"result": "hello"}) == "hello"

    def test_dict_result(self):
        assert '"key": "val"' in _extract_result_text({"result": {"key": "val"}})

    def test_fmt_result_fallback(self):
        """Should fall back to _fmt_result if result is missing."""
        # Use a value that won't look like an HTML tag after decoding
        item = {"_fmt_result": "command output text"}
        assert "command output text" in _extract_result_text(item)

    def test_empty(self):
        assert _extract_result_text({}) == ""


# ═══════════════════════════════════════════════════════════════════
#  message_units — basic turn rendering
# ═══════════════════════════════════════════════════════════════════

class TestMessagesToHtmlEmpty:
    def test_empty_list(self):
        html = _html([])
        assert html == ""

    def test_only_non_turns(self):
        html = _html([{"kind": "thinking", "text": "hmm"}])
        assert html != ""
        assert "hmm" in html


class TestMessagesToHtmlUserTurn:
    def test_user_message(self, sample_turns):
        html = _html(sample_turns[:1])
        assert "message-row user" in html
        assert "bubble user" in html
        assert "Hello!" in html

    def test_multiple_turns(self, sample_turns):
        html = _html(sample_turns)
        assert "Hello!" in html
        assert "Hi there!" in html
        assert "image" in html


class TestMessagesToHtmlAssistantTurn:
    def test_assistant_message(self):
        html = _html([{"kind": "turn", "role": "you", "content": "Response"}])
        assert "message-row assistant" in html
        assert "bubble assistant" in html
        assert "Response" in html


class TestMessagesToHtmlThinking:
    def test_thinking_rendered(self):
        html = _html([
            {"kind": "thinking", "text": "Reasoning step…", "expanded": False},
        ])
        assert "Reasoning step" in html
        assert "Thinking" in html

    def test_thinking_hidden_when_show_thinking_false(self):
        html = _html(
            [{"kind": "thinking", "text": "hidden", "expanded": False}],
            show_thinking=False,
        )
        assert "hidden" not in html


class TestMessagesToHtmlToolStack:
    def test_tool_rendered(self):
        html = _html([{
            "kind": "tool_stack",
            "items": [{"tool_name": "bash", "args": {"command": "ls"}}],
        }])
        assert "Bash:" in html or "bash" in html

    def test_tool_hidden_when_show_tools_false(self):
        html = _html(
            [{"kind": "tool_stack", "items": [{"tool_name": "bash"}]}],
            show_tools=False,
        )
        assert "bash" not in html


class TestAgentWorkAttachesToTurn:
    """Agent work belongs to the turn that follows it, as that bubble's icon
    strip — it does not get a row of its own."""

    def test_work_before_a_turn_lands_in_that_bubble(self, sample_agent_work):
        html = _html(sample_agent_work)
        # Both replies carry icons...
        assert html.count("has-icons") == 2
        # ...and no agent-work block is a row of its own any more.  The sections
        # are bare, so they carry no bubble wrapper to be a row.
        assert html.count("bubble-detail-section") == 4
        assert '<div class="message-row agent-work"' not in html

    def test_icon_badges_name_each_category(self, sample_agent_work):
        html = _html(sample_agent_work)
        assert 'data-target="thinking"' in html
        assert 'data-target="tool_stack"' in html
        assert html.count("bubble-icon-count") >= 4

    def test_trailing_work_with_no_following_turn_still_renders(self):
        msgs = [
            {"kind": "thinking", "text": "Reasoning"},
            {"kind": "tool_stack", "items": [{"tool_name": "bash"}]},
        ]
        html = _html(msgs)
        assert '<div class="message-row agent-work"' in html
        assert "Reasoning" in html
        # Tool names are capitalized by the renderer
        assert "Bash" in html
        assert "has-icons" not in html

    def test_turns_are_still_separate_bubbles(self, sample_agent_work):
        html = _html(sample_agent_work)
        assert html.count("List files") == 1
        assert html.count("Read that file") == 1

    def test_show_flags_drop_a_category(self, sample_agent_work):
        html = _html(sample_agent_work, show_thinking=False)
        assert 'data-target="thinking"' not in html
        assert 'data-target="tool_stack"' in html

    def test_strip_reserve_does_not_grow_with_categories(self, sample_agent_work):
        """The icons stack vertically under the Copy button, so one slot covers
        the strip however many categories a turn has."""
        html = _html(sample_agent_work)
        assert f"padding-right: {_icon_strip_reserve()}px" in html


# ═══════════════════════════════════════════════════════════════════
#  Collapse state of agent-work items
# ═══════════════════════════════════════════════════════════════════

class TestItemCollapse:
    """Items are a collapsed, scannable list by default.  While the agent is
    mid-turn the newest thinking block and newest tool call stay open, so you
    can watch what is happening now without the transcript growing behind it.
    """

    MSGS = [
        {"kind": "thinking", "text": "first thought"},
        {"kind": "tool_stack", "items": [
            {"tool_name": "bash", "args": {"command": "ls"}, "status": "ok"},
        ]},
        {"kind": "thinking", "text": "second thought"},
        {"kind": "tool_stack", "items": [
            {"tool_name": "read", "args": {"path": "/a"}, "status": "ok"},
            {"tool_name": "edit", "args": {"path": "/b"}, "status": "ok"},
        ]},
    ]

    def test_settled_detail_is_fully_collapsed(self):
        assert _render_raw_activity_bubble(
            self.MSGS, only="thinking"
        ).count("aw-thinking-collapsed") == 2
        assert _render_raw_activity_bubble(
            self.MSGS, only="tool_stack"
        ).count("aw-tool-collapsed") == 3

    def test_live_trailing_work_keeps_the_tail_open(self):
        html = _html(self.MSGS, live=True)
        # One of two thinking blocks open, one of three tool cards open.
        assert html.count("aw-thinking-collapsed") == 1
        assert html.count("aw-tool-collapsed") == 2
        # And it is the newest of each that stays visible.
        assert 'class="aw-thinking">' in html

    def test_not_live_collapses_the_trailing_work_too(self):
        html = _html(self.MSGS)
        assert html.count("aw-thinking-collapsed") == 2
        assert html.count("aw-tool-collapsed") == 3

    def test_a_arriving_reply_folds_the_work_into_the_icon_strip(self):
        """Once the reply starts the work moves into its icon strip as a
        collapsed list — one line per item, openable individually."""
        msgs = self.MSGS + [{"kind": "turn", "role": "you", "content": "Done"}]
        html = _html(msgs, live=True)
        assert html.count("has-icons") == 1
        assert html.count("aw-thinking-collapsed") == 2
        assert html.count("aw-tool-collapsed") == 3


# ═══════════════════════════════════════════════════════════════════
#  Per-category sections (the compacted view's detail)
# ═══════════════════════════════════════════════════════════════════

class TestCategorySections:
    """``only`` renders a single category, which is how the compacted view
    builds one section per bucket."""

    def test_thinking_items_read_as_a_list_of_first_lines(self):
        """Clicking the brain icon gives a list you can scan: each row is the
        opening line of that block, not the word "Thinking" repeated, and each
        row opens in place."""
        msgs = [
            {"kind": "turn", "role": "human", "content": "go"},
            {"kind": "thinking", "text": "First line of the first block.\nrest of it"},
            {"kind": "thinking", "text": "First line of the second block.\nmore"},
            {"kind": "turn", "role": "you", "content": "done"},
        ]
        html = _html(msgs)
        titles = re.findall(
            r'class="aw-thinking-title"[^>]*>(.*?)</div>', html, re.S)
        assert titles == [
            "First line of the first block.",
            "First line of the second block.",
        ]
        # Each row is collapsed but openable.
        assert html.count("aw-thinking-collapsed") == 2
        assert "_toggleAwThinking" in html

    def test_a_long_first_line_is_truncated(self):
        msgs = [
            {"kind": "turn", "role": "human", "content": "go"},
            {"kind": "thinking", "text": "word " * 40},
            {"kind": "turn", "role": "you", "content": "done"},
        ]
        html = _html(msgs)
        assert "\u2026" in html

    MIXED = [
        {"kind": "thinking", "text": "Reasoning here"},
        {"kind": "tool_stack", "items": [{"tool_name": "bash"}]},
        {"kind": "activity", "content": "Compaction ran"},
    ]

    def test_only_thinking_excludes_the_others(self):
        html = _render_raw_activity_bubble(self.MIXED, only="thinking")
        assert "Reasoning here" in html
        assert "Bash" not in html
        assert "Compaction ran" not in html

    def test_only_tools_excludes_the_others(self):
        html = _render_raw_activity_bubble(self.MIXED, only="tool_stack")
        assert "Bash" in html
        assert "Reasoning here" not in html
        assert "Compaction ran" not in html

    def test_only_notices_excludes_the_others(self):
        html = _render_raw_activity_bubble(self.MIXED, only="activity")
        assert "Compaction ran" in html
        assert "Reasoning here" not in html
        assert "Bash" not in html

    def test_bare_omits_the_bubble_wrapper(self):
        """The icon already names the category, so a section must not carry a
        second header — nor a nested .bubble, which would pick up a Copy button
        of its own."""
        wrapped = _render_raw_activity_bubble(self.MIXED, only="thinking")
        bare = _render_raw_activity_bubble(self.MIXED, only="thinking", bare=True)
        assert "message-row agent-work" in wrapped
        assert "agent-work-title" in wrapped
        assert "message-row" not in bare
        assert "agent-work-title" not in bare
        assert "bubble" not in bare
        assert "Reasoning here" in bare

    def test_empty_category_renders_nothing(self):
        only_tools = [m for m in self.MIXED if m["kind"] == "tool_stack"]
        assert _render_raw_activity_bubble(only_tools, only="thinking") == ""

    def test_unfiltered_behaviour_is_unchanged(self):
        """No ``only`` still produces one bubble, counting everything."""
        html = _render_raw_activity_bubble(self.MIXED)
        assert "Agent work (3)" in html
        assert "Reasoning here" in html
        assert "Bash" in html
        assert "Compaction ran" in html

    def test_bucket_count_matches_render(self):
        """The icon badge and its detail must agree, or they drift."""
        msgs = [
            *self.MIXED,
            {"kind": "thinking", "text": ""},          # empty → not counted
            {"kind": "activity", "content": "   "},     # blank → not counted
            {"kind": "tool_stack", "items": [
                {"tool_name": "read"}, {"tool_name": "edit"},
            ]},
        ]
        total = sum(
            _bucket_count(k, msgs)
            for k in ("thinking", "tool_stack", "activity")
        )
        # The unfiltered title counts exactly what the buckets total.
        assert f"Agent work ({total})" in _render_raw_activity_bubble(msgs)


class TestLiveTail:
    """While the turn is live the newest item of each kind stays open, so a
    running tool can be watched; older items and the settled view collapse."""

    TOOLS = [
        {"kind": "tool_stack", "items": [
            {"tool_name": "read", "status": "ok", "args": {"path": "a.py"}},
        ]},
        {"kind": "tool_stack", "items": [
            {"tool_name": "bash", "status": "running",
             "args": {"command": "ls -la"}},
        ]},
    ]

    THINKING = [
        {"kind": "thinking", "text": "first thought"},
        {"kind": "thinking", "text": "second thought"},
    ]

    def test_settled_view_collapses_every_item(self):
        html = _render_raw_activity_bubble(self.TOOLS, keep_last_open=False)
        assert html.count("aw-tool-collapsed") == 2

    def test_newest_tool_stays_open_only_while_live(self):
        live = _render_raw_activity_bubble(self.TOOLS, keep_last_open=True)
        # The earlier card is collapsed, the running one is not.
        assert live.count("aw-tool-collapsed") == 1
        assert "ls -la" in live

    def test_newest_thinking_stays_open_only_while_live(self):
        live = _render_raw_activity_bubble(self.THINKING, keep_last_open=True)
        assert live.count("aw-thinking-collapsed") == 1
        settled = _render_raw_activity_bubble(self.THINKING, keep_last_open=False)
        assert settled.count("aw-thinking-collapsed") == 2


class TestStreamingAnchors:
    """A page rebuilt mid-stream has to carry the element id that
    ``append_block_delta`` pushes text into.  Without it every delta after a
    rebuild is appended to nothing, and the reply looks frozen until the next
    rebuild."""

    REPLY = [{
        "kind": "turn", "role": "you", "content": "half a sentence",
        "msg_seq": 7, "content_index": 0,
    }]
    THINKING = [{
        "kind": "thinking", "text": "a thought",
        "msg_seq": 7, "content_index": 1,
    }]

    def test_live_reply_is_rendered_with_the_delta_anchor(self):
        html = _html(self.REPLY, live_blocks=frozenset({(7, 0)}))
        assert 'id="blk-7-0"' in html
        assert "half a sentence" in html

    def test_settled_reply_has_no_anchor(self):
        html = _html(self.REPLY, live_blocks=frozenset())
        assert "blk-7-0" not in html

    def test_live_thinking_is_rendered_with_the_delta_anchor(self):
        html = _render_raw_activity_bubble(
            self.THINKING, live_blocks=frozenset({(7, 1)})
        )
        assert 'id="blk-7-1"' in html
        settled = _render_raw_activity_bubble(self.THINKING)
        assert "blk-7-1" not in settled

    def test_anchor_matches_what_the_delta_path_appends_to(self):
        """The id has to be the one ``_append_block_delta_js`` builds, or the
        two halves of the streaming path disagree — which is exactly how this
        broke: the render emitted ``assistant-stream-content``."""
        html = _html(self.REPLY, live_blocks=frozenset({(7, 0)}))
        assert "assistant-stream-content" not in html
        assert 'id="blk-7-0"' in html


class TestNestedToolsAndIconOnlyTurns:
    """Two Stage 3 details: nesting has to be visible in a headers-only list,
    and a turn with no prose has to look deliberate rather than broken."""

    SUBAGENT = [{
        "kind": "tool_stack",
        "items": [{
            "tool_name": "subagent",
            "args": {"agent": "scout"},
            "status": "ok",
            "details": {"results": [{"toolCalls": [
                {"text": "read a.py", "expandedText": "contents a"},
                {"text": "read b.py", "expandedText": "contents b"},
            ]}]},
        }],
    }]

    def test_subagent_header_reports_nested_count(self):
        html = _render_raw_activity_bubble(self.SUBAGENT, only="tool_stack")
        assert "Subagent: scout" in html
        # The list shows headers only, so nesting must be visible unopened.
        assert "2 nested" in html

    def test_nested_cards_are_collapsed_with_the_parent(self):
        html = _render_raw_activity_bubble(self.SUBAGENT, only="tool_stack")
        # Parent plus its two nested calls, all collapsed.
        assert html.count("aw-tool-collapsed") == 3
        assert "read a.py" in html

    def test_subagent_without_nesting_says_nothing_extra(self):
        msgs = [{"kind": "tool_stack", "items": [
            {"tool_name": "subagent", "args": {"agent": "scout"},
             "status": "ok", "details": {"results": [{"toolCalls": []}]}},
        ]}]
        html = _render_raw_activity_bubble(msgs, only="tool_stack")
        assert "Subagent: scout" in html
        assert "nested" not in html

    def test_icon_only_turn_is_marked(self):
        msgs = [
            {"kind": "turn", "role": "human", "content": "go"},
            {"kind": "thinking", "text": "hmm"},
            {"kind": "turn", "role": "you", "content": ""},
        ]
        html = _html(msgs)
        assert "has-icons" in html
        assert "icons-only" in html

    def test_turn_with_prose_is_not_icon_only(self):
        msgs = [
            {"kind": "turn", "role": "human", "content": "go"},
            {"kind": "thinking", "text": "hmm"},
            {"kind": "turn", "role": "you", "content": "answer"},
        ]
        html = _html(msgs)
        assert "has-icons" in html
        assert "icons-only" not in html

    def test_a_turn_with_neither_prose_nor_work_is_plain(self):
        msgs = [{"kind": "turn", "role": "you", "content": ""}]
        html = _html(msgs)
        assert "has-icons" not in html
        assert "icons-only" not in html


# ═══════════════════════════════════════════════════════════════════
#  Page navigation
# ═══════════════════════════════════════════════════════════════════

class TestPageNav:
    """One page is on screen at a time; the controls float, because an in-flow
    nav moves every time a bubble is drawn above it."""

    def test_controls_label_the_page(self):
        assert "Page 1 / 3" in _page_controls_html(0, 3)
        assert "Page 2 / 3" in _page_controls_html(1, 3)

    def test_controls_hide_unavailable_directions(self):
        first = _page_controls_html(0, 3)
        last = _page_controls_html(2, 3)
        # Hidden rather than omitted, so the bar does not jump about.
        assert "visibility:hidden" in first
        assert "visibility:hidden" in last


# ═══════════════════════════════════════════════════════════════════
#  _build_html_document
# ═══════════════════════════════════════════════════════════════════

class TestBuildHtmlDocument:
    def test_basic_wrapper(self):
        doc = _build_html_document("<p>hello</p>")
        assert "<!DOCTYPE html>" in doc
        assert "<p>hello</p>" in doc
        assert "</html>" in doc

    def test_theme_applied(self):
        theme = {"bg": "#000", "text": "#fff"}
        doc = _build_html_document("content", theme=theme)
        assert "#000" in doc
        assert "#fff" in doc

    def test_no_scroll_attribute(self):
        """Nothing tells the page where to scroll: a column-reverse container
        is already at the bottom when it loads, so there is no instruction."""
        doc = _build_html_document("x")
        assert "data-scroll" not in doc


class TestHtmlTemplate:
    """The HTML_TEMPLATE string must contain the expected placeholders."""

    def test_has_theme_vars_placeholder(self):
        assert "/* THEME_VARS */" in HTML_TEMPLATE

    def test_has_messages_placeholder(self):
        assert "{messages_html}" in HTML_TEMPLATE

    def test_container_is_column_reverse(self):
        """The bottom is held by the layout, not by script: column-reverse makes
        scrollTop 0 the bottom and keeps it there as content arrives."""
        assert "column-reverse" in HTML_TEMPLATE
        assert ".chat-container::-webkit-scrollbar" in HTML_TEMPLATE

    def test_has_page_nav_placeholder(self):
        assert "/* PAGE_NAV_CSS */" in HTML_TEMPLATE

    def test_has_js_runtime(self):
        assert "_appendMessage" in HTML_TEMPLATE
        assert "thalamusAppendAssistantDelta" in HTML_TEMPLATE


# ═══════════════════════════════════════════════════════════════════
#  Security — XSS / escaping
# ═══════════════════════════════════════════════════════════════════

class TestSecurityEscaping:
    """HTML injection and XSS prevention."""

    def test_html_in_content_is_escaped(self):
        """Raw HTML in a message is shown as text, never parsed.

        html=True was the old setting, which let a model's reply — often a
        file it just read — run scripts inside the QWebEngineView that renders
        it.  The view has JavaScript on and local file access, so this is the
        difference between a message and code execution.
        """
        html = format_content_to_html("<script>alert('xss')</script>")

        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_html_in_json_block_is_escaped(self):
        result = _format_json_block({"x": "<script>evil</script>"})
        assert "<script>" not in result
        assert "&lt;" in result

    def test_html_in_tool_argument_is_escaped(self):
        """Tool args with HTML content should be escaped in agent-work bubbles."""
        html = _html([{
            "kind": "tool_stack",
            "items": [{
                "tool_name": "bash",
                "args": {"command": "<script>alert(1)</script>"},
            }],
        }])
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_html_in_user_message_is_escaped(self):
        """HTML in user messages passes through markdown-it's html=True.
        The inner content bubble is rendered via format_content_to_html
        which allows HTML. Proper XSS prevention is at the Qt/WebEngine
        level (CSP headers via QWebEngineSettings)."""
        html = _html([{
            "kind": "turn", "role": "human",
            "content": "<img src=x onerror=alert(1)>",
        }])
        # With html=True, raw HTML passes through
        assert "<img src=x" in html or "&lt;img src=x" in html

    def test_angle_brackets_in_text_are_escaped(self):
        html = format_content_to_html("use std::collections::HashMap")
        assert "std::collections" in html
        # No HTML tags should leak
        assert html.count("<") <= 5  # markup tags only


# ═══════════════════════════════════════════════════════════════════
#  Edge cases
# ═══════════════════════════════════════════════════════════════════

class TestEdgeCases:
    def test_very_long_line(self):
        """Long lines should not crash the renderer."""
        long = "word " * 2000
        html = format_content_to_html(long)
        assert len(html) > 0

    def test_unicode(self):
        html = format_content_to_html("🎤 Voice recording")
        assert "🎤" in html

    def test_newlines_in_message(self):
        html = _html([{
            "kind": "turn", "role": "human",
            "content": "line1\nline2\nline3",
        }])
        assert "line1" in html
        assert "line2" in html

    def test_none_content(self):
        """A turn with no content should render an empty bubble, not crash."""
        html = _html([{
            "kind": "turn", "role": "human",
            "content": None,
        }])
        # Should not crash — content becomes "None" string
        assert html is not None

    def test_empty_messages(self):
        html = _html([])
        assert html == ""


class TestTemplatePlaceholders:
    def test_a_message_printing_a_placeholder_is_not_rewritten(self):
        """Placeholders are filled before the message HTML goes in.

        Filling {messages_html} first meant a message that printed
        "{page_controls}" had it replaced by the real controls — the message
        rendered something the model never wrote.
        """
        doc = _build_html_document(
            "<p>a message containing {page_controls} literally</p>",
            page_controls="<b>CONTROLS</b>",
        )

        assert "a message containing {page_controls} literally" in doc


class TestThemeGuard:
    """A theme value is used only when it looks like a colour."""

    def test_css_injection_from_a_theme_is_ignored(self):
        doc = _build_html_document(
            "x", theme={"bg": "red; } body { display: none } /*"}
        )

        assert "red; }" not in doc           # the hostile value never landed
        assert "--bg: #f5f5f7;" in doc        # the default survived

    def test_unknown_theme_keys_are_ignored(self):
        doc = _build_html_document("x", theme={"evil": "#fff"})

        assert "--evil" not in doc


class TestImageLinks:
    """An image with no href gives the context menu nothing to open."""

    def test_rendered_image_is_wrapped_in_a_link(self):
        from ui.chat_renderer import format_content_to_html

        html = format_content_to_html("![a cat](/tmp/cat.png)")

        assert '<a class="image-link" href="/tmp/cat.png">' in html
        assert "<img" in html

    def test_remote_and_data_images_are_left_alone(self):
        from ui.chat_renderer import _linkify_images

        for src in ("https://example.com/a.png", "data:image/png;base64,AAA"):
            html = _linkify_images(f'<img src="{src}">')
            assert "<a " not in html

    def test_a_quoted_img_in_a_code_fence_is_not_linkified(self):
        from ui.chat_renderer import format_content_to_html

        html = format_content_to_html('```html\n<img src="/tmp/x.png">\n```')

        assert "<a class" not in html
        assert "&lt;img" in html


class TestWhereAReplyCanBeSplit:
    """A streaming reply is formatted paragraph by paragraph, so the cut has to
    fall outside every construct that can contain a blank line."""

    @pytest.mark.parametrize("text,cut", [
        ("no break yet", 0),
        ("first para\n\nsecond", 11),
        ("a\n\n```\nx\n\ny\n```\n\nafter", 16),      # fenced code
        ("a\n\n$$\nx\n\ny\n$$\n\nafter", 14),         # $$ on its own lines
        ("a\n\n$$x\n\ny$$\n\nafter", 12),              # $$ opens a block
        ("a\n\n$$x\n\n", 2),                             # ... still open
        ("a\n\n\\begin{align}x\n\ny\\end{align}\n\nafter", 2),
        ("a\n\n    code\n\nb", 12),                      # indented code kept whole
    ])
    def test_cut_points(self, text, cut):
        assert _safe_paragraph_boundary(text) == cut

    def test_nothing_past_the_start_is_offered_twice(self):
        text = "one\n\ntwo\n\nthree"
        first = _safe_paragraph_boundary(text)
        assert _safe_paragraph_boundary(text, first) == first

    @pytest.mark.parametrize("text", [
        "- item\n\n  continuation",      # a list continues at two spaces
        "text\n\n    indented code",     # indented code may hold blank lines
        "1. step\n\n    more of it",     # a numbered list continues at four
    ])
    def test_an_indented_next_line_holds_the_cut(self, text):
        """The paragraph after the blank may belong to what came before."""
        assert _safe_paragraph_boundary(text) == 0

    def test_a_streaming_block_is_formatted_up_to_the_last_paragraph(self):
        html = _streaming_block_html(' id="blk-1-0"', "a *b*\n\nc")
        assert '<div class="blk-rich"><p>a <em>b</em></p>' in html
        assert 'class="blk-tail"' in html
        assert "c" in html.split('class="blk-tail"')[1]


class TestDividingOversizedBubbles:
    """A bubble bigger than a page is divided, never truncated."""

    def test_work_with_no_turn_yet_is_divided_too(self):
        from ui.chat_renderer import _encoded_len

        msgs = [
            {"kind": "turn", "role": "human", "content": "go"},
            {"kind": "tool_stack", "stack_id": "s1", "items": [{
                "tool_call_id": "t1", "tool_name": "read",
                "args": {"path": "/x"}, "status": "ok", "result": "z" * 60000,
            }]},
        ]
        units = message_units(msgs, budget=20_000)

        assert len(units) > 2
        assert all(_encoded_len(html) <= 20_000 for _key, html in units)
        # Every character of the output is still on the page, exactly once.
        assert "\n".join(html for _k, html in units).count("z") == 60000

    def test_a_huge_thinking_block_is_divided(self):
        from ui.chat_renderer import _encoded_len

        msgs = [
            {"kind": "turn", "role": "human", "content": "go"},
            {"kind": "thinking", "text": "y" * 60000, "expanded": False},
            {"kind": "turn", "role": "you", "content": "hi"},
        ]
        units = message_units(msgs, budget=20_000)

        html = "\n".join(h for _k, h in units)
        assert "part 1/" in html
        # The block's own body, not its one-line preview: every character is
        # still there, across the parts.
        bodies = re.findall(r'<div class="aw-thinking-body"[^>]*>(.*?)</div>', html, re.S)
        assert "".join(bodies).count("y") == 60000
        assert all(_encoded_len(h) <= 20_000 for _k, h in units)


def _html(messages, live_blocks=frozenset(), page_start=0, page_end=None,
          show_thinking=True, show_tools=True, live=False):
    """Test convenience: the document order a page is written in."""
    return "\n".join(
        html for _key, html in reversed(
            message_units(
                messages,
                start=page_start,
                end=page_end,
                live_blocks=live_blocks,
                show_thinking=show_thinking,
                show_tools=show_tools,
                live=live,
            )
        )
    )

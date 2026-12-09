"""Widget-level paging tests for ``ChatRenderer``.

The renderer hands one whole document to ``QWebEngineView.setHtml`` per
render, and Qt refuses a document whose percent-encoded data URL passes 2 MB.
That is why a page is *whatever fits the budget* rather than a count of
messages, and the tests here pin the properties that makes the budget safe:

* no page — and therefore no document — exceeds the budget;
* every message is on exactly one page: paging never drops content, however
  the transcript grows;
* a bubble too big for a page is divided across pages rather than discarded;
* the page on screen stays inside the transcript when the count changes, and
  a render asked for during a load waits for it.

These use a stub view: what is under test is the renderer's own decisions,
not Chromium's parsing.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.qt


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _StubPage:
    def __init__(self) -> None:
        self.js: list[str] = []

    def runJavaScript(self, js: str, *_args: object) -> None:
        self.js.append(js)


class _StubView:
    """Records setHtml calls instead of loading anything.

    A load stays in flight until the test finishes it with
    ``renderer._on_load_finished``, which is how Qt behaves for the duration
    of a load.
    """

    def __init__(self) -> None:
        self.documents: list[str] = []
        self._page = _StubPage()

    def setHtml(self, html: str, _base: object) -> None:
        self.documents.append(html)

    def page(self) -> _StubPage:
        return self._page


@pytest.fixture
def chat(qapp):
    from ui.chat_renderer import ChatRenderer

    renderer = ChatRenderer()
    # The real view's own initial load must not land in the middle of a test.
    real = renderer._view
    real.loadFinished.disconnect(renderer._on_load_finished)
    renderer._view = _StubView()
    renderer._page_loaded = True
    renderer._loading = False
    return renderer


def settle(chat) -> None:
    """Finish the in-flight load and any render queued behind it, as Qt would."""
    from PySide6.QtWidgets import QApplication

    for _ in range(20):
        if not chat._loading and not chat._render_again:
            return
        if chat._loading:
            chat._on_load_finished(True)
        QApplication.processEvents()
    raise AssertionError("renderer never settled")


def relax(chat) -> None:
    """Finish any pending load without demanding that one started."""
    from PySide6.QtWidgets import QApplication

    if chat._loading:
        chat._on_load_finished(True)
    QApplication.processEvents()


def page_bytes_for(chat, bubbles: int, size: int) -> int:
    """A budget that holds *bubbles* of *size* encoded bytes."""
    return chat._doc_overhead + bubbles * size + 1


def units_of(chat):
    """The packed pages, as the messages each one covers."""
    layout = chat._layout()
    return [[chat._units[u][0] for u in page] for page in layout]


# ═══════════════════════════════════════════════════════════════════
#  Packing
# ═══════════════════════════════════════════════════════════════════


class TestPagesArePackedToTheBudget:
    def test_no_page_exceeds_the_budget(self, chat):
        chat.configure(page_bytes=page_bytes_for(chat, 2, 4000))
        chat.begin_batch()
        for i in range(12):
            chat.add_turn("human", f"question {i} " + "x" * 3000)
            chat.add_turn("you", f"answer {i} " + "y" * 3000)
        chat.end_batch()

        budget = chat._content_budget()
        for page in chat._layout():
            assert sum(chat._units[u][2] for u in page) <= budget

    def test_every_message_is_on_the_pages(self, chat):
        """Paging never drops content, whatever the tool calls did to the size."""
        chat.configure(page_bytes=page_bytes_for(chat, 1, 4000))
        chat.begin_batch()
        for i in range(10):
            chat.add_turn("human", f"question {i} " + "x" * 3000)
            for call in range(3):
                cid = f"t{i}-{call}"
                chat.upsert_tool_event(cid, {
                    "event_type": "tool_call", "tool_call_id": cid,
                    "tool_name": "bash", "args": {"command": "ls"},
                })
                chat.upsert_tool_event(cid, {
                    "event_type": "tool_result", "tool_call_id": cid,
                    "tool_name": "bash", "result": "y" * 3000, "ok": True,
                })
            chat.add_turn("you", f"answer {i} " + "z" * 3000)
        chat.end_batch()

        # Pages are contiguous over the bubbles, and every bubble is in one.
        packed = [u for page in chat._layout() for u in page]
        assert packed == list(range(len(chat._units)))

        # Every turn has its text on the page its bubble landed on.
        page_html = "\n".join(html for _k, html, _s, _h in chat._units)
        for i in range(10):
            assert f"question {i}" in page_html
            assert f"answer {i}" in page_html

    def test_a_bubble_over_the_budget_is_divided_not_dropped(self, chat):
        """One turn with more tool output than a page holds."""
        budget = page_bytes_for(chat, 1, 3000)
        chat.configure(page_bytes=budget)
        chat.add_turn("human", "read everything")
        for call in range(10):
            cid = f"t{call}"
            chat.upsert_tool_event(cid, {
                "event_type": "tool_call", "tool_call_id": cid,
                "tool_name": "read", "args": {"path": f"/tmp/f{call}"},
            })
            chat.upsert_tool_event(cid, {
                "event_type": "tool_result", "tool_call_id": cid,
                "tool_name": "read", "result": f"body-of-{call} " + "y" * 3000,
                "ok": True,
            })
        chat.add_turn("you", "done")

        html = "\n".join(u[1] for u in chat._units)
        for call in range(10):
            assert f"body-of-{call}" in html, "a tool result was dropped"
        assert len(chat._layout()) > 2, "the split bubble did not make pages"
        assert "continued" in html

    def test_one_huge_result_is_divided_across_parts(self, chat):
        chat.configure(page_bytes=page_bytes_for(chat, 1, 20000))
        chat.add_turn("human", "dump the file")
        chat.upsert_tool_event("t1", {
            "event_type": "tool_call", "tool_call_id": "t1",
            "tool_name": "read", "args": {"path": "/tmp/big"},
        })
        body = "".join(f"line {i:05d}\n" for i in range(4000))
        chat.upsert_tool_event("t1", {
            "event_type": "tool_result", "tool_call_id": "t1",
            "tool_name": "read", "result": body, "ok": True,
        })
        chat.add_turn("you", "that was big")

        html = "\n".join(u[1] for u in chat._units)
        assert "part 1/" in html
        assert "part 2/" in html
        # Every byte of the result is there, in order, across the parts: the
        # bodies concatenated have to be the text that went in.
        import re

        bodies = re.findall(
            r'<div class="aw-tool-body">(.*?)</div>', html, re.S
        )
        assert "".join(bodies) == body

    def test_one_huge_reply_is_divided_across_parts(self, chat):
        """A reply's own text over the budget, with no tool call to move."""
        chat.configure(page_bytes=page_bytes_for(chat, 1, 20000))
        chat.add_turn("human", "tell me everything")
        body = "x" * 100_000
        chat.add_turn("you", body)

        html = "\n".join(u[1] for u in chat._units)
        assert "part 1/" in html
        assert "part 2/" in html
        # Every character of the reply is on the pages, exactly once.
        assert html.count("x") == len(body)

    def test_a_page_breaks_before_a_human_turn(self, chat):
        chat.configure(page_bytes=page_bytes_for(chat, 3, 3000))
        chat.begin_batch()
        for i in range(6):
            chat.add_turn("human", f"question {i} " + "x" * 2000)
            chat.add_turn("you", f"answer {i} " + "y" * 2000)
        chat.end_batch()

        roles = [
            chat._messages[page[0]].get("role")
            for page in units_of(chat)
            if page
        ]
        assert roles[0] == "human"
        assert all(role == "human" for role in roles[1:])


# ═══════════════════════════════════════════════════════════════════
#  The page on screen
# ═══════════════════════════════════════════════════════════════════


class TestWindowStaysInsideTheTranscript:
    def test_a_budget_change_keeps_the_window_on_a_page(self, chat):
        """Changing the budget changes the page count under the window.

        The end page used to be left behind, the range came back empty, and
        the user saw a cleared screen with no controls until they sent a
        message.
        """
        chat.configure(page_bytes=page_bytes_for(chat, 1, 3000))
        settle(chat)
        chat.begin_batch()
        for i in range(20):
            chat.add_turn("human", f"question {i} " + "x" * 3000)
            chat.add_turn("you", f"answer {i} " + "y" * 3000)
        chat.end_batch()
        settle(chat)
        assert chat._total_pages() > 10
        chat._page_index = chat._total_pages() - 1

        chat.configure(page_bytes=page_bytes_for(chat, 20, 3000))
        settle(chat)

        assert 0 <= chat._page_index < chat._total_pages()

    def test_clearing_the_transcript_leaves_a_valid_window(self, chat):
        chat.begin_batch()
        for i in range(12):
            chat.add_turn("human", f"question {i}")
        chat.end_batch()
        settle(chat)

        chat.clear()
        settle(chat)

        assert chat._page_index == 0
        assert chat._total_pages() == 1

    def test_a_live_turn_brings_the_page_back_to_the_newest(self, chat):
        chat.configure(page_bytes=page_bytes_for(chat, 1, 3000))
        settle(chat)
        chat.begin_batch()
        for i in range(4):
            chat.add_turn("human", f"question {i} " + "x" * 3000)
            chat.add_turn("you", f"answer {i} " + "y" * 3000)
        chat.end_batch()
        settle(chat)
        chat._page_index = 0

        chat.set_turn_live(True)
        chat._render()
        settle(chat)

        assert chat._page_index == chat._total_pages() - 1

    def test_reading_back_is_not_undone_by_a_render(self, chat):
        chat.configure(page_bytes=page_bytes_for(chat, 1, 3000))
        settle(chat)
        chat.begin_batch()
        for i in range(4):
            chat.add_turn("human", f"question {i} " + "x" * 3000)
            chat.add_turn("you", f"answer {i} " + "y" * 3000)
        chat.end_batch()
        settle(chat)
        chat._page_index = 1

        chat._render()
        settle(chat)

        assert chat._page_index == 1


# ═══════════════════════════════════════════════════════════════════
#  Tool cards are written into the page, not rendered with it
# ═══════════════════════════════════════════════════════════════════


class TestToolCardsAreWrittenNotRendered:
    """A tool call, its output and its result all used to rebuild the whole
    document.  Measured on a 20-call turn: 19 page loads in 2.8 s, each one
    hiding the transcript until it was ready - the flashing.  They now write
    the card into the page."""

    def _call(self, chat, cid, result=None):
        chat.upsert_tool_event(cid, {
            "event_type": "tool_call", "tool_call_id": cid,
            "tool_name": "bash", "args": {"command": f"step {cid}"},
        })
        for i in range(3):
            chat.upsert_tool_event(cid, {
                "event_type": "tool_update", "tool_call_id": cid,
                "partial_result": f"out {cid}.{i}\n",
            })
        if result:
            chat.upsert_tool_event(cid, {
                "event_type": "tool_result", "tool_call_id": cid,
                "tool_name": "bash", "result": result, "ok": True,
            })

    def test_a_tool_lifecycle_does_not_reload_the_page(self, chat):
        chat.add_turn("you", "starting")
        settle(chat)
        before = len(chat._view.documents)

        self._call(chat, "c1", result="done 1")
        self._call(chat, "c2")
        settle(chat)

        assert len(chat._view.documents) == before, "no render for a tool call"
        js = "\n".join(chat._view.page().js)
        assert "thalamusUpsertTool" in js
        assert "thalamusUpdateTool" in js

    def test_tools_join_the_trailing_agent_work_bubble(self, chat):
        """One bubble for the turn's work, not one per tool call."""
        import re

        chat.begin_batch()
        chat.add_turn("human", "go")
        chat.add_thinking("thinking it over")
        for i in range(3):
            cid = f"c{i}"
            chat.upsert_tool_event(cid, {
                "event_type": "tool_call", "tool_call_id": cid,
                "tool_name": "bash", "args": {"command": "ls"},
            })
            chat.upsert_tool_event(cid, {
                "event_type": "tool_result", "tool_call_id": cid,
                "tool_name": "bash", "result": "ok", "ok": True,
            })
        chat.end_batch()

        html = "\n".join(u[1] for u in chat._units)
        titles = re.findall(r"agent-work-title[^>]*>([^<]*)", html)
        assert titles == ["Agent work (4)"]


class TestTheLoadedPageKeepsToItself:
    """The load-time card sync writes into the page on screen.  It used to take
    the newest cards of the whole transcript, so page 1 of a 24-page session
    showed the last page's cards."""

    def _transcript(self, chat):
        chat.configure(page_bytes=page_bytes_for(chat, 1, 4000))
        settle(chat)
        chat.begin_batch()
        for i in range(3):
            chat.add_turn("human", f"q{i} " + "x" * 3000)
            cid = f"old{i}"
            chat.upsert_tool_event(cid, {
                "event_type": "tool_call", "tool_call_id": cid,
                "tool_name": "bash", "args": {"command": f"s{i}"},
            })
            chat.upsert_tool_event(cid, {
                "event_type": "tool_result", "tool_call_id": cid,
                "tool_name": "bash", "result": f"done {i}", "ok": True,
            })
            chat.add_turn("you", f"a{i} " + "y" * 3000)
        chat.end_batch()
        settle(chat)

    def test_an_older_page_gets_no_cards_from_the_end(self, chat):
        self._transcript(chat)
        assert chat._total_pages() > 2
        chat._on_navigate_page(0)
        settle(chat)
        chat._view.page().js.clear()

        chat._sync_tool_cards()

        assert chat._view.page().js == [], "an older page must not be touched"

    def test_the_live_page_gets_its_own_cards(self, chat):
        self._transcript(chat)
        chat.set_turn_live(True)
        chat.upsert_tool_event("live", {
            "event_type": "tool_call", "tool_call_id": "live",
            "tool_name": "bash", "args": {"command": "make"},
        })
        settle(chat)
        assert chat._page_index == chat._total_pages() - 1
        chat._view.page().js.clear()

        chat._sync_tool_cards()

        emitted = "\n".join(chat._view.page().js)
        assert "tool-live" in emitted
        assert "tool-old2" not in emitted, "another page's card"


class TestTheBudgetIsAHardBound:
    def test_a_lower_budget_re_splits_what_was_built(self, chat):
        """Bubbles are divided to the budget they were built under."""
        from ui.chat_renderer import _MAX_PAGE_BYTES

        chat.configure(page_bytes=_MAX_PAGE_BYTES)
        relax(chat)
        chat.add_turn("human", "read it")
        chat.upsert_tool_event("t1", {
            "event_type": "tool_call", "tool_call_id": "t1",
            "tool_name": "read", "args": {"path": "/tmp/big"},
        })
        chat.upsert_tool_event("t1", {
            "event_type": "tool_result", "tool_call_id": "t1",
            "tool_name": "read", "result": "z" * 300_000, "ok": True,
        })
        chat.add_turn("you", "that was big")
        assert max(u[2] for u in chat._units) > 100_000

        chat.configure(page_bytes=64 * 1024)

        budget = chat._content_budget()
        for page in chat._layout():
            assert sum(chat._units[u][2] for u in page) <= budget

    def test_a_stored_budget_above_the_ceiling_is_clamped(self, qapp):
        from PySide6.QtCore import QSettings

        from ui.chat_renderer import ChatRenderer, _MAX_PAGE_BYTES

        settings = QSettings("llm-thalamus", "llm-thalamus")
        settings.setValue("renderer/page_bytes", 5_000_000)
        settings.sync()
        try:
            renderer = ChatRenderer()
            assert renderer._page_bytes == _MAX_PAGE_BYTES
        finally:
            settings.remove("renderer/page_bytes")
            settings.sync()


# ═══════════════════════════════════════════════════════════════════
#  A reply is formatted as it arrives
# ═══════════════════════════════════════════════════════════════════


class TestParagraphsFormatAsTheyArrive:
    """A streaming reply used to be plain text until the turn ended, then
    reflowed into markdown in one go.  A paragraph handed over once it ends
    keeps the text being written plain and everything before it formatted."""

    def test_a_finished_paragraph_goes_over_formatted(self, chat):
        chat.begin_block(7, 0, "reply")
        chat.append_block_delta(7, 0, "reply", "hello *there*")
        assert any("thalamusAppendAssistantDelta" in js
                   for js in chat._view.page().js)

        chat._view.page().js.clear()
        chat.append_block_delta(7, 0, "reply", "\n\nnext para")

        emitted = "\n".join(chat._view.page().js)
        assert "thalamusAppendRich" in emitted
        assert "<em>there</em>" in emitted, "the paragraph was not formatted"
        assert "next para" in emitted, "the text in progress must stay"

    def test_a_delta_inside_a_paragraph_stays_plain(self, chat):
        chat.begin_block(7, 0, "reply")
        chat.append_block_delta(7, 0, "reply", "one *two")
        chat._view.page().js.clear()

        chat.append_block_delta(7, 0, "reply", "* three")

        emitted = "\n".join(chat._view.page().js)
        assert "thalamusAppendAssistantDelta" in emitted
        assert "thalamusAppendRich" not in emitted

    def test_a_loaded_page_gets_the_whole_block(self, chat):
        chat.begin_block(7, 0, "reply")
        chat.append_block_delta(7, 0, "reply", "para one\n\nstill writing")

        chat._view.page().js.clear()
        chat._on_load_finished(True)

        emitted = "\n".join(chat._view.page().js)
        assert "thalamusSetBlock" in emitted
        assert "<p>para one</p>" in emitted
        assert "still writing" in emitted


# ═══════════════════════════════════════════════════════════════════
#  One load at a time
# ═══════════════════════════════════════════════════════════════════


class TestOneLoadAtATime:
    def test_a_render_during_a_load_waits_for_it(self, chat):
        chat.add_turn("you", "reply")
        started = len(chat._view.documents)
        assert started == 1
        assert chat._loading is True

        chat.add_turn("you", "another reply")
        chat.add_turn("you", "and another")

        assert len(chat._view.documents) == started, "no load may cancel another"
        assert chat._render_again is True

    def test_the_queued_render_runs_when_the_load_lands(self, chat):
        chat.add_turn("you", "reply")
        before = len(chat._view.documents)

        chat.add_turn("you", "queued")
        settle(chat)

        assert len(chat._view.documents) == before + 1
        assert chat._render_again is False
        assert chat._loading is False

    def test_a_failed_load_is_reported_and_does_not_wedge_the_renderer(
        self, chat, capsys
    ):
        chat.add_turn("you", "reply")

        chat._on_load_finished(False)

        assert chat._loading is False
        assert chat._page_loaded is False
        assert "page load failed" in capsys.readouterr().err

"""Widget-level paging tests for ``ChatRenderer``.

The renderer hands one whole document to ``QWebEngineView.setHtml`` per
render, and Qt refuses a document whose percent-encoded data URL passes 2 MB.
Two failures follow from that and are pinned here:

* a window left pointing past the last page renders no messages and no
  controls at all, and only a new user turn moves it back;
* renders delivered faster than a page loads cancel each other, so the
  document on screen stops advancing while a tool streams.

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


class TestWindowStaysInsideTheTranscript:
    def test_page_size_change_keeps_the_window_on_a_page(self, chat):
        """Raising messages-per-page shrinks the page count under the window.

        The end page used to be left behind, the visible range came back
        empty, and the user saw a cleared screen with no controls until they
        sent a message.
        """
        chat.configure(page_size=5, pages_displayed=1)
        settle(chat)
        chat.begin_batch()
        for i in range(40):
            chat.add_turn("human", f"question {i}")
            chat.add_turn("you", f"answer {i}")
        chat.end_batch()
        settle(chat)
        assert chat._visible_page_indices() == [7]

        chat.configure(page_size=10, pages_displayed=1)
        settle(chat)

        assert chat._total_pages() == 4
        assert chat._display_end_page == 3
        assert chat._visible_page_indices() == [3]

    def test_clearing_the_transcript_leaves_a_valid_window(self, chat):
        chat.begin_batch()
        for i in range(12):
            chat.add_turn("human", f"question {i}")
        chat.end_batch()
        settle(chat)

        chat.clear()
        settle(chat)

        assert chat._display_end_page == 0
        assert chat._visible_page_indices() == [0]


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

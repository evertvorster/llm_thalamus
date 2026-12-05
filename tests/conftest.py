"""pytest configuration for llm-thalamus tests.

Tests requiring Qt run with QT_QPA_PLATFORM=offscreen (set in pyproject.toml
or via pytest.ini).  Pure-function tests in test_chat_renderer.py and
test_pi_bridge.py need no display.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

# pytest-qt probes PyQt6, PyQt5, PySide6, PySide2 in that order.  This project
# only ever uses PySide6, so name it rather than let the probe decide.
os.environ.setdefault("PYTEST_QT_API", "pyside6")

# ── Settings isolation ────────────────────────────────────────────

# The renderer persists pagination and zoom through QSettings("llm-thalamus",
# "llm-thalamus"), which resolves to the user's real config file.  A test that
# calls ``ChatRenderer.configure()`` therefore rewrites the settings Evert is
# using — it did, from 2026-11-22 until this fixture existed.  Point QSettings
# at a throwaway directory before anything constructs one.
_SETTINGS_ENV = "XDG_CONFIG_HOME"

_isolation_dir = None


@pytest.fixture(scope="session", autouse=True)
def _isolate_qsettings():
    global _isolation_dir
    import tempfile

    from PySide6.QtCore import QSettings

    _isolation_dir = Path(tempfile.mkdtemp(prefix="llm-thalamus-test-config-"))
    previous = os.environ.get(_SETTINGS_ENV)
    os.environ[_SETTINGS_ENV] = str(_isolation_dir)  # subprocesses too
    QSettings.setPath(
        QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(_isolation_dir)
    )
    yield
    if previous is None:
        os.environ.pop(_SETTINGS_ENV, None)
    else:
        os.environ[_SETTINGS_ENV] = previous


# ── Qt teardown ───────────────────────────────────────────────────

@pytest.fixture(scope="session", autouse=True)
def _delete_widgets_before_exit():
    """Delete the Qt widgets the tests built, before PySide6's own cleanup runs.

    At interpreter exit PySide6 walks every Python-owned Qt object and calls into
    each one.  A widget whose C++ half is already gone makes that walk segfault,
    so the suite exits 139 *after* reporting all tests passed — which is exactly
    the number a CI gate reads.  Deleting the top-level widgets here (their
    children go with them) makes the exit code mean what it says.
    """
    yield
    try:
        import shiboken6
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return
    app = QApplication.instance()
    if app is None:
        return
    for widget in app.topLevelWidgets():
        if shiboken6.isValid(widget):
            widget.close()
            shiboken6.delete(widget)


# ── Renderer test helpers ─────────────────────────────────────────

def make_turn(role: str, content: str, **kw: Any) -> dict[str, Any]:
    """Build a turn message dict."""
    msg: dict[str, Any] = {"kind": "turn", "role": role, "content": content}
    msg.update(kw)
    return msg


def make_thinking(text: str = "", expanded: bool = False) -> dict[str, Any]:
    """Build a thinking message dict."""
    return {"kind": "thinking", "text": text, "expanded": expanded}


def make_tool_stack(stack_id: str, items: list[dict] | None = None) -> dict[str, Any]:
    """Build a tool_stack message dict."""
    return {"kind": "tool_stack", "stack_id": stack_id, "items": items or []}


def make_tool_item(
    tool_call_id: str = "",
    tool_name: str = "bash",
    args: dict | None = None,
    status: str = "",
    result: str = "",
    error: str = "",
    tool_kind: str | None = None,
) -> dict[str, Any]:
    """Build a tool_stack item dict."""
    item: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
    }
    if args is not None:
        item["args"] = args
    if status:
        item["status"] = status
    if result:
        item["result"] = result
    if error:
        item["error"] = error
    if tool_kind:
        item["tool_kind"] = tool_kind
    return item


@pytest.fixture
def sample_turns() -> list[dict[str, Any]]:
    """A short realistic message sequence for rendering tests."""
    return [
        make_turn("human", "Hello!"),
        make_turn("you", "Hi there! How can I help?"),
        make_turn("human", "What's in this image?"),
    ]


@pytest.fixture
def sample_agent_work() -> list[dict[str, Any]]:
    """Message sequence with thinking and tool stacks between turns."""
    return [
        make_turn("human", "List files"),
        make_thinking("Let me check the current directory…"),
        make_tool_stack("s1", [
            make_tool_item("t1", "bash", {"command": "ls -la"}, "ok", "total 42\n-rw-r--r-- 1 …"),
        ]),
        make_turn("you", "Here are the files:"),
        make_turn("human", "Read that file"),
        make_thinking("Opening file…"),
        make_tool_stack("s2", [
            make_tool_item("t2", "read", {"path": "/tmp/test.txt"}, "ok", "file content"),
        ]),
        make_turn("you", "Here's the content:"),
    ]

"""Unit tests for the six coding-agent tools and preview_change."""

from __future__ import annotations

import asyncio
import inspect
import shutil
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from yantra.tools import coding_tools
from yantra.tools.coding_tools import build_coding_tools, preview_change
from yantra.tools.local_sandbox import LocalSandbox
from yantra.tools.policy import ToolRiskLevel
from yantra.tools.workspace import WorkspaceRoot

OWNER = uuid4()


def _root(path: Path) -> WorkspaceRoot:
    path.mkdir(parents=True, exist_ok=True)
    return WorkspaceRoot.open(path, owner_id=OWNER)


def _tools(root: WorkspaceRoot, *, enabled_sandbox: bool = False) -> dict[str, Any]:
    sandbox = LocalSandbox(Path(root.canonical_path), enabled=enabled_sandbox)
    return {tool.name: tool for tool in build_coding_tools(root, sandbox=sandbox)}


def _call(tool: Any, arguments: dict[str, Any]) -> Any:
    validated = tool.validate_input(arguments)
    executor = tool.executor
    assert executor is not None
    result = executor(validated)
    if inspect.isawaitable(result):
        return asyncio.run(result)
    return result


def _ws(tmp_path: Path) -> Path:
    return tmp_path / "ws"


# ---------------------------------------------------------------------------
# Tool metadata.
# ---------------------------------------------------------------------------


def test_tool_names_scopes_and_risk(tmp_path: Path) -> None:
    tools = _tools(_root(_ws(tmp_path)))
    assert set(tools) == {"read", "write", "edit", "glob", "grep", "shell"}
    expected = {
        "read": ("filesystem.read", ToolRiskLevel.LOW),
        "glob": ("filesystem.read", ToolRiskLevel.LOW),
        "grep": ("filesystem.read", ToolRiskLevel.LOW),
        "write": ("filesystem.write", ToolRiskLevel.MEDIUM),
        "edit": ("filesystem.write", ToolRiskLevel.MEDIUM),
        "shell": ("workspace.execute", ToolRiskLevel.HIGH),
    }
    for name, (scope, risk) in expected.items():
        tool = tools[name]
        assert tool.permission_scopes == frozenset({scope})
        assert tool.risk_level == risk
        assert tool.owner_id == OWNER
    for name in ("read", "glob", "grep"):
        assert tools[name].side_effect.value == "read_only"
    assert tools["grep"].execution_mode.value == "async"
    assert tools["shell"].execution_mode.value == "async"
    assert tools["read"].execution_mode.value == "sync"


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def test_read_numbers_lines_and_reports_more(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws).mkdir()
    (ws / "f.txt").write_text("a\nb\nc\nd\n", encoding="utf-8")
    tool = _tools(_root(ws))["read"]
    out = _call(tool, {"path": "f.txt", "offset": 2, "limit": 2})
    assert out.ok is True
    assert out.content == "2: b\n3: c"
    assert out.total_lines == 4
    assert out.has_more is True
    assert "1 more lines" in (out.note or "")
    assert "offset=4" in (out.note or "")
    tail = _call(tool, {"path": "f.txt", "offset": 10})
    assert tail.ok is True
    assert tail.content == ""
    assert tail.has_more is False
    assert "past the end" in (tail.note or "")


def test_read_normalises_dot_and_absolute_paths(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "x.txt").write_text("hello\n", encoding="utf-8")
    tool = _tools(_root(ws))["read"]
    assert _call(tool, {"path": "./sub/x.txt"}).content == "1: hello"
    absolute = _call(tool, {"path": str(ws / "sub" / "x.txt")})
    assert absolute.ok is True
    assert absolute.path == "sub/x.txt"


def test_read_refuses_binary_and_outside_paths(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "bin.dat").write_bytes(b"\x00\x01\x02")
    tool = _tools(_root(ws))["read"]
    binary = _call(tool, {"path": "bin.dat"})
    assert binary.ok is False
    assert "binary" in (binary.error or "")
    outside = _call(tool, {"path": str(tmp_path / "other.txt")})
    assert outside.ok is False
    assert "outside" in (outside.error or "")
    escape = _call(tool, {"path": "../other.txt"})
    assert escape.ok is False
    assert "escapes" in (escape.error or "")
    missing = _call(tool, {"path": "missing.txt"})
    assert missing.ok is False
    assert missing.error


def test_read_caps_total_size_and_cuts_long_lines(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "wide.txt").write_text("\n".join("x" * 400 for _ in range(2000)) + "\n", encoding="utf-8")
    tool = _tools(_root(ws))["read"]
    out = _call(tool, {"path": "wide.txt"})
    assert out.ok is True
    assert out.total_lines == 2000
    assert out.has_more is True
    assert len(out.content or "") <= 100_000
    assert out.end_line is not None and out.end_line < 2000
    assert f"offset={out.end_line + 1}" in (out.note or "")
    long_line = "a" * 2500
    (ws / "long.txt").write_text(long_line + "\n", encoding="utf-8")
    cut = _call(tool, {"path": "long.txt"})
    assert cut.ok is True
    assert cut.content == "1: " + "a" * 2000 + " [line cut]"


def test_read_splits_on_newline_only_and_strips_one_cr(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "lines.txt").write_bytes(b"a\x0bb\r\nsecond\r\n")
    tool = _tools(_root(ws))["read"]
    out = _call(tool, {"path": "lines.txt"})
    assert out.ok is True
    assert out.total_lines == 2
    assert out.content == "1: a\x0bb\n2: second"


def test_grep_refuses_symlinked_path_components(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "passwd").write_text("root:x:0:0\n", encoding="utf-8")
    (ws / "link").symlink_to(outside, target_is_directory=True)
    tool = _tools(_root(ws))["grep"]
    through = _call(tool, {"pattern": "root", "path": "link/passwd"})
    assert through.ok is False
    assert through.error == "path goes through a symbolic link"
    folder = _call(tool, {"pattern": "root", "path": "link"})
    assert folder.ok is False
    assert folder.error == "path goes through a symbolic link"


def test_grep_total_output_cap(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "many.txt").write_text(("needle " + "x" * 320 + "\n") * 500, encoding="utf-8")
    tool = _tools(_root(ws))["grep"]
    out = _call(tool, {"pattern": "needle", "limit": 1000})
    assert out.ok is True
    assert out.truncated is True
    assert sum(len(match) for match in out.matches) <= 100_000
    assert len(out.matches) < 500


def test_glob_total_output_cap(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    for index in range(420):
        name = f"{index:03d}" + "x" * 240 + ".txt"
        (ws / name).write_text("x", encoding="utf-8")
    tool = _tools(_root(ws))["glob"]
    out = _call(tool, {"pattern": "*.txt", "limit": 1000})
    assert out.ok is True
    assert out.truncated is True
    assert sum(len(match) for match in out.matches) <= 100_000
    assert len(out.matches) < 420


def test_grep_slow_regex_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "slow.txt").write_text("a" * 40 + "!\n", encoding="utf-8")
    tool = _tools(_root(ws))["grep"]
    monkeypatch.setattr(coding_tools, "GREP_TIMEOUT_SECONDS", 1.0)

    async def scenario() -> tuple[Any, int]:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                await asyncio.sleep(0.02)
                ticks += 1

        tick_task = asyncio.create_task(ticker())
        validated = tool.validate_input({"pattern": "(a+)+$"})
        executor = tool.executor
        assert executor is not None
        out = await executor(validated)
        stop.set()
        await tick_task
        return out, ticks

    out, ticks = asyncio.run(scenario())
    assert out.ok is True
    assert out.timed_out is True
    assert ticks >= 5


# ---------------------------------------------------------------------------
# write and edit
# ---------------------------------------------------------------------------


def test_write_creates_parents_and_replaces(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    tool = _tools(_root(ws))["write"]
    created = _call(tool, {"path": "a/b/c.txt", "content": "one"})
    assert created.ok is True
    assert created.created is True
    assert created.bytes_written == 3
    assert (ws / "a/b/c.txt").read_text(encoding="utf-8") == "one"
    replaced = _call(tool, {"path": "a/b/c.txt", "content": "two"})
    assert replaced.ok is True
    assert replaced.created is False
    assert (ws / "a/b/c.txt").read_text(encoding="utf-8") == "two"


def test_write_refuses_outside_absolute_and_symlink_escape(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "keep.txt").write_text("original", encoding="utf-8")
    (ws / "link").symlink_to(outside_dir, target_is_directory=True)
    (ws / "filelink.txt").symlink_to(outside_dir / "keep.txt")
    tool = _tools(_root(ws))["write"]
    absolute = _call(tool, {"path": str(tmp_path / "evil.txt"), "content": "x"})
    assert absolute.ok is False
    assert not (tmp_path / "evil.txt").exists()
    dir_escape = _call(tool, {"path": "link/evil.txt", "content": "x"})
    assert dir_escape.ok is False
    assert not (outside_dir / "evil.txt").exists()
    file_escape = _call(tool, {"path": "filelink.txt", "content": "x"})
    assert file_escape.ok is False
    assert (outside_dir / "keep.txt").read_text(encoding="utf-8") == "original"


def test_edit_unique_replace_all_and_mismatch_messages(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "f.txt").write_text("a b a", encoding="utf-8")
    tool = _tools(_root(ws))["edit"]
    multiple = _call(tool, {"path": "f.txt", "old_text": "a", "new_text": "x"})
    assert multiple.ok is False
    assert "matches 2 times" in (multiple.error or "")
    assert "replace_all=True" in (multiple.error or "")
    zero = _call(tool, {"path": "f.txt", "old_text": "zzz", "new_text": "x"})
    assert zero.ok is False
    assert "not found" in (zero.error or "")
    replaced = _call(tool, {"path": "f.txt", "old_text": "a", "new_text": "x", "replace_all": True})
    assert replaced.ok is True
    assert replaced.replacements == 2
    assert (ws / "f.txt").read_text(encoding="utf-8") == "x b x"
    unique = _call(tool, {"path": "f.txt", "old_text": "b", "new_text": "y"})
    assert unique.ok is True
    assert unique.replacements == 1
    assert (ws / "f.txt").read_text(encoding="utf-8") == "x y x"
    missing = _call(tool, {"path": "nope.txt", "old_text": "a", "new_text": "b"})
    assert missing.ok is False


# ---------------------------------------------------------------------------
# glob and grep
# ---------------------------------------------------------------------------


def test_glob_skips_excluded_dirs_and_symlinks_and_limits(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "src").mkdir(parents=True)
    (ws / "node_modules").mkdir()
    (ws / ".git").mkdir()
    (ws / "src" / "a.py").write_text("x", encoding="utf-8")
    (ws / "src" / "b.py").write_text("x", encoding="utf-8")
    (ws / "root.py").write_text("x", encoding="utf-8")
    (ws / "node_modules" / "bad.py").write_text("x", encoding="utf-8")
    (ws / ".git" / "bad.py").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "out.py").write_text("x", encoding="utf-8")
    (ws / "linked").symlink_to(outside, target_is_directory=True)
    tool = _tools(_root(ws))["glob"]
    all_py = _call(tool, {"pattern": "**/*.py"})
    assert all_py.ok is True
    assert set(all_py.matches) == {"root.py", "src/a.py", "src/b.py"}
    limited = _call(tool, {"pattern": "**/*.py", "limit": 2})
    assert limited.ok is True
    assert len(limited.matches) == 2
    assert limited.truncated is True
    root_only = _call(tool, {"pattern": "*.py"})
    assert root_only.matches == ("root.py",)


def test_grep_matches_format_cut_and_filters(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "src").mkdir(parents=True)
    (ws / "node_modules").mkdir()
    (ws / "src" / "a.txt").write_text("needle first\nneedle " + "x" * 500 + "\n", encoding="utf-8")
    (ws / "src" / "binary.bin").write_bytes(b"needle\x00binary")
    (ws / "node_modules" / "skip.txt").write_text("needle", encoding="utf-8")
    (ws / "big.txt").write_bytes(b"needle\n" + b"a" * (2 * 1024 * 1024 + 10))
    tool = _tools(_root(ws))["grep"]
    out = _call(tool, {"pattern": "needle"})
    assert out.ok is True
    assert out.matches[0] == "src/a.txt:1: needle first"
    second = out.matches[1]
    assert second.startswith("src/a.txt:2: ")
    text = second.split(": ", 1)[1]
    assert len(text) == 300
    assert len(out.matches) == 2
    assert all("node_modules" not in match for match in out.matches)
    assert all("binary" not in match for match in out.matches)
    assert all("big.txt" not in match for match in out.matches)


def test_grep_glob_filter_bad_regex_and_limit(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "one.py").write_text("needle\n", encoding="utf-8")
    (ws / "src" / "two.md").write_text("needle\n", encoding="utf-8")
    tool = _tools(_root(ws))["grep"]
    filtered = _call(tool, {"pattern": "needle", "glob": "*.py"})
    assert filtered.ok is True
    assert filtered.matches == ("src/one.py:1: needle",)
    bad = _call(tool, {"pattern": "("})
    assert bad.ok is False
    assert "invalid regular expression" in (bad.error or "")
    limited = _call(tool, {"pattern": "needle", "limit": 1})
    assert limited.ok is True
    assert len(limited.matches) == 1
    assert limited.truncated is True
    missing = _call(tool, {"pattern": "needle", "path": "missing"})
    assert missing.ok is True
    assert missing.matches == ()


def test_grep_timeout_returns_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    (ws / "a.txt").write_text("needle\n", encoding="utf-8")
    tool = _tools(_root(ws))["grep"]
    monkeypatch.setattr(coding_tools, "GREP_TIMEOUT_SECONDS", 0.0)
    out = _call(tool, {"pattern": "needle"})
    assert out.ok is True
    assert out.timed_out is True
    assert "stopped after" in (out.note or "")


# ---------------------------------------------------------------------------
# preview_change
# ---------------------------------------------------------------------------


def test_preview_change_write_edit_and_no_mutation(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    root = _root(ws)
    new_diff = preview_change(root, "write", {"path": "note.txt", "content": "hi\n"})
    assert new_diff is not None
    assert new_diff.startswith("--- /dev/null")
    assert "+++ b/note.txt" in new_diff
    assert "+hi" in new_diff
    assert not (ws / "note.txt").exists()
    (ws / "note.txt").write_text("old\n", encoding="utf-8")
    mod_diff = preview_change(root, "write", {"path": "note.txt", "content": "new\n"})
    assert mod_diff is not None
    assert "--- a/note.txt" in mod_diff
    assert "-old" in mod_diff and "+new" in mod_diff
    edit_diff = preview_change(
        root, "edit", {"path": "note.txt", "old_text": "old", "new_text": "changed"}
    )
    assert edit_diff is not None
    assert "-old" in edit_diff and "+changed" in edit_diff
    assert (ws / "note.txt").read_text(encoding="utf-8") == "old\n"


def test_preview_change_returns_none_for_other_or_invalid(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    root = _root(ws)
    assert preview_change(root, "read", {"path": "x"}) is None
    assert preview_change(root, "write", {"path": "x.txt"}) is None
    assert preview_change(root, "write", {"path": "../x.txt", "content": "x"}) is None
    assert (
        preview_change(root, "edit", {"path": "missing.txt", "old_text": "a", "new_text": "b"})
        is None
    )
    (ws / "f.txt").write_text("a a", encoding="utf-8")
    assert preview_change(root, "edit", {"path": "f.txt", "old_text": "a", "new_text": "b"}) is None


# ---------------------------------------------------------------------------
# shell without a sandbox
# ---------------------------------------------------------------------------


def test_shell_disabled_runs_directly_with_exit_code_and_combined_output(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    root = _root(ws)
    tool = _tools(root)["shell"]
    out = _call(tool, {"command": "echo out; echo err >&2; exit 3"})
    assert out.ok is False
    assert out.exit_code == 3
    assert out.error == "exit code 3"
    assert "out" in out.output and "err" in out.output
    assert out.sandboxed is False
    assert out.timed_out is False
    ok = _call(tool, {"command": "pwd"})
    assert ok.ok is True
    assert ok.exit_code == 0
    assert ok.output.strip() == root.canonical_path


def test_shell_output_keeps_head_and_tail_with_cut_note(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    tool = _tools(_root(ws))["shell"]
    out = _call(tool, {"command": "head -c 50000 /dev/zero | tr '\\0' a"})
    assert out.ok is True
    assert "output cut" in out.output
    assert out.output.startswith("a" * 100)
    assert out.output.endswith("a" * 100)
    assert len(out.output) < 35_000


def test_shell_timeout_and_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path)
    tool = _tools(_root(ws))["shell"]
    timed = _call(tool, {"command": "sleep 5", "timeout_seconds": 0.2})
    assert timed.timed_out is True
    assert timed.ok is False
    assert "timed out" in (timed.error or "")
    monkeypatch.setattr(coding_tools, "MAX_SHELL_TIMEOUT_SECONDS", 0.2)
    capped = _call(tool, {"command": "sleep 5", "timeout_seconds": 500})
    assert capped.timed_out is True


def test_shell_sandbox_status_probe_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    root = _root(ws)
    sandbox = LocalSandbox(ws, enabled=False)
    original_status = sandbox.status

    def slow_status() -> Any:
        time.sleep(0.2)
        return original_status()

    monkeypatch.setattr(sandbox, "status", slow_status)
    tool = {tool.name: tool for tool in build_coding_tools(root, sandbox=sandbox)}["shell"]

    async def scenario() -> tuple[Any, int]:
        ticks = 0
        stop = asyncio.Event()

        async def ticker() -> None:
            nonlocal ticks
            while not stop.is_set():
                await asyncio.sleep(0.02)
                ticks += 1

        tick_task = asyncio.create_task(ticker())
        validated = tool.validate_input({"command": "echo hi"})
        executor = tool.executor
        assert executor is not None
        out = await executor(validated)
        stop.set()
        await tick_task
        return out, ticks

    out, ticks = asyncio.run(scenario())
    assert out.ok is True
    assert ticks >= 5


def test_shell_refuses_when_sandbox_enabled_but_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _ws(tmp_path)
    ws.mkdir()
    root = _root(ws)
    real_which = shutil.which

    def fake_which(name: str) -> str | None:
        if name == "bwrap":
            return None
        return real_which(name)

    monkeypatch.setattr("yantra.tools.local_sandbox.shutil.which", fake_which)
    sandbox = LocalSandbox(ws, enabled=True)
    tools = {tool.name: tool for tool in build_coding_tools(root, sandbox=sandbox)}
    out = _call(tools["shell"], {"command": "touch marker.txt"})
    assert out.ok is False
    assert out.sandboxed is False
    assert "sandbox unavailable" in (out.error or "")
    assert not (ws / "marker.txt").exists()

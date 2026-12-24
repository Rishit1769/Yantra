"""In-process coding-agent tools: read, write, edit, glob, grep and shell.

All paths are workspace-relative after normalisation (``./x`` and absolute
paths inside the workspace are accepted). Expected failures are returned as
normal output models with ``ok=False`` and a helpful ``error`` so the model can
correct itself; they never raise. The shell always runs through
``LocalSandbox`` and refuses to run if the sandbox is enabled but unavailable.
"""

from __future__ import annotations

import asyncio
import codecs
import difflib
import errno
import json
import os
import re
import signal
import sys
from collections.abc import Mapping
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic import ValidationError as PydanticValidationError

from yantra.tools._grep_worker import (
    check_no_symlink_components,
    iter_workspace_files,
    match_segments,
    split_lines,
    split_pattern,
)
from yantra.tools.base import ExecutionMode, SideEffect, ToolDefinition
from yantra.tools.local_sandbox import LocalSandbox
from yantra.tools.policy import ToolRiskLevel
from yantra.tools.workspace import (
    WorkspaceError,
    WorkspaceNotFoundError,
    WorkspaceRoot,
    WorkspaceWriteMode,
    normalize_relative_path,
)

READ_TOOL_NAME: Final = "read"
WRITE_TOOL_NAME: Final = "write"
EDIT_TOOL_NAME: Final = "edit"
GLOB_TOOL_NAME: Final = "glob"
GREP_TOOL_NAME: Final = "grep"
SHELL_TOOL_NAME: Final = "shell"

FILESYSTEM_READ_SCOPE: Final = "filesystem.read"
FILESYSTEM_WRITE_SCOPE: Final = "filesystem.write"
WORKSPACE_EXECUTE_SCOPE: Final = "workspace.execute"

MAX_SHELL_TIMEOUT_SECONDS: Final = 600.0
GREP_TIMEOUT_SECONDS: Final = 10.0

_MAX_PATH_LENGTH: Final = 4096
_MAX_READ_LINE_CHARS: Final = 2000
_MAX_TOOL_TEXT_CHARS: Final = 100_000

_SHELL_HEAD_CHARS: Final = 10_000
_SHELL_TAIL_CHARS: Final = 20_000
_READ_CHUNK_BYTES: Final = 65_536
_KILL_WAIT_SECONDS: Final = 5.0
_DRAIN_SECONDS: Final = 2.0
_OUTPUT_MODEL_BYTES: Final = 262_144


class _ToolError(Exception):
    """Expected, user-correctable tool failure."""


# ---------------------------------------------------------------------------
# Input and output models.
# ---------------------------------------------------------------------------


class ReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1, max_length=_MAX_PATH_LENGTH)
    offset: int = Field(default=1, ge=1, description="1-based first line to return.")
    limit: int = Field(default=2000, ge=1, le=10_000, description="Maximum lines to return.")


class ReadOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    path: str | None = None
    content: str | None = None
    offset: int = 1
    start_line: int | None = None
    end_line: int | None = None
    total_lines: int | None = None
    has_more: bool = False
    note: str | None = None
    error: str | None = None


class WriteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1, max_length=_MAX_PATH_LENGTH)
    content: str


class WriteOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    path: str | None = None
    bytes_written: int = 0
    created: bool = False
    error: str | None = None


class EditInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1, max_length=_MAX_PATH_LENGTH)
    old_text: str = Field(min_length=1)
    new_text: str
    replace_all: bool = False


class EditOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    path: str | None = None
    replacements: int = 0
    bytes_written: int = 0
    error: str | None = None


class GlobInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pattern: str = Field(min_length=1, max_length=_MAX_PATH_LENGTH)
    limit: int = Field(default=200, ge=1)


class GlobOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    pattern: str
    matches: tuple[str, ...] = ()
    truncated: bool = False
    note: str | None = None
    error: str | None = None


class GrepInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pattern: str = Field(min_length=1)
    path: str = Field(default=".", min_length=1, max_length=_MAX_PATH_LENGTH)
    glob: str | None = Field(default=None, max_length=_MAX_PATH_LENGTH)
    limit: int = Field(default=200, ge=1)


class GrepOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    pattern: str
    matches: tuple[str, ...] = ()
    truncated: bool = False
    timed_out: bool = False
    note: str | None = None
    error: str | None = None


class ShellInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    command: str = Field(min_length=1)
    timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class ShellOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    exit_code: int | None = None
    output: str = ""
    timed_out: bool = False
    sandboxed: bool = False
    error: str | None = None


# ---------------------------------------------------------------------------
# Path helpers.
# ---------------------------------------------------------------------------


def _normalize_path(root: WorkspaceRoot, raw: str, *, allow_root: bool = False) -> str:
    """Return a workspace-relative '/'-path or raise ``_ToolError``."""
    if not raw or "\x00" in raw:
        raise _ToolError("path is empty or contains a NUL byte")
    if "\\" in raw:
        raise _ToolError("backslash path separators are not permitted")
    root_path = os.path.normpath(root.canonical_path)
    candidate = raw
    if os.path.isabs(candidate):
        candidate = os.path.normpath(candidate)
        if candidate == root_path:
            if allow_root:
                return ""
            raise _ToolError("path must name a file inside the workspace")
        prefix = root_path if root_path.endswith("/") else root_path + "/"
        if not candidate.startswith(prefix):
            raise _ToolError("absolute path is outside the workspace")
        candidate = candidate[len(prefix) :]
    else:
        candidate = os.path.normpath(candidate)
        if candidate == ".":
            if allow_root:
                return ""
            raise _ToolError("path must name a file inside the workspace")
        if candidate == ".." or candidate.startswith("../") or candidate.startswith("/"):
            raise _ToolError("path escapes the workspace")
    try:
        components = normalize_relative_path(candidate, limits=root.limits)
    except WorkspaceError as exc:
        raise _ToolError(str(exc)) from exc
    return "/".join(components)


def _ensure_parents(root: WorkspaceRoot, relative_path: str) -> None:
    """Create missing parent directories without following symlinks."""
    components = relative_path.split("/")[:-1]
    if not components:
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    fd = os.open(root.canonical_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in components:
            try:
                next_fd = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(name, 0o777, dir_fd=fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(name, flags, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise _ToolError(
                            f"parent component {name!r} is a symlink or not a directory"
                        ) from None
                    raise _ToolError(f"cannot open parent component {name!r}: {exc}") from None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise _ToolError(
                        f"parent component {name!r} is a symlink or not a directory"
                    ) from None
                raise _ToolError(f"cannot open parent component {name!r}: {exc}") from None
            os.close(fd)
            fd = next_fd
    finally:
        os.close(fd)


def _decode_text(data: bytes, relative_path: str) -> str:
    if b"\x00" in data:
        raise _ToolError(f"binary file is not supported: {relative_path}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _ToolError(f"file is not valid UTF-8 text: {relative_path}") from None


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def _read(root: WorkspaceRoot, arguments: ReadInput) -> ReadOutput:
    relative_path = _normalize_path(root, arguments.path)
    result = root.read(relative_path)
    text = _decode_text(result.data, relative_path)
    lines = split_lines(text)
    total = len(lines)
    start_index = arguments.offset - 1
    end_index = min(start_index + arguments.limit, total)
    selected = lines[start_index:end_index] if start_index < total else []
    numbered: list[str] = []
    used_chars = 0
    for position, line in enumerate(selected):
        clipped = line
        if len(clipped) > _MAX_READ_LINE_CHARS:
            clipped = clipped[:_MAX_READ_LINE_CHARS] + " [line cut]"
        entry = f"{start_index + position + 1}: {clipped}"
        added = len(entry) + (1 if numbered else 0)
        if numbered and used_chars + added > _MAX_TOOL_TEXT_CHARS:
            break
        numbered.append(entry)
        used_chars += added
    end_index = start_index + len(numbered)
    has_more = end_index < total
    note: str | None = None
    if start_index >= total and total > 0:
        note = f"offset {arguments.offset} is past the end of the file ({total} lines)"
    elif has_more:
        remaining = total - end_index
        note = (
            f"showing lines {start_index + 1}-{end_index} of {total}; "
            f"{remaining} more lines follow (use offset={end_index + 1})"
        )
    return ReadOutput(
        ok=True,
        path=relative_path,
        content="\n".join(numbered),
        offset=arguments.offset,
        start_line=start_index + 1 if numbered else None,
        end_line=end_index if numbered else None,
        total_lines=total,
        has_more=has_more,
        note=note,
    )


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def _write(root: WorkspaceRoot, arguments: WriteInput) -> WriteOutput:
    relative_path = _normalize_path(root, arguments.path)
    data = arguments.content.encode("utf-8")
    try:
        existing = root.read(relative_path)
    except WorkspaceNotFoundError:
        _ensure_parents(root, relative_path)
        result = root.write(relative_path, data, mode=WorkspaceWriteMode.CREATE)
        created = result.created
    else:
        result = root.write(
            relative_path,
            data,
            mode=WorkspaceWriteMode.REPLACE,
            expected_sha256=existing.sha256,
        )
        created = result.created
    return WriteOutput(
        ok=True,
        path=relative_path,
        bytes_written=result.after_bytes,
        created=created,
    )


# ---------------------------------------------------------------------------
# edit
# ---------------------------------------------------------------------------


def _apply_edit(
    text: str,
    old_text: str,
    new_text: str,
    replace_all: bool,
    relative_path: str,
) -> tuple[str, int]:
    count = text.count(old_text)
    if count == 0:
        raise _ToolError(f"old_text was not found in {relative_path}")
    if not replace_all and count > 1:
        raise _ToolError(
            f"old_text matches {count} times in {relative_path}; "
            "include more surrounding context or set replace_all=True"
        )
    if replace_all:
        return text.replace(old_text, new_text), count
    return text.replace(old_text, new_text, 1), 1


def _edit(root: WorkspaceRoot, arguments: EditInput) -> EditOutput:
    relative_path = _normalize_path(root, arguments.path)
    existing = root.read(relative_path)
    text = _decode_text(existing.data, relative_path)
    updated, replacements = _apply_edit(
        text, arguments.old_text, arguments.new_text, arguments.replace_all, relative_path
    )
    data = updated.encode("utf-8")
    result = root.write(
        relative_path,
        data,
        mode=WorkspaceWriteMode.REPLACE,
        expected_sha256=existing.sha256,
    )
    return EditOutput(
        ok=True,
        path=relative_path,
        replacements=replacements,
        bytes_written=result.after_bytes,
    )


# ---------------------------------------------------------------------------
# glob
# ---------------------------------------------------------------------------


def _glob(root: WorkspaceRoot, arguments: GlobInput) -> GlobOutput:
    pattern = split_pattern(arguments.pattern)
    matches: list[str] = []
    truncated = False
    capped = False
    total_chars = 0
    for relative_path, _absolute in iter_workspace_files(root.canonical_path, ""):
        if not match_segments(tuple(relative_path.split("/")), pattern):
            continue
        if len(matches) >= arguments.limit:
            truncated = True
            break
        if total_chars + len(relative_path) > _MAX_TOOL_TEXT_CHARS:
            truncated = True
            capped = True
            break
        matches.append(relative_path)
        total_chars += len(relative_path)
    matches.sort()
    note = "output truncated at 100000 characters" if capped else None
    return GlobOutput(
        ok=True,
        pattern=arguments.pattern,
        matches=tuple(matches),
        truncated=truncated,
        note=note,
    )


# ---------------------------------------------------------------------------
# grep
# ---------------------------------------------------------------------------


async def _read_grep_matches(
    process: asyncio.subprocess.Process,
    limit: int,
    results: list[str],
    truncated: list[bool],
    capped: list[bool],
) -> None:
    stdout = process.stdout
    assert stdout is not None
    total_chars = 0
    while True:
        raw = await stdout.readline()
        if not raw:
            return
        try:
            decoded: object = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(decoded, str):
            continue
        if len(results) >= limit:
            truncated[0] = True
            return
        if total_chars + len(decoded) > _MAX_TOOL_TEXT_CHARS:
            truncated[0] = True
            capped[0] = True
            return
        results.append(decoded)
        total_chars += len(decoded)


async def _grep(root: WorkspaceRoot, arguments: GrepInput) -> GrepOutput:
    try:
        re.compile(arguments.pattern)
    except re.error as exc:
        return GrepOutput(
            ok=False,
            pattern=arguments.pattern,
            error=f"invalid regular expression: {exc}",
        )
    relative_root = _normalize_path(root, arguments.path, allow_root=True)
    glob_pattern = split_pattern(arguments.glob) if arguments.glob is not None else None
    check_no_symlink_components(root.canonical_path, relative_root)
    request = {
        "root": root.canonical_path,
        "relative_root": relative_root,
        "pattern": arguments.pattern,
        "glob": list(glob_pattern) if glob_pattern is not None else None,
    }
    worker_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_grep_worker.py")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        worker_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    stdin = process.stdin
    assert stdin is not None
    try:
        stdin.write(json.dumps(request).encode("utf-8"))
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        stdin.close()
    results: list[str] = []
    truncated = [False]
    capped = [False]
    collect = asyncio.create_task(
        _read_grep_matches(process, arguments.limit, results, truncated, capped)
    )
    try:
        await asyncio.wait_for(asyncio.shield(collect), timeout=GREP_TIMEOUT_SECONDS)
    except TimeoutError:
        await _shielded_kill(process)
        collect.cancel()
        await asyncio.gather(collect, return_exceptions=True)
        return GrepOutput(
            ok=True,
            pattern=arguments.pattern,
            matches=tuple(results[: arguments.limit]),
            truncated=True,
            timed_out=True,
            note=f"grep stopped after {GREP_TIMEOUT_SECONDS:g} seconds; results are incomplete",
        )
    except asyncio.CancelledError:
        collect.cancel()
        await _shielded_kill(process)
        await asyncio.gather(collect, return_exceptions=True)
        raise
    if truncated[0]:
        await _shielded_kill(process)
    else:
        try:
            await asyncio.wait_for(process.wait(), timeout=_KILL_WAIT_SECONDS)
        except TimeoutError:
            await _shielded_kill(process)
    return GrepOutput(
        ok=True,
        pattern=arguments.pattern,
        matches=tuple(results[: arguments.limit]),
        truncated=truncated[0],
        note="output truncated at 100000 characters" if capped[0] else None,
    )


# ---------------------------------------------------------------------------
# shell
# ---------------------------------------------------------------------------


async def _read_bounded_output(stream: asyncio.StreamReader) -> tuple[str, str, int]:
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    head_parts: list[str] = []
    head_len = 0
    tail = ""
    total = 0

    def consume(text: str) -> None:
        nonlocal head_len, tail, total
        if not text:
            return
        total += len(text)
        if head_len < _SHELL_HEAD_CHARS:
            take = min(_SHELL_HEAD_CHARS - head_len, len(text))
            head_parts.append(text[:take])
            head_len += take
            text = text[take:]
        if text:
            tail = (tail + text)[-_SHELL_TAIL_CHARS:]

    while True:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        consume(decoder.decode(chunk))
    consume(decoder.decode(b"", final=True))
    omitted = max(0, total - head_len - len(tail))
    return "".join(head_parts), tail, omitted


def _compose_output(head: str, tail: str, omitted: int) -> str:
    if omitted > 0:
        return f"{head}\n... [output cut: {omitted} characters omitted] ...\n{tail}"
    return head + tail


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        process.kill()
    except (ProcessLookupError, OSError):
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=_KILL_WAIT_SECONDS)
    except TimeoutError:
        pass


async def _shielded_kill(process: asyncio.subprocess.Process) -> None:
    cleanup = asyncio.create_task(_kill_process_tree(process))
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    try:
        cleanup.result()
    except Exception:
        pass
    if cancelled:
        raise asyncio.CancelledError


async def _run_shell_process(
    argv: list[str], *, cwd: str, env: Mapping[str, str], timeout_seconds: float
) -> tuple[int | None, str, bool]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
    assert process.stdout is not None
    reader = asyncio.create_task(_read_bounded_output(process.stdout))
    timed_out = False
    try:
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
        except TimeoutError:
            timed_out = True
            await _shielded_kill(process)
    except asyncio.CancelledError:
        reader.cancel()
        await _shielded_kill(process)
        await asyncio.gather(reader, return_exceptions=True)
        raise
    try:
        head, tail, omitted = await asyncio.wait_for(reader, timeout=_DRAIN_SECONDS)
    except TimeoutError:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        head, tail, omitted = "", "", 0
    return process.returncode, _compose_output(head, tail, omitted), timed_out


async def _shell(
    root: WorkspaceRoot,
    sandbox: LocalSandbox,
    shell_timeout_seconds: float,
    arguments: ShellInput,
) -> ShellOutput:
    status = await asyncio.to_thread(sandbox.status)
    if sandbox.enabled and not status.available:
        return ShellOutput(
            ok=False,
            sandboxed=False,
            error=f"shell sandbox unavailable: {status.detail}",
        )
    sandboxed = sandbox.enabled and status.kind != "none"
    timeout = (
        arguments.timeout_seconds
        if arguments.timeout_seconds is not None
        else shell_timeout_seconds
    )
    timeout = min(timeout, MAX_SHELL_TIMEOUT_SECONDS)
    argv = sandbox.wrap(arguments.command)
    try:
        exit_code, output, timed_out = await _run_shell_process(
            argv,
            cwd=root.canonical_path,
            env=sandbox.environment(),
            timeout_seconds=timeout,
        )
    except OSError as exc:
        return ShellOutput(
            ok=False,
            sandboxed=sandboxed,
            error=f"failed to start shell: {exc}",
        )
    if timed_out:
        return ShellOutput(
            ok=False,
            exit_code=exit_code,
            output=output,
            timed_out=True,
            sandboxed=sandboxed,
            error=f"command timed out after {timeout:g} seconds",
        )
    return ShellOutput(
        ok=exit_code == 0,
        exit_code=exit_code,
        output=output,
        timed_out=False,
        sandboxed=sandboxed,
        error=None if exit_code == 0 else f"exit code {exit_code}",
    )


# ---------------------------------------------------------------------------
# Preview (approval diff) without changing anything.
# ---------------------------------------------------------------------------


def _existing_text(root: WorkspaceRoot, relative_path: str) -> str | None:
    try:
        existing = root.read(relative_path)
    except WorkspaceNotFoundError:
        return None
    return _decode_text(existing.data, relative_path)


def _unified_diff(relative_path: str, old: str | None, new: str) -> str | None:
    old_lines = old.splitlines(keepends=True) if old is not None else []
    new_lines = new.splitlines(keepends=True)
    fromfile = f"a/{relative_path}" if old is not None else "/dev/null"
    tofile = f"b/{relative_path}"
    diff = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile))
    return diff or None


def preview_change(
    root: WorkspaceRoot, tool_name: str, arguments: Mapping[str, JsonValue]
) -> str | None:
    """Return a unified diff for write/edit without touching the filesystem.

    Returns ``None`` for other tools, invalid arguments, or paths/edits that
    would fail, or when the change produces no textual difference.
    """
    try:
        if tool_name == WRITE_TOOL_NAME:
            write_args = WriteInput.model_validate(dict(arguments))
            relative_path = _normalize_path(root, write_args.path)
            try:
                old = _existing_text(root, relative_path)
            except WorkspaceError:
                return None
            return _unified_diff(relative_path, old, write_args.content)
        if tool_name == EDIT_TOOL_NAME:
            edit_args = EditInput.model_validate(dict(arguments))
            relative_path = _normalize_path(root, edit_args.path)
            old = _existing_text(root, relative_path)
            if old is None:
                return None
            updated, _count = _apply_edit(
                old,
                edit_args.old_text,
                edit_args.new_text,
                edit_args.replace_all,
                relative_path,
            )
            return _unified_diff(relative_path, old, updated)
    except (PydanticValidationError, _ToolError, WorkspaceError, OSError, ValueError):
        return None
    return None


# ---------------------------------------------------------------------------
# Tool definitions.
# ---------------------------------------------------------------------------


def build_coding_tools(
    root: WorkspaceRoot,
    *,
    sandbox: LocalSandbox,
    shell_timeout_seconds: float = 120,
) -> tuple[ToolDefinition, ...]:
    """Build the six coding-agent tool definitions bound to one workspace root."""
    if not isinstance(root, WorkspaceRoot):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("root must be a host-constructed WorkspaceRoot")
    if not isinstance(sandbox, LocalSandbox):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("sandbox must be a LocalSandbox")
    if shell_timeout_seconds <= 0:
        raise ValueError("shell_timeout_seconds must be positive")
    owner = root.owner_id

    def read_handler(arguments: ReadInput) -> ReadOutput:
        try:
            return _read(root, arguments)
        except (_ToolError, WorkspaceError, OSError, ValueError) as exc:
            return ReadOutput(
                ok=False, path=arguments.path, offset=arguments.offset, error=str(exc)
            )

    def write_handler(arguments: WriteInput) -> WriteOutput:
        try:
            return _write(root, arguments)
        except (_ToolError, WorkspaceError, OSError, ValueError) as exc:
            return WriteOutput(ok=False, path=arguments.path, error=str(exc))

    def edit_handler(arguments: EditInput) -> EditOutput:
        try:
            return _edit(root, arguments)
        except (_ToolError, WorkspaceError, OSError, ValueError) as exc:
            return EditOutput(ok=False, path=arguments.path, error=str(exc))

    def glob_handler(arguments: GlobInput) -> GlobOutput:
        try:
            return _glob(root, arguments)
        except (_ToolError, WorkspaceError, OSError, ValueError) as exc:
            return GlobOutput(ok=False, pattern=arguments.pattern, error=str(exc))

    async def grep_handler(arguments: GrepInput) -> GrepOutput:
        try:
            return await _grep(root, arguments)
        except (_ToolError, WorkspaceError, OSError, ValueError) as exc:
            return GrepOutput(ok=False, pattern=arguments.pattern, error=str(exc))

    async def shell_handler(arguments: ShellInput) -> ShellOutput:
        try:
            return await _shell(root, sandbox, shell_timeout_seconds, arguments)
        except (_ToolError, WorkspaceError, OSError, ValueError) as exc:
            return ShellOutput(ok=False, error=str(exc))

    return (
        ToolDefinition(
            name=READ_TOOL_NAME,
            description=(
                "Read a UTF-8 text file from the workspace. Returns numbered lines "
                "and says when more lines exist."
            ),
            input_model=ReadInput,
            output_model=ReadOutput,
            executor=read_handler,
            execution_mode=ExecutionMode.SYNC,
            permission_scopes=frozenset({FILESYSTEM_READ_SCOPE}),
            owner_id=owner,
            risk_level=ToolRiskLevel.LOW,
            side_effect=SideEffect.READ_ONLY,
            max_output_bytes=_OUTPUT_MODEL_BYTES,
        ),
        ToolDefinition(
            name=WRITE_TOOL_NAME,
            description=(
                "Create or replace a UTF-8 text file in the workspace, creating "
                "missing parent folders."
            ),
            input_model=WriteInput,
            output_model=WriteOutput,
            executor=write_handler,
            execution_mode=ExecutionMode.SYNC,
            permission_scopes=frozenset({FILESYSTEM_WRITE_SCOPE}),
            owner_id=owner,
            risk_level=ToolRiskLevel.MEDIUM,
            side_effect=SideEffect.REVERSIBLE,
            max_output_bytes=_OUTPUT_MODEL_BYTES,
        ),
        ToolDefinition(
            name=EDIT_TOOL_NAME,
            description=(
                "Replace an exact old_text with new_text in one workspace file. "
                "old_text must match exactly once unless replace_all is true."
            ),
            input_model=EditInput,
            output_model=EditOutput,
            executor=edit_handler,
            execution_mode=ExecutionMode.SYNC,
            permission_scopes=frozenset({FILESYSTEM_WRITE_SCOPE}),
            owner_id=owner,
            risk_level=ToolRiskLevel.MEDIUM,
            side_effect=SideEffect.REVERSIBLE,
            max_output_bytes=_OUTPUT_MODEL_BYTES,
        ),
        ToolDefinition(
            name=GLOB_TOOL_NAME,
            description=(
                "Find workspace files matching a glob pattern. Skips .git, "
                "node_modules, .venv, __pycache__ and symlinks."
            ),
            input_model=GlobInput,
            output_model=GlobOutput,
            executor=glob_handler,
            execution_mode=ExecutionMode.SYNC,
            permission_scopes=frozenset({FILESYSTEM_READ_SCOPE}),
            owner_id=owner,
            risk_level=ToolRiskLevel.LOW,
            side_effect=SideEffect.READ_ONLY,
            max_output_bytes=_OUTPUT_MODEL_BYTES,
        ),
        ToolDefinition(
            name=GREP_TOOL_NAME,
            description=(
                "Search workspace text files with a regular expression. Returns "
                "'path:line: text' matches and stops after 10 seconds."
            ),
            input_model=GrepInput,
            output_model=GrepOutput,
            executor=grep_handler,
            execution_mode=ExecutionMode.ASYNC,
            permission_scopes=frozenset({FILESYSTEM_READ_SCOPE}),
            owner_id=owner,
            risk_level=ToolRiskLevel.LOW,
            side_effect=SideEffect.READ_ONLY,
            max_output_bytes=_OUTPUT_MODEL_BYTES,
        ),
        ToolDefinition(
            name=SHELL_TOOL_NAME,
            description=(
                "Run a bash command inside the workspace sandbox. Returns exit "
                "code, combined output and whether it timed out."
            ),
            input_model=ShellInput,
            output_model=ShellOutput,
            executor=shell_handler,
            execution_mode=ExecutionMode.ASYNC,
            permission_scopes=frozenset({WORKSPACE_EXECUTE_SCOPE}),
            owner_id=owner,
            risk_level=ToolRiskLevel.HIGH,
            side_effect=SideEffect.IRREVERSIBLE,
            max_output_bytes=_OUTPUT_MODEL_BYTES,
        ),
    )


__all__ = [
    "EDIT_TOOL_NAME",
    "FILESYSTEM_READ_SCOPE",
    "FILESYSTEM_WRITE_SCOPE",
    "GLOB_TOOL_NAME",
    "GREP_TOOL_NAME",
    "READ_TOOL_NAME",
    "SHELL_TOOL_NAME",
    "WORKSPACE_EXECUTE_SCOPE",
    "WRITE_TOOL_NAME",
    "EditInput",
    "EditOutput",
    "GlobInput",
    "GlobOutput",
    "GrepInput",
    "GrepOutput",
    "ReadInput",
    "ReadOutput",
    "ShellInput",
    "ShellOutput",
    "WriteInput",
    "WriteOutput",
    "build_coding_tools",
    "preview_change",
]

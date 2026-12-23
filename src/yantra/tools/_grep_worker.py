"""Standalone grep worker and shared workspace walking helpers.

This module is executed with ``python -I`` by :mod:`yantra.tools.coding_tools`
so catastrophic regular expressions cannot block the application event loop.
It only imports the Python standard library.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import stat
import sys
from collections.abc import Iterator
from typing import Final, cast

GREP_LINE_CHARS: Final = 300
GREP_MAX_FILE_BYTES: Final = 2 * 1024 * 1024
EXCLUDED_DIRS: Final = frozenset({".git", "node_modules", ".venv", "__pycache__"})


class PatternError(ValueError):
    """Invalid glob pattern."""


def split_lines(text: str) -> list[str]:
    """Split on newlines only, stripping one trailing carriage return per line."""
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def split_pattern(pattern: str) -> tuple[str, ...]:
    if "\x00" in pattern or "\\" in pattern:
        raise PatternError("pattern contains a NUL byte or backslash")
    if pattern.startswith("/"):
        raise PatternError("pattern must be relative to the workspace")
    parts: list[str] = []
    for segment in pattern.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise PatternError("pattern must not contain '..'")
        parts.append(segment)
    if not parts:
        raise PatternError("pattern is empty")
    return tuple(parts)


def match_segments(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    if not pattern:
        return not parts
    head, *rest = pattern
    if head == "**":
        if match_segments(parts, tuple(rest)):
            return True
        return bool(parts) and match_segments(parts[1:], pattern)
    if not parts:
        return False
    return fnmatch.fnmatchcase(parts[0], head) and match_segments(parts[1:], tuple(rest))


def glob_matches(relative_path: str, pattern: tuple[str, ...]) -> bool:
    parts = tuple(relative_path.split("/"))
    if len(pattern) == 1:
        return fnmatch.fnmatchcase(parts[-1], pattern[0])
    return match_segments(parts, pattern)


def check_no_symlink_components(root_path: str, relative_root: str) -> None:
    if not relative_root:
        return
    current = root_path
    for component in relative_root.split("/"):
        if not component:
            continue
        current = os.path.join(current, component)
        try:
            info = os.lstat(current)
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("path goes through a symbolic link")


def iter_workspace_files(root_path: str, relative_root: str) -> Iterator[tuple[str, str]]:
    """Yield (relative path, absolute path) for regular, non-symlink files."""
    check_no_symlink_components(root_path, relative_root)
    start_parts = tuple(relative_root.split("/")) if relative_root else ()
    base = os.path.join(root_path, *start_parts) if start_parts else root_path
    try:
        base_stat = os.lstat(base)
    except OSError:
        return
    if stat.S_ISREG(base_stat.st_mode):
        yield relative_root, base
        return
    if not stat.S_ISDIR(base_stat.st_mode):
        return

    def walk(directory: str, parts: tuple[str, ...]) -> Iterator[tuple[str, str]]:
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in EXCLUDED_DIRS:
                        continue
                    yield from walk(entry.path, (*parts, entry.name))
                elif entry.is_file(follow_symlinks=False):
                    yield "/".join((*parts, entry.name)), entry.path
            except OSError:
                continue

    yield from walk(base, start_parts)


def _string_field(request: dict[str, object], key: str) -> str:
    value = request.get(key)
    if not isinstance(value, str):
        raise ValueError(f"missing string field {key!r}")
    return value


def main() -> int:
    try:
        raw = sys.stdin.buffer.read()
        parsed: object = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            return 2
        request = cast(dict[str, object], parsed)
        root_path = _string_field(request, "root")
        relative_root = _string_field(request, "relative_root")
        pattern = _string_field(request, "pattern")
        raw_glob = request.get("glob")
        glob_pattern: tuple[str, ...] | None
        if raw_glob is None:
            glob_pattern = None
        elif isinstance(raw_glob, list):
            parts: list[str] = []
            for item in cast(list[object], raw_glob):
                if not isinstance(item, str):
                    return 2
                parts.append(item)
            glob_pattern = tuple(parts)
        else:
            return 2
        regex = re.compile(pattern)
    except Exception:
        return 2

    try:
        for relative_path, absolute_path in iter_workspace_files(root_path, relative_root):
            if glob_pattern is not None and not glob_matches(relative_path, glob_pattern):
                continue
            try:
                info = os.lstat(absolute_path)
                if info.st_size > GREP_MAX_FILE_BYTES:
                    continue
                with open(absolute_path, "rb") as handle:
                    data = handle.read(GREP_MAX_FILE_BYTES + 1)
            except OSError:
                continue
            if len(data) > GREP_MAX_FILE_BYTES or b"\x00" in data:
                continue
            text = data.decode("utf-8", errors="replace")
            for line_number, line in enumerate(split_lines(text), start=1):
                if regex.search(line) is None:
                    continue
                match = f"{relative_path}:{line_number}: {line[:GREP_LINE_CHARS]}"
                sys.stdout.buffer.write(json.dumps(match).encode("utf-8") + b"\n")
                sys.stdout.buffer.flush()
    except ValueError:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

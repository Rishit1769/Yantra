import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from yantra.tools.base import ExecutionMode, SideEffect, ToolDefinition


class EchoInput(BaseModel):
    text: str = Field(min_length=1)


class EchoOutput(BaseModel):
    text: str


@pytest.fixture
def share_with_others() -> Callable[..., None]:
    """Really widen access beyond the owner: mode bits on POSIX, an ACE on Windows."""

    def share(path: Path, *, write: bool = False) -> None:
        if sys.platform == "win32":
            rights = "(M)" if write else "(R)"
            command = ["icacls", str(path), "/grant", f"*S-1-1-0:{rights}"]
            subprocess.run(command, check=True, capture_output=True)
        else:
            extra = 0o022 if write else 0o044
            os.chmod(path, stat.S_IMODE(os.stat(path).st_mode) | extra)

    return share


@pytest.fixture
def echo_tool() -> ToolDefinition:
    def echo(arguments: EchoInput) -> EchoOutput:
        return EchoOutput(text=arguments.text)

    return ToolDefinition(
        name="demo.echo",
        description="Return supplied text",
        input_model=EchoInput,
        output_model=EchoOutput,
        executor=echo,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=frozenset({"demo:read"}),
        side_effect=SideEffect.READ_ONLY,
    )

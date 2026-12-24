"""Help, setup and confirmation views for the Yantra terminal UI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input, Static

from yantra.app.settings import Settings, config_path, load_settings
from yantra.app.setup import provider_env_name, qualify_model, write_starter_config
from yantra.app.tui.widgets import clean_text, theme_color

if TYPE_CHECKING:
    from yantra.app.tui.app import YantraApp

HELP_KEYS: tuple[tuple[str, str], ...] = (
    ("Enter", "send · Shift+Enter / Ctrl+J newline"),
    ("Up / Down", "history at edges or picker · Tab accept picker"),
    ("Esc", "cancel turn · deny approval · close picker"),
    ("Shift+Tab", "cycle mode ask → auto-edit → plan"),
    ("Ctrl+C", "clear input; twice quits · Ctrl+D quit when empty"),
    ("PageUp / PageDown", "scroll conversation · F1 help · @ files"),
)

HELP_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "show keys and commands"),
    ("/model [ref]", "show or change the model"),
    ("/mode [ask|auto-edit|plan|full]", "show or change the mode (full asks first)"),
    ("/sessions", "list saved sessions for this workspace"),
    ("/new", "start a fresh session"),
    ("/compact", "compact older conversation history"),
    ("/mcp", "show configured MCP servers"),
    ("/tools", "list available tools"),
    ("/cost", "show cost and context usage"),
    ("/quit", "close the session and quit"),
)

EXAMPLE_CONFIG = """\
# ~/.config/yantra/config.toml
model = "openai/gpt-4.1-mini"

[providers.openai]
api_key_env = "OPENAI_API_KEY"

# Or use a local Ollama server:
# model = "ollama/qwen3"
"""


class HelpScreen(ModalScreen[None]):
    """Modal help listing keys and slash commands."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("f1", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
    ]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="help-scroll"):
            yield Static(_help_text(), markup=False, id="help-text")

    def on_mount(self) -> None:
        try:
            self.query_one("#help-scroll", VerticalScroll).focus()
        except Exception:
            pass

    def action_close(self) -> None:
        self.dismiss(None)


def _help_text() -> Text:
    head = Text()
    head.append("Yantra keys\n", style="bold")
    for key, description in HELP_KEYS:
        head.append(f"  {key:<24} {description}\n")
    head.append("\nSlash commands\n", style="bold")
    for command, description in HELP_COMMANDS:
        head.append(f"  {command:<36} {description}\n")
    return head


def setup_text(statuses: tuple[tuple[str, bool, str], ...]) -> Text:
    """First-run setup screen with provider hints and an example config."""
    title = Text("Yantra", style="bold")
    body = Text()
    body.append("\n\nNo model provider is ready yet. Configure one to start.\n\n")
    body.append("Providers\n", style="bold")
    for name, ready, hint in statuses:
        safe_name = clean_text(name, multiline=False)
        safe_hint = clean_text(hint, multiline=False)
        marker = "✓" if ready else "·"
        body.append(f"  {marker} {safe_name}: {safe_hint}\n")
    body.append("\nExample config.toml\n", style="bold")
    body.append(EXAMPLE_CONFIG)
    body.append("\nSet the environment variable in your shell, then restart Yantra.")
    body.append("\nPress q, Esc, Ctrl+C or Ctrl+D to quit.")
    combined = Text()
    combined.append_text(title)
    combined.append_text(body)
    return combined


def _model_placeholder(provider: str) -> str:
    if provider == "openai":
        example = "gpt-4.1-mini"
    elif provider == "ollama":
        example = "qwen3"
    else:
        example = "the id from your provider's model list"
    return f"model id, for example {example}"


def _app_of(widget: Widget) -> YantraApp:
    return cast("YantraApp", cast(Any, widget).app)


class SetupView(Vertical):
    """Guided keyboard-only first-run setup view."""

    can_focus = True
    DEFAULT_CSS = """
    SetupView #setup-content {
        height: auto;
    }

    SetupView #setup-model {
        height: 3;
    }

    SetupView #setup-footer {
        height: auto;
        color: $text-muted;
        margin-top: 1;
    }
    """

    def __init__(
        self,
        statuses: tuple[tuple[str, bool, str], ...],
        *,
        settings: Settings | None = None,
        workspace: Path | None = None,
    ) -> None:
        super().__init__(id="setup")
        self._statuses = statuses
        self._settings = settings
        self._workspace = workspace
        self._step = "provider"
        self._selected = 0
        self._provider = ""
        self._provider_ready = False
        self._provider_hint = ""
        self._env_name = ""
        self._model_error = ""
        self._content = Static(Text(""), markup=False, id="setup-content")
        self._input = Input("", placeholder="", id="setup-model")
        self._input.display = False
        self._footer = Static(Text(""), markup=False, id="setup-footer")

    def compose(self) -> ComposeResult:
        yield self._content
        yield self._input
        yield self._footer

    def on_mount(self) -> None:
        missing_key = self._missing_key()
        if missing_key is not None:
            provider, env_name = missing_key
            self._show_message(
                f"{provider} needs an API key.\n"
                "Set your key, then start Yantra again:\n"
                f'export {env_name}="your key"'
            )
            return
        self._show_provider()

    def _app_settings(self) -> Settings | None:
        if self._settings is not None:
            return self._settings
        try:
            return _app_of(self).settings
        except Exception:
            return None

    def _workspace_path(self) -> Path:
        if self._workspace is not None:
            return self._workspace
        try:
            return _app_of(self).workspace
        except Exception:
            return Path.cwd()

    def _missing_key(self) -> tuple[str, str] | None:
        settings = self._app_settings()
        if settings is None or settings.model is None:
            return None
        provider = settings.model.split("/", 1)[0]
        status = next(
            ((ready, hint) for name, ready, hint in self._statuses if name == provider),
            None,
        )
        if status is None or status[0]:
            return None
        env_name = provider_env_name(provider, settings)
        if not env_name or not status[1].startswith("set "):
            return None
        return provider, env_name

    def _render_footer(self, text: str) -> None:
        self._footer.update(Text(text, style="dim"))

    def _focus_self(self) -> None:
        try:
            self.focus()
        except Exception:
            pass

    def _focus_input(self) -> None:
        try:
            self._input.focus()
        except Exception:
            pass

    def _show_provider(self) -> None:
        self._step = "provider"
        self._model_error = ""
        self._input.display = False
        success = theme_color(self, "success")
        body = Text()
        body.append("Yantra setup\n\n", style="bold")
        body.append("Choose a provider\n", style="bold")
        if not self._statuses:
            body.append("No providers are available.\n", style="dim")
        for index, (name, ready, hint) in enumerate(self._statuses):
            selected = index == self._selected
            body.append("› " if selected else "  ", style="bold" if selected else "")
            body.append(
                clean_text(name, multiline=False),
                style="bold" if selected else "",
            )
            body.append("  ")
            if ready:
                body.append("ready", style=f"bold {success}" if success else "bold")
            else:
                body.append(clean_text(hint, multiline=False), style="dim")
            body.append("\n")
        self._content.update(body)
        self._render_footer("Up/Down choose · Enter continue · Esc/q quit · Ctrl+C/Ctrl+D quit")
        self._focus_self()

    def _show_model(self) -> None:
        self._step = "model"
        self._input.display = True
        body = Text()
        body.append("Model id\n", style="bold")
        body.append(f"Provider: {clean_text(self._provider, multiline=False)}\n", style="dim")
        if self._model_error:
            warning = theme_color(self, "warning")
            body.append(
                self._model_error + "\n",
                style=f"bold {warning}" if warning else "bold",
            )
        self._content.update(body)
        self._render_footer("Type model id · Enter save · Esc back · Ctrl+C/Ctrl+D quit")
        self._focus_input()

    def _show_message(self, message: str) -> None:
        self._step = "message"
        self._input.display = False
        self._content.update(Text(message))
        self._render_footer("Enter/q/Esc quit · Ctrl+C/Ctrl+D quit")
        self._focus_self()

    def move_provider(self, delta: int) -> None:
        if not self._statuses:
            return
        self._selected = (self._selected + delta) % len(self._statuses)
        self._show_provider()

    def _choose_provider(self) -> None:
        if not self._statuses:
            return
        name, ready, hint = self._statuses[self._selected]
        self._provider = name
        self._provider_ready = ready
        self._provider_hint = hint
        self._env_name = provider_env_name(name, self._app_settings())
        self._model_error = ""
        self._input.value = ""
        self._input.placeholder = _model_placeholder(name)
        self._show_model()

    def go_back(self) -> bool:
        """Go back one step; return False when quit is the next action."""
        if self._step == "model":
            self._show_provider()
            return True
        return False

    async def handle_setup_key(self, key: str) -> bool:
        if key in ("ctrl+c", "ctrl+d"):
            await _app_of(self)._quit_now()  # pyright: ignore[reportPrivateUsage]
            return True
        if self._step == "model":
            if key == "escape":
                self._show_provider()
                return True
            return False
        if self._step == "provider":
            if key == "up":
                self.move_provider(-1)
                return True
            if key == "down":
                self.move_provider(1)
                return True
            if key == "enter":
                self._choose_provider()
                return True
            if key in ("q", "escape"):
                await _app_of(self)._quit_now()  # pyright: ignore[reportPrivateUsage]
                return True
            return False
        if self._step == "message":
            if key in ("q", "escape", "enter"):
                await _app_of(self)._quit_now()  # pyright: ignore[reportPrivateUsage]
                return True
            return False
        return False

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is not self._input:
            return
        event.stop()
        await self.submit_model(event.value)

    async def submit_model(self, value: str) -> None:
        if self._step != "model":
            return
        raw = value.strip()
        if not raw:
            self._model_error = "Enter a model id."
            self._show_model()
            return
        self._model_error = ""
        model = qualify_model(self._provider, raw)
        path = config_path()
        if path.exists():
            self._show_message(
                f"{path} already exists. Add this line at the top:\nmodel = {json.dumps(model)}"
            )
            return
        try:
            written = write_starter_config(self._provider, self._env_name, raw)
        except OSError as exc:
            self._show_message(f"Could not save {path}: {exc}")
            return
        if self._provider_ready:
            await self._open_chat(written)
            return
        lines = [f"Saved {written}.", "Set your key, then start Yantra again:"]
        if self._env_name:
            lines.append(f'export {self._env_name}="your key"')
        else:
            lines.append(clean_text(self._provider_hint, multiline=False))
        self._show_message("\n".join(lines))

    async def _open_chat(self, path: Path) -> None:
        workspace = self._workspace_path()
        try:
            new_settings = load_settings(workspace)
        except Exception as exc:
            self._show_message(f"Saved {path}.\nCould not load configuration: {exc}")
            return
        app = _app_of(self)
        app.settings = new_settings
        app._setup = False  # pyright: ignore[reportPrivateUsage]
        self.display = False
        await app.on_mount()


class ConfirmPanel(Static):
    """Inline confirmation replacing the input area."""

    can_focus = True

    def __init__(self) -> None:
        super().__init__(Text(""), markup=False, id="confirm")
        self.display = False

    def show_message(self, text: str) -> None:
        warning = theme_color(self, "warning")
        accent = theme_color(self, "primary")
        body = Text()
        body.append(text.strip() + "\n")
        body.append("y", style=f"bold {accent}" if accent else "bold")
        body.append(" confirm   ")
        body.append("n", style=f"bold {accent}" if accent else "bold")
        body.append(" / ")
        body.append("Esc", style=f"bold {accent}" if accent else "bold")
        body.append(" cancel", style=warning or "")
        self.update(body)
        self.display = True


__all__ = [
    "EXAMPLE_CONFIG",
    "HELP_COMMANDS",
    "HELP_KEYS",
    "ConfirmPanel",
    "HelpScreen",
    "SetupView",
    "setup_text",
]

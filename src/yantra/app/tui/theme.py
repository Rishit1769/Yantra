"""Dark, light and monochrome themes for the Yantra terminal UI."""

from __future__ import annotations

import os
from typing import Final

from textual.theme import Theme

DARK_ACCENT: Final = "#7aa2f7"
LIGHT_ACCENT: Final = "#2563eb"

DARK_NAME: Final = "yantra-dark"
LIGHT_NAME: Final = "yantra-light"
MONO_NAME: Final = "yantra-mono"


def dark_theme() -> Theme:
    """Quiet dark theme with one accent colour."""
    return Theme(
        name=DARK_NAME,
        primary=DARK_ACCENT,
        secondary=DARK_ACCENT,
        accent=DARK_ACCENT,
        foreground="#d7dce5",
        background="#101216",
        surface="#171a20",
        panel="#1c2028",
        success="#7ec699",
        warning="#e0b45b",
        error="#e06c75",
        dark=True,
    )


def light_theme() -> Theme:
    """Quiet light theme with the same single accent role."""
    return Theme(
        name=LIGHT_NAME,
        primary=LIGHT_ACCENT,
        secondary=LIGHT_ACCENT,
        accent=LIGHT_ACCENT,
        foreground="#1f2328",
        background="#fbfbf7",
        surface="#f0f1eb",
        panel="#e6e8e0",
        success="#18794e",
        warning="#9a6700",
        error="#cf222e",
        dark=False,
    )


def mono_theme(*, dark: bool = True) -> Theme:
    """Monochrome theme used when NO_COLOR is set."""
    foreground = "#d7dce5" if dark else "#1f2328"
    background = "#101216" if dark else "#fbfbf7"
    surface = "#171a20" if dark else "#f0f1eb"
    return Theme(
        name=MONO_NAME,
        primary=foreground,
        secondary=foreground,
        accent=foreground,
        foreground=foreground,
        background=background,
        surface=surface,
        panel=surface,
        success=foreground,
        warning=foreground,
        error=foreground,
        dark=dark,
    )


def no_color() -> bool:
    """Whether NO_COLOR requests monochrome output."""
    return bool(os.environ.get("NO_COLOR"))


def prefer_light() -> bool:
    """Pick a light base when asked, or when the terminal hints at one."""
    setting = os.environ.get("YANTRA_THEME", "").strip().lower()
    if setting in ("light", "dark"):
        return setting == "light"
    colorfgbg = os.environ.get("COLORFGBG", "")
    try:
        background = int(colorfgbg.rsplit(";", 1)[-1])
    except ValueError:
        return False
    return background >= 7


def all_themes() -> tuple[Theme, Theme, Theme]:
    """Themes registered by the app."""
    return dark_theme(), light_theme(), mono_theme(dark=not prefer_light())


def selected_theme_name() -> str:
    """Name of the theme chosen from environment variables."""
    dark = not prefer_light()
    if no_color():
        return MONO_NAME
    return LIGHT_NAME if not dark else DARK_NAME


__all__ = [
    "DARK_NAME",
    "LIGHT_NAME",
    "MONO_NAME",
    "all_themes",
    "dark_theme",
    "light_theme",
    "mono_theme",
    "no_color",
    "prefer_light",
    "selected_theme_name",
]

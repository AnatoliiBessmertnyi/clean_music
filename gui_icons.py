"""Shared action and result icons for the Windows client."""

from functools import cache
from pathlib import Path

from PySide6.QtGui import QIcon  # type: ignore[import-not-found]

ICON_DIRECTORY = Path(__file__).resolve().parent / 'assets' / 'icons'


@cache
def gui_icon(name: str) -> QIcon:
    return QIcon(str(ICON_DIRECTORY / f'{name}.svg'))

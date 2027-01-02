"""Изоляция пользовательских настроек, включая дочерние CLI-процессы."""

import gc
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_user_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_home = str(tmp_path / 'config')
    monkeypatch.setenv('LOCALAPPDATA', config_home)
    monkeypatch.setenv('XDG_CONFIG_HOME', config_home)


@pytest.fixture(autouse=True)
def cleanup_qt_after_test() -> Iterator[None]:
    """Освобождает Qt-объекты на главном потоке до запуска фоновых потоков."""
    yield
    qt_widgets = sys.modules.get('PySide6.QtWidgets')
    if qt_widgets is None:
        return
    app = qt_widgets.QApplication.instance()
    if app is None:
        return
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    app.sendPostedEvents()
    app.processEvents()
    gc.collect()
    app.sendPostedEvents()
    app.processEvents()

"""Проверки общего входа очистки без консоли."""

from pathlib import Path
from unittest.mock import Mock

import pytest

import cleanup_runner
from cleanup_runner import CleanupResult, run_cleanup
from interactor import UserInteractor
from tests.test_tag_repository import write_mp3


def test_cleanup_returns_finalized_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    collection = tmp_path / 'collection'
    collection.mkdir()
    track = write_mp3(collection / 'Artist - Track.mp3', artist='Artist', title='Track')
    original = track.read_bytes()
    ui = Mock(spec=UserInteractor)
    ui.prompt.return_value = ''
    reports = tmp_path / 'reports'

    result = run_cleanup(
        collection, mode='safe', dry_run=True, interactor=ui, report_directory=reports
    )

    assert result.status == 'completed'
    assert result.verification_complete
    assert result.report_path is not None
    assert list(reports.iterdir()) == [result.report_path]
    journal = result.report_path.read_text(encoding='utf-8')
    assert 'dry-run' in journal
    assert track.name in journal
    assert list(collection.iterdir()) == [track]
    assert track.read_bytes() == original
    ui.display.assert_any_call(f'Полный отчёт: {result.report_path}')
    assert capsys.readouterr() == ('', '')


def test_cleanup_rejects_missing_directory(tmp_path: Path) -> None:
    missing = tmp_path / 'missing'
    ui = Mock(spec=UserInteractor)

    result = run_cleanup(
        missing,
        mode='deep',
        dry_run=False,
        interactor=ui,
        report_directory=tmp_path / 'reports',
    )

    assert result.status == 'failed'
    assert not result.verification_complete
    assert result.report_path is not None and result.report_path.is_file()
    ui.display_error.assert_called_once()
    assert not missing.exists()


def test_cleanup_protects_collection_when_report_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = tmp_path / 'reports'
    reports.touch()
    ui = Mock(spec=UserInteractor)
    execute = Mock(side_effect=AssertionError('collection accessed'))
    monkeypatch.setattr(cleanup_runner, 'execute_cleanup', execute)

    result = run_cleanup(
        tmp_path, mode='deep', dry_run=False, interactor=ui, report_directory=reports
    )

    assert result == CleanupResult('report_unavailable', None, False)
    execute.assert_not_called()
    ui.display_error.assert_called_once()

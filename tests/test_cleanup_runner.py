"""Проверки общего входа очистки без консоли."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

import cleanup_runner
import pipeline_utils
from cleanup_interaction import Answer, Question, StageEvent
from cleanup_runner import CleanupResult, run_cleanup
from interactor import UserInteractor
from report_events import Operation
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


def test_cancel_while_waiting_for_structured_question(tmp_path: Path) -> None:
    collection = tmp_path / 'collection'
    collection.mkdir()
    track = write_mp3(collection / 'Artist – Track.mp3', artist='Artist', title='Track')
    original = track.read_bytes()
    ui = Mock(spec=UserInteractor)
    cancellation = Event()
    waiting = Event()
    questions: list[Question] = []
    events: list[StageEvent | Operation] = []

    def ask(question: Question, stop: Event) -> Answer:
        questions.append(question)
        waiting.set()
        assert stop is cancellation and stop.wait(timeout=10)
        return Answer(())  # A reply arriving after cancellation must be ignored.

    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(
            run_cleanup,
            collection,
            mode='safe',
            dry_run=True,
            interactor=ui,
            report_directory=tmp_path / 'reports',
            cancellation=cancellation,
            ask=ask,
            on_event=events.append,
        )
        try:
            assert waiting.wait(timeout=10)
        finally:
            cancellation.set()
        result = future.result(timeout=10)

    [question] = questions
    assert question.kind == 'batch_selection'
    assert question.input_kind == 'exclude'
    assert question.default == ''
    assert question.options == (('1', 'Artist – Track.mp3  ->  Artist - Track.mp3'),)
    assert question.paths == (track,)
    assert result.status == 'cancelled'
    assert result.verification_complete
    assert result.report_path is not None
    journal = result.report_path.read_text(encoding='utf-8')
    assert 'статус запуска: отменён; полная сверка: True' in journal
    assert 'ОПЕРАЦИЯ ' not in journal
    assert list(collection.iterdir()) == [track]
    assert track.read_bytes() == original
    ui.prompt.assert_not_called()
    assert [event.state for event in events if isinstance(event, StageEvent)] == [
        'started',
        'completed',  # Directory and recovery
        'started',
        'completed',  # Scan and initial snapshot
        'started',
        'completed',  # Junk cleaning
        'started',
        'cancelled',  # Normalization
        'started',
        'completed',  # Final verification
    ]


def test_cancel_before_scan_records_incomplete_verification(tmp_path: Path) -> None:
    cancellation = Event()
    cancellation.set()
    result = run_cleanup(
        tmp_path,
        mode='safe',
        dry_run=True,
        interactor=Mock(spec=UserInteractor),
        report_directory=tmp_path / 'reports',
        cancellation=cancellation,
    )
    assert result.status == 'cancelled'
    assert not result.verification_complete
    assert result.report_path is not None
    assert 'статус запуска: отменён; полная сверка: False' in (
        result.report_path.read_text(encoding='utf-8')
    )


@pytest.mark.skipif(
    os.name != 'nt', reason='реальный rename доступен только на Windows/NTFS'
)
def test_cancel_after_first_real_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collection = tmp_path / 'collection'
    collection.mkdir()
    tracks = {
        write_mp3(collection / f'{artist} – Track.mp3', artist=artist, title='Track')
        for artist in ('First', 'Second')
    }
    original = {track: track.read_bytes() for track in tracks}
    ui = Mock(spec=UserInteractor)
    cancellation = Event()
    events: list[StageEvent | Operation] = []
    begin = Mock(wraps=pipeline_utils.begin_rename)
    monkeypatch.setattr(pipeline_utils, 'begin_rename', begin)

    def ask(question: Question, stop: Event) -> Answer:
        assert stop is cancellation
        assert question.input_kind == 'exclude'
        return Answer(())

    def observe(event: StageEvent | Operation) -> None:
        events.append(event)
        if (
            isinstance(event, Operation)
            and event.kind == 'rename'
            and event.result == 'успех'
        ):
            cancellation.set()

    result = run_cleanup(
        collection,
        mode='safe',
        dry_run=False,
        interactor=ui,
        report_directory=tmp_path / 'reports',
        cancellation=cancellation,
        ask=ask,
        on_event=observe,
    )

    assert result.status == 'cancelled'
    assert result.verification_complete
    [operation] = [
        event
        for event in events
        if isinstance(event, Operation) and event.kind == 'rename'
    ]
    source = Path(operation.path)
    assert operation.target is not None
    target = Path(operation.target)
    [untouched] = tracks - {source}
    begin.assert_called_once()
    assert operation.originals == (str(source),)
    assert operation.stage == 'Нормализация тире и пробелов'
    assert not operation.proposed
    assert set(collection.glob('*.mp3')) == {target, untouched}
    assert target.read_bytes() == original[source]
    assert untouched.read_bytes() == original[untouched]
    assert result.report_path is not None
    journal = result.report_path.read_text(encoding='utf-8')
    assert journal.count('ПЕРЕИМЕНОВАНИЕ ВЫПОЛНЕНО') == 1
    operations = [
        json.loads(line.split('ОПЕРАЦИЯ ', 1)[1])
        for line in journal.splitlines()
        if 'ОПЕРАЦИЯ ' in line
    ]
    assert [(entry['kind'], Path(entry['path'])) for entry in operations] == [
        ('recovery', source),
        ('rename', source),
    ]
    [totals] = [
        json.loads(line.split('ИТОГО ПО ФАЙЛАМ ', 1)[1])
        for line in journal.splitlines()
        if 'ИТОГО ПО ФАЙЛАМ ' in line
    ]
    assert totals == {'переименован': 1, 'не изменён': 1}
    assert 'статус запуска: отменён; полная сверка: True' in journal

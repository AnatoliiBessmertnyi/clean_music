"""Windows/NTFS acceptance through the Qt window and the real runner."""

import json
import os
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest

if os.name != 'nt':
    pytest.skip('требуется Windows/NTFS и PySide6', allow_module_level=True)

from mutagen.id3 import ID3  # noqa: E402
from PySide6.QtCore import QTimer  # type: ignore[import-not-found]  # noqa: E402
from PySide6.QtTest import QTest  # type: ignore[import-not-found]  # noqa: E402

import cleanup_gui as gui  # noqa: E402
import deep_review  # noqa: E402
from catalog_lookup import LookupBatch, LookupFile, SearchCandidate, SearchTerm  # noqa: E402
from cleanup_interaction import Answer, EventHandler, Question, ReviewRow, StageEvent  # noqa: E402
from cleanup_runner import CleanupResult, CleanupStatus  # noqa: E402
from report_events import Operation  # noqa: E402
from tests.test_pipeline_utils import Interactor  # noqa: E402
from tests.test_tag_publication import synthetic_audio  # noqa: E402
from tests.test_tag_repository import write_mp3  # noqa: E402


@pytest.mark.parametrize('dry_run', [False, True])
def test_review_dialog_defaults_to_skip_and_can_undo_selection(dry_run: bool) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    rows = (
        ReviewRow(
            Path('First.mp3'),
            'Old title',
            (('t', 'New filename'), ('f', 'Title: Old → New')),
        ),
        ReviewRow(
            Path('Second.mp3'),
            'Protected',
            (('e', 'Дополнить только title: Old → New, сохранив имя файла'),),
        ),
    )
    question = Question('mismatch_review', 'Review', '', (), (), 'review', rows)
    dialog = gui.PreviewDialog(question, window, dry_run=dry_run)
    first, second = dialog.review_actions
    buttons = dialog.findChild(gui.QDialogButtonBox)
    assert buttons is not None
    proceed, stop = buttons.buttons()
    empty = 'Продолжить прогноз без правок' if dry_run else 'Продолжить без правок'
    assert proceed.text() == empty
    assert not proceed.icon().isNull() and not stop.icon().isNull()
    assert dialog.answer().value == ('n', 'n')
    first.setCurrentIndex(1)
    assert dialog.answer().value == ('t', 'n')
    second.setCurrentIndex(1)
    assert proceed.text() == (
        'Учесть в прогнозе (2)' if dry_run else 'Применить 2 правок'
    )
    summary = dialog.findChild(gui.QPlainTextEdit)
    assert summary is not None
    assert 'First.mp3\nNew filename' in summary.toPlainText()
    assert 'Second.mp3\nДополнить только title: Old → New' in summary.toPlainText()
    first.setCurrentIndex(2)
    assert dialog.answer().value == ('f', 'e')
    assert 'First.mp3\nTitle: Old → New' in summary.toPlainText()
    assert 'New filename' not in summary.toPlainText()
    first.setCurrentIndex(0)
    assert 'First.mp3' not in summary.toPlainText()
    second.setCurrentIndex(0)
    assert proceed.text() == empty and not summary.toPlainText()
    assert dialog.answer().value == ('n', 'n')
    dialog.deleteLater()
    window.deleteLater()
    app.processEvents()


def test_safe_cleanup_runs_without_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    dry_runs: list[bool] = []

    def record_run(*, dry_run: bool) -> None:
        dry_runs.append(dry_run)

    monkeypatch.setattr(window, 'start_run', record_run)
    assert window.safe.isChecked() and not window.dry_run
    assert 'Точные копии сохраняются' in window.mode_description.text()
    assert window.preview.text() == 'Предпросмотр'
    assert window.apply.text() == 'Запустить очистку…'
    assert not window.apply.isEnabled() and not window.preview.isEnabled()
    window.directory.setText(str(tmp_path))
    window.apply.click()
    window.preview.click()
    assert dry_runs == [False, True]
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize('dry_run', [False, True])
def test_cleanup_result_filter_keeps_summary_and_visible_details(dry_run: bool) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    window.resize(window.minimumSize())
    window.show()
    window.dry_run = dry_run
    rows: list[gui.ResultRow]
    if dry_run:
        ready = gui.PreviewRow(
            Path('ready.mp3'),
            'ready.mp3',
            None,
            None,
            None,
            None,
            True,
            False,
            False,
            (),
        )
        rows = [
            ready,
            replace(
                ready,
                path=Path('conflict.mp3'),
                conflict=True,
                notes=('Файл уже существует',),
            ),
            replace(ready, path=Path('skipped.mp3'), proposed=False, skipped=True),
        ]
    else:
        rows = [
            Operation('rename', 'ready.mp3', 'успех', ''),
            Operation('rename', 'conflict.mp3', 'конфликт', 'Файл уже существует'),
            Operation('scan', 'skipped.mp3', 'пропуск', 'Пропущенный файл'),
        ]
    window.finish_run(None, rows, '')
    summary = window.summary.text()
    assert not window.attention_only.icon().isNull()
    assert 'ready.mp3' in window.details.toPlainText()

    window.attention_only.setFocus()
    QTest.keyClick(window.attention_only, gui.Qt.Key.Key_Space)
    assert window.attention_only.isChecked()
    assert window.table.isRowHidden(0)
    assert not any(window.table.isRowHidden(row) for row in (1, 2))
    assert 'Файл уже существует' in window.details.toPlainText()
    assert window.summary.text() == summary

    QTest.keyClick(window.attention_only, gui.Qt.Key.Key_Space)
    assert not any(window.table.isRowHidden(row) for row in range(3))
    window.finish_run(None, rows[:1], '')
    window.attention_only.click()
    assert window.table.isRowHidden(0)
    assert not window.details.toPlainText()
    assert window.details.placeholderText() == 'Нет результатов, требующих внимания'
    window.close()
    app.processEvents()


@pytest.mark.parametrize(
    ('status', 'dry_run', 'heading'),
    [
        ('completed', True, 'Предпросмотр завершён'),
        ('cancelled', True, 'Предпросмотр отменён'),
        ('cancelled', False, 'Очистка отменена'),
        ('failed', False, 'Сбой очистки'),
        ('report_unavailable', False, 'Очистка не начата'),
    ],
)
def test_cleanup_result_without_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: CleanupStatus,
    dry_run: bool,
    heading: str,
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    track = str(tmp_path / 'track.mp3')

    def run_cleanup(
        directory: Path, *, on_event: EventHandler, **options: object
    ) -> CleanupResult:
        if status != 'report_unavailable':
            on_event(
                Operation(
                    'tags',
                    track,
                    'ПРЕДЛОЖЕНИЕ' if dry_run else 'успех',
                    '',
                    proposed=dry_run,
                    originals=(track,),
                )
            )
            on_event(
                Operation(
                    'rename',
                    track,
                    'отказ',
                    'Имя занято',
                    proposed=dry_run,
                    originals=(track,),
                )
            )
        return CleanupResult(status, tmp_path / 'missing.log', False)

    monkeypatch.setattr(gui, 'run_cleanup', run_cleanup)
    window.directory.setText(str(tmp_path))
    window.start_run(dry_run=dry_run)
    deadline = monotonic() + 5
    while window.running and monotonic() < deadline:
        app.processEvents()
        sleep(0.005)
    assert not window.running
    assert window.heading.text() == heading
    assert window.report_status.text() == 'Отчёт недоступен'
    assert not window.open_report.isEnabled() and not window.save_report.isEnabled()
    if status == 'report_unavailable':
        assert not window.model.rows
        assert 'нет подтверждённых данных' in window.summary.text()
    else:
        assert len(window.model.rows) == 2
        assert 'Сверка: неполная' in window.summary.text()
        window.attention_only.click()
        assert window.table.isRowHidden(0) and not window.table.isRowHidden(1)
        details = window.details.toPlainText()
        assert (
            'Переименование' in details
            and 'отказ' in details
            and 'Имя занято' in details
        )
        if dry_run:
            assert 'Записей без сверки: 2' in window.summary.text()
            assert 'теги записаны' not in details
        else:
            assert 'Подтверждённые операции: 1' in window.summary.text()
            assert 'теги записаны' in details
    window.close()


def test_review_can_search_selected_rows_and_keep_skip_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    paths = (tmp_path / 'One.mp3', tmp_path / 'Two.mp3')
    original = {path: write_mp3(path, artist='Artist').read_bytes() for path in paths}
    search_term = SearchTerm('Fixture track', 'Artist')
    calls = []

    def fetch(term: SearchTerm, _stop: Event) -> tuple[SearchCandidate, ...]:
        calls.append(term)
        return (SearchCandidate('Artist', 'Fixture track', 'Album', 180000, ''),)

    lookup = LookupBatch(
        {
            index: LookupFile(search_term, path, 'Artist', '', True)
            for index, path in enumerate(paths)
        },
        fetch=fetch,
    )
    rows = tuple(ReviewRow(path, 'Missing title', ()) for path in paths)
    question = Question('mismatch_review', 'Review', '', (), (), 'review', rows, lookup)
    dialog = gui.PreviewDialog(question, window, dry_run=False)
    dialog.show()
    monkeypatch.setattr(
        gui.QMessageBox, 'question', lambda *_: gui.QMessageBox.StandardButton.No
    )
    controls = {
        button.text(): button for button in dialog.findChildren(gui.QPushButton)
    }
    search = controls['Найти данные для выбранных']
    stop = controls['Остановить поиск']
    table = dialog.findChild(gui.QTableWidget)
    assert table is not None
    cell = table.item(0, 3)
    assert cell is not None
    table.setCurrentCell(0, 0)
    _, details = dialog.findChildren(gui.QPlainTextEdit)
    assert not search.isEnabled() and not stop.isEnabled()
    cell.setCheckState(gui.Qt.CheckState.Checked)
    assert search.isEnabled()
    cell.setCheckState(gui.Qt.CheckState.Unchecked)
    assert not search.isEnabled()
    assert not calls
    controls['Отметить доступные'].click()
    search.click()
    assert not calls and not lookup.pending
    monkeypatch.setattr(
        gui.QMessageBox, 'question', lambda *_: gui.QMessageBox.StandardButton.Yes
    )
    search.click()
    assert not search.isEnabled() and stop.isEnabled()
    deadline = monotonic() + 2
    while dialog.review_actions[1].count() < 2 and monotonic() < deadline:
        app.processEvents()
        sleep(0.005)
    assert calls == [search_term]
    assert not search.isEnabled() and not stop.isEnabled()
    assert cell.text() == 'Найдены варианты'
    assert 'Fixture track' in details.toPlainText()
    assert dialog.answer().value == ('n', 'n')
    assert all(path.read_bytes() == data for path, data in original.items())
    dialog.review_actions[0].setCurrentIndex(1)
    assert dialog.answer().value == ('c1', 'n')
    dialog.reject()
    dialog.deleteLater()
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    ('outcome', 'status', 'message'),
    [
        ('empty', 'Совпадений нет', 'Совпадений нет'),
        ('error', 'Ошибка поиска', 'Каталог недоступен или вернул ошибку'),
        ('stop', 'Поиск остановлен', 'Поиск остановлен'),
    ],
)
def test_review_shows_search_outcome_for_current_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    status: str,
    message: str,
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    paths = (tmp_path / 'One.mp3', tmp_path / 'Two.mp3')
    term = SearchTerm('Fixture track')
    entered = Event()

    def fetch(_term: SearchTerm, stop: Event) -> tuple[SearchCandidate, ...]:
        entered.set()
        if outcome == 'error':
            raise OSError
        if outcome == 'stop':
            stop.wait(2)
        return ()

    lookup = LookupBatch({0: LookupFile(term, paths[0], '', '', True)}, fetch=fetch)
    rows = tuple(ReviewRow(path, 'Missing tags', ()) for path in paths)
    question = Question('mismatch_review', 'Review', '', (), (), 'review', rows, lookup)
    dialog = gui.PreviewDialog(question, window, dry_run=False)
    dialog.show()
    monkeypatch.setattr(
        gui.QMessageBox, 'question', lambda *_: gui.QMessageBox.StandardButton.Yes
    )
    controls = {
        button.text(): button for button in dialog.findChildren(gui.QPushButton)
    }
    search = controls['Найти данные для выбранных']
    stop = controls['Остановить поиск']
    table = dialog.findChild(gui.QTableWidget)
    assert table is not None
    cell = table.item(0, 3)
    assert cell is not None
    _, details = dialog.findChildren(gui.QPlainTextEdit)
    table.setCurrentCell(0, 0)
    cell.setCheckState(gui.Qt.CheckState.Checked)
    search.click()
    assert cell.text() == details.toPlainText() == 'В очереди'
    assert not search.isEnabled() and stop.isEnabled()
    if outcome == 'stop':
        assert entered.wait(1)
        stop.click()
    deadline = monotonic() + 2
    while stop.isEnabled() and monotonic() < deadline:
        app.processEvents()
        sleep(0.005)
    assert not stop.isEnabled()
    assert search.isEnabled() == (outcome == 'stop')
    assert cell.text() == status and details.toPlainText() == message
    table.setCurrentCell(1, 0)
    assert details.toPlainText() == ''
    table.setCurrentCell(0, 0)
    assert details.toPlainText() == message
    assert dialog.answer().value == ('n', 'n')
    dialog.reject()
    dialog.deleteLater()
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    ('dry_run', 'decision', 'repair'),
    [
        (False, 'apply', True),
        (False, 'apply', False),
        (True, 'apply', True),
        (False, 'skip', True),
        (False, 'stop', True),
        (False, 'close', True),
    ],
)
def test_deep_review_is_confirmed_once(
    tmp_path: Path, dry_run: bool, decision: str, repair: bool
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    collection = tmp_path / 'collection'
    collection.mkdir()
    if repair:
        target = collection / 'Fixture - Full title.mp3'
        if not dry_run and decision == 'apply':
            synthetic_audio(target, artist='Fixture', title='Full')
        else:
            write_mp3(target, artist='Fixture', title='Full')
    else:
        target = write_mp3(
            collection / 'Different - Title.mp3', artist='Fixture', title='Title'
        )
    skipped = write_mp3(
        collection / 'Filename Artist - Song.mp3', artist='Tag Artist', title='Song'
    )
    original = {path: path.read_bytes() for path in (target, skipped)}
    questions: list[str] = []

    def ask(question: Question, _stop: Event) -> Answer | None:
        if question.kind == 'mismatch_review':
            questions.append(question.kind)
            dialog = gui.PreviewDialog(question, window, dry_run=dry_run)
            for row, action in zip(question.rows, dialog.review_actions, strict=True):
                if row.path == target and decision != 'skip':
                    identifier = 'e' if repair else 't'
                    action.setCurrentIndex(action.findData(identifier))
                    assert action.currentData() == identifier
            buttons = dialog.findChild(gui.QDialogButtonBox)
            assert buttons is not None
            proceed, stop = buttons.buttons()
            callback = (
                dialog.close
                if decision == 'close'
                else stop.click
                if decision == 'stop'
                else proceed.click
            )
            QTimer.singleShot(0, callback)
            accepted = dialog.exec() == gui.QDialog.DialogCode.Accepted
            answer = dialog.answer() if accepted else None
            dialog.deleteLater()
            return answer
        if question.input_kind == 'exclude':
            return Answer(())
        questions.append(question.kind)
        return Answer(question.default)

    result = gui.run_cleanup(
        collection,
        mode='deep',
        dry_run=dry_run,
        interactor=Interactor(),
        report_directory=tmp_path / 'logs',
        ask=ask,
    )
    assert questions == ['mismatch_review']
    assert result.status == (
        'cancelled' if decision in ('stop', 'close') else 'completed'
    )
    assert skipped.read_bytes() == original[skipped]
    if not repair:
        renamed = collection / 'Fixture - Title.mp3'
        assert not target.exists() and renamed.read_bytes() == original[target]
    elif not dry_run and decision == 'apply':
        assert ID3(target)['TIT2'].text == ['Full title']
    else:
        assert target.read_bytes() == original[target]
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize('mixed', [False, True])
def test_deep_gui_opens_review_only_for_unresolved_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mixed: bool,
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    collection = tmp_path / 'collection'
    collection.mkdir()
    local = write_mp3(collection / 'Artist - Local title.mp3', artist='artist')
    expected: set[Path] = set()
    if mixed:
        expected = {
            write_mp3(
                collection / 'Filename Artist - Song.mp3',
                artist='Tag Artist',
                title='Song',
            ),
            write_mp3(
                collection / 'Filename Artist - Partial title.mp3', artist='Tag Artist'
            ),
            write_mp3(
                collection / 'Fixture - Full title.mp3', artist='Fixture', title='Full'
            ),
            write_mp3(collection / 'Track 7.mp3', artist='Fixture'),
        }
    calls: list[SearchTerm] = []

    def fetch(term: SearchTerm, _stop: Event) -> tuple[SearchCandidate, ...]:
        calls.append(term)
        return ()

    monkeypatch.setattr(
        deep_review, 'LookupBatch', lambda files: LookupBatch(files, fetch=fetch)
    )
    reviewed: set[Path] = set()

    def ask(question: Question, _stop: Event) -> Answer:
        if question.kind == 'mismatch_review':
            reviewed.update(row.path for row in question.rows)
            assert question.lookup is not None
            unavailable = next(
                i for i, row in enumerate(question.rows) if row.path.stem == 'Track 7'
            )
            assert unavailable not in question.lookup.files
            assert 'Поиск iTunes пропущен' in question.rows[unavailable].description
            dialog = gui.PreviewDialog(question, window, dry_run=True)
            table = dialog.findChild(gui.QTableWidget)
            assert table is not None and table.item(unavailable, 3) is None
            assert all(action.currentData() == 'n' for action in dialog.review_actions)
            dialog.deleteLater()
            return dialog.answer()
        return (
            Answer(()) if question.input_kind == 'exclude' else Answer(question.default)
        )

    result = gui.run_cleanup(
        collection,
        mode='deep',
        dry_run=True,
        interactor=Interactor(),
        report_directory=tmp_path / 'logs',
        ask=ask,
    )
    assert result.status == 'completed'
    assert result.report_path is not None
    report = result.report_path.read_text(encoding='utf-8')
    assert ('потеря окончания названия' in report) == mixed
    assert reviewed == expected and not calls
    assert local.exists()
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    ('outcome', 'preview_first'),
    [('conflict', False), ('conflict', True), ('cancelled', True), ('failed', True)],
)
def test_real_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, preview_first: bool
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    collection = tmp_path / 'collection'
    collection.mkdir()
    originals = {
        write_mp3(collection / f'{artist} – Track.mp3', artist=artist, title='Track')
        for artist in ('First', 'Second')
    }
    original_bytes = {path: path.read_bytes() for path in originals}
    window.directory.setText(str(collection))
    window.modes.buttons()[1].click()
    window.show()
    questions: list[str] = []
    waiting_messages: list[str] = []
    resumed_stages: list[str] = []
    answer = gui.PreviewDialog.answer

    def observe_answer(dialog: gui.PreviewDialog) -> Answer:
        resumed_stages.append(window.stage.text())
        return answer(dialog)

    monkeypatch.setattr(gui.PreviewDialog, 'answer', observe_answer)
    answers = iter(
        [gui.QMessageBox.StandardButton.Cancel, gui.QMessageBox.StandardButton.Yes]
    )
    confirmations: list[tuple[str, str, str, str, bool]] = []
    timer = QTimer()

    def accept_question() -> None:
        dialog = gui.QApplication.activeModalWidget()
        if isinstance(dialog, gui.PreviewDialog):
            questions.append(dialog.windowTitle())
            waiting_messages.append(window.stage.text())
            dialog.accept()
        elif isinstance(dialog, gui.QMessageBox):
            launch = dialog.button(gui.QMessageBox.StandardButton.Yes)
            cancel = dialog.button(gui.QMessageBox.StandardButton.Cancel)
            confirmations.append(
                (
                    dialog.windowTitle(),
                    dialog.text(),
                    launch.text(),
                    cancel.text(),
                    dialog.defaultButton() == cancel,
                )
            )
            dialog.button(next(answers)).click()

    timer.timeout.connect(accept_question)
    timer.start(10)

    def wait_for_finish() -> None:
        deadline = monotonic() + 15
        while window.running and monotonic() < deadline:
            app.processEvents()
            sleep(0.005)
        assert not window.running

    if preview_first:
        window.start_preview()
        wait_for_finish()
        assert window.heading.text() == 'Предпросмотр завершён'
        assert questions and set(questions) == {'Решение для предпросмотра'}
        assert waiting_messages == ['Ожидаем вашего решения в открытом диалоге…']
        assert 'Ожидаем' not in window.stage.text()
        assert all(path.read_bytes() == data for path, data in original_bytes.items())
    else:
        assert window.report_path is None
    assert window.apply.isEnabled()
    window.apply.click()
    assert not window.running
    assert len(confirmations) == 1
    assert 'удалить подтверждённые точные копии' in window.mode_description.text()
    title, message, launch_label, cancel_label, cancel_default = confirmations[0]
    assert title == 'Подтверждение Deep'
    assert str(collection) in message and 'удалить' in message
    assert (launch_label, cancel_label, cancel_default) == (
        'Запустить Deep',
        'Отмена',
        True,
    )
    assert all(path.read_bytes() == data for path, data in original_bytes.items())

    late_conflicts: dict[Path, Path] = {}
    late_bytes: dict[Path, bytes] = {}
    renames = 0
    rename = Path.rename

    def rename_track(source: Path, destination: Path) -> Path:
        nonlocal renames
        if source in originals:
            renames += 1
            if outcome == 'conflict' and renames == 2:
                late_conflicts[source] = write_mp3(
                    destination, artist='Late', title='Target'
                )
                late_bytes[destination] = destination.read_bytes()
            elif outcome == 'failed' and renames == 2:
                raise RuntimeError('Синтетический сбой после переименования')
        return rename(source, destination)

    monkeypatch.setattr(Path, 'rename', rename_track)
    renamed = Event()
    resume = Event()
    observe = gui.PreviewWorker.observe

    def observe_operation(
        worker: gui.PreviewWorker, event: StageEvent | Operation
    ) -> None:
        observe(worker, event)
        if (
            outcome == 'cancelled'
            and isinstance(event, Operation)
            and (event.kind, event.result) == ('rename', 'успех')
        ):
            renamed.set()
            resume.wait(10)

    monkeypatch.setattr(gui.PreviewWorker, 'observe', observe_operation)

    stopping_status: list[tuple[str, str, str]] = []

    def stop_after_rename() -> None:
        if renamed.is_set() and not resume.is_set():
            window.stop.click()
            try:
                status = window.stage.text()
                phases = window.phases.text()
                window.progress_received.emit(
                    StageEvent('verification', 'started', 'verification', None, None)
                )
                stopping_status.extend(
                    [
                        ('Останавливается', status, phases),
                        (
                            window.heading.text(),
                            window.stage.text(),
                            window.phases.text(),
                        ),
                    ]
                )
            finally:
                resume.set()

    timer.timeout.connect(stop_after_rename)
    try:
        window.apply.click()
        assert confirmations == [confirmations[0]] * 2
        assert (
            window.running
            and not window.apply.isEnabled()
            and not window.preview.isEnabled()
        )
        wait_for_finish()
        assert 'Решение для очистки' in questions
        assert set(waiting_messages) == {'Ожидаем вашего решения в открытом диалоге…'}
        assert resumed_stages and all(
            stage.startswith('Этап ') for stage in resumed_stages
        )
        assert 'Ожидаем' not in window.stage.text()
        if outcome == 'cancelled':
            before, after = stopping_status
            assert before == after
            assert before[1] == 'Запрос принят. Ожидаем безопасной остановки…'
        assert (
            window.heading.text()
            == {
                'conflict': 'Очистка завершена',
                'cancelled': 'Очистка отменена',
                'failed': 'Сбой очистки',
            }[outcome]
        )
        assert 'Подтверждённые операции: 1' in window.summary.text()
        assert 'Сверка: полная' in window.summary.text()
        assert window.report_path is not None
        journal = window.report_path.read_text(encoding='utf-8')
        [success] = [
            row
            for row in window.model.rows
            if isinstance(row, Operation)
            and row.kind == 'rename'
            and row.result == 'успех'
        ]
        assert success.target is not None
        source, target = Path(success.path), Path(success.target)
        assert not source.exists()
        assert target.read_bytes() == original_bytes[source]
        [untouched] = originals - {source}
        assert untouched.read_bytes() == original_bytes[untouched]
        entries = [
            json.loads(line if line.startswith('{') else line.split('ОПЕРАЦИЯ ', 1)[1])
            for line in journal.splitlines()
            if line.startswith('{"type":"ОПЕРАЦИЯ"') or ' INFO ОПЕРАЦИЯ ' in line
        ]
        assert any(
            (entry['kind'], entry['result'], entry['path'], entry['target'])
            == ('rename', 'успех', str(source), str(target))
            for entry in entries
        )
        if outcome == 'conflict':
            [conflict] = [
                row
                for row in window.model.rows
                if isinstance(row, Operation) and row.result == 'конфликт'
            ]
            assert conflict.target == str(late_conflicts[untouched])
            assert (
                conflict.reason in journal
                and 'при выполнении rename' in conflict.reason
            )
            late_target = late_conflicts[untouched]
            assert late_target.read_bytes() == late_bytes[late_target]
            row_index = window.model.rows.index(conflict)
            window.table.selectRow(row_index)
            assert conflict.reason in window.details.toPlainText()
            app.processEvents()
            assert window.grab().save(str(tmp_path / 'result.png'))
        elif outcome == 'failed':
            assert 'Синтетический сбой после переименования' in journal
            assert 'Синтетический сбой после переименования' in window.message.text()
        else:
            assert 'статус запуска: отменён; полная сверка: True' in journal
        copy = tmp_path / 'copy.log'
        monkeypatch.setattr(
            gui.QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(copy), '')
        )
        window.save_report.click()
        assert copy.read_bytes() == window.report_path.read_bytes()
    finally:
        resume.set()
        timer.stop()
        timer.deleteLater()
        window.close()
        window.deleteLater()

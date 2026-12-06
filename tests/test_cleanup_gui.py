"""Windows/NTFS acceptance through the Qt window and the real runner."""

import json
import os
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest

if os.name != 'nt':
    pytest.skip('требуется Windows/NTFS и PySide6', allow_module_level=True)

from PySide6.QtCore import QTimer  # type: ignore[import-not-found]  # noqa: E402

import cleanup_gui as gui  # noqa: E402
from catalog_lookup import LookupBatch, LookupFile, SearchCandidate, SearchTerm  # noqa: E402
from cleanup_interaction import Question, ReviewRow, StageEvent  # noqa: E402
from report_events import Operation  # noqa: E402
from tests.test_tag_repository import write_mp3  # noqa: E402


def test_review_dialog_defaults_to_skip_and_can_undo_selection() -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    rows = (
        ReviewRow(Path('First.mp3'), 'Old title', (('t', 'New filename'),)),
        ReviewRow(Path('Second.mp3'), 'Protected', ()),
    )
    question = Question('mismatch_review', 'Review', '', (), (), 'review', rows)
    dialog = gui.PreviewDialog(question, window, dry_run=True)
    first, second = dialog.review_actions
    assert dialog.answer().value == ('n', 'n')
    assert second.count() == 1
    first.setCurrentIndex(1)
    assert dialog.answer().value == ('t', 'n')
    first.setCurrentIndex(0)
    assert dialog.answer().value == ('n', 'n')
    dialog.deleteLater()
    window.deleteLater()
    app.processEvents()


def test_review_can_search_selected_rows_and_keep_skip_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    paths = (tmp_path / 'One.mp3', tmp_path / 'Two.mp3')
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
    dialog = gui.PreviewDialog(question, window, dry_run=True)
    dialog.show()
    monkeypatch.setattr(
        gui.QMessageBox, 'question', lambda *_: gui.QMessageBox.StandardButton.Yes
    )
    controls = {
        button.text(): button for button in dialog.findChildren(gui.QPushButton)
    }
    assert not calls
    controls['Отметить доступные'].click()
    controls['Найти данные для выбранных'].click()
    deadline = monotonic() + 2
    while dialog.review_actions[1].count() < 2 and monotonic() < deadline:
        app.processEvents()
        sleep(0.005)
    assert calls == [search_term]
    assert dialog.answer().value == ('n', 'n')
    dialog.review_actions[0].setCurrentIndex(1)
    assert dialog.answer().value == ('c1', 'n')
    dialog.reject()
    dialog.deleteLater()
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize('outcome', ['conflict', 'cancelled', 'failed'])
def test_real_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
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
    answers = iter(
        [gui.QMessageBox.StandardButton.Cancel, gui.QMessageBox.StandardButton.Yes]
    )
    confirmations: list[str] = []
    timer = QTimer()

    def accept_question() -> None:
        dialog = gui.QApplication.activeModalWidget()
        if isinstance(dialog, gui.PreviewDialog):
            questions.append(dialog.windowTitle())
            dialog.accept()
        elif isinstance(dialog, gui.QMessageBox):
            confirmations.append(dialog.windowTitle())
            dialog.button(next(answers)).click()

    timer.timeout.connect(accept_question)
    timer.start(10)

    def wait_for_finish() -> None:
        deadline = monotonic() + 15
        while window.running and monotonic() < deadline:
            app.processEvents()
            sleep(0.005)
        assert not window.running

    window.start_preview()
    wait_for_finish()
    assert window.heading.text() == 'Предпросмотр завершён'
    assert questions and set(questions) == {'Решение для предпросмотра'}
    assert all(path.read_bytes() == data for path, data in original_bytes.items())
    window.apply.click()
    assert not window.running
    assert len(confirmations) == 1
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

    def stop_after_rename() -> None:
        if renamed.is_set() and not resume.is_set():
            window.stop.click()
            assert window.heading.text() == 'Останавливается'
            resume.set()

    timer.timeout.connect(stop_after_rename)
    try:
        window.apply.click()
        assert confirmations == ['Подтверждение Deep'] * 2
        assert (
            window.running
            and not window.apply.isEnabled()
            and not window.preview.isEnabled()
        )
        wait_for_finish()
        assert 'Решение для очистки' in questions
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
        window.close()

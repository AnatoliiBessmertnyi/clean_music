"""Приёмка экспорта через окно Qt на синтетических MP3."""

import json
import os
import subprocess
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any

import pytest

if os.name != 'nt':
    pytest.skip(
        'для экспорта GUI требуется Windows/NTFS и PySide6', allow_module_level=True
    )

import cleanup_gui as gui  # noqa: E402
import export_gui  # noqa: E402
from audio_verification import find_ffmpeg_tool  # noqa: E402
from export_publication import windows_local_ntfs  # noqa: E402
from tests.test_mp3_loudness import _make_mp3  # noqa: E402


@pytest.mark.parametrize('stop', [False, True])
def test_export_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: bool
) -> None:
    if not windows_local_ntfs(tmp_path):
        pytest.skip('публикация требует локальный NTFS')
    ffmpeg = find_ffmpeg_tool('ffmpeg')
    if ffmpeg is None or find_ffmpeg_tool('ffprobe') is None:
        pytest.skip('для экспорта нужны ffmpeg и ffprobe')
    source, destination = tmp_path / 'source', tmp_path / 'destination'
    source.mkdir()
    destination.mkdir()
    normal = 'обычный.mp3'
    peak = 'peak.mp3'
    occupied = 'occupied.mp3'
    broken = 'broken.mp3'
    _make_mp3(ffmpeg, source / normal, '0.04*sin(2*PI*997*t)')
    _make_mp3(
        ffmpeg,
        source / peak,
        r'0.015*sin(2*PI*997*t)+0.95*cos(2*PI*19501*t)*between(t\,1\,1.001)',
    )
    (source / occupied).write_bytes((source / normal).read_bytes())
    (destination / occupied).write_bytes(b'occupied')
    (source / broken).write_bytes(b'damaged synthetic file')
    originals = {path: path.read_bytes() for path in source.iterdir()}

    published = Event()
    resume = Event()
    export = export_gui.export_mp3

    def pause_after_publication(
        path: Path, status: str, fields: dict[str, object]
    ) -> None:
        page.entry_received.emit(path, status, fields)
        if status in ('published', 'peak_limited') and not published.is_set():
            published.set()
            resume.wait(20)

    def observed_export(source: Path, destination: Path, **options: Any) -> int:
        return export(
            source, destination, **{**options, 'on_entry': pause_after_publication}
        )

    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.PreviewWindow()
    page = window.export_page
    try:
        if stop:
            monkeypatch.setattr(export_gui, 'export_mp3', observed_export)
        window.show()
        window.tabs.setCurrentWidget(page)
        page.source.setText(str(source))
        page.destination.setText(str(destination))
        page.start.click()
        assert page.running and not window.tabs.isTabEnabled(0)
        deadline = monotonic() + 55
        while page.running and monotonic() < deadline:
            app.processEvents()
            if stop and published.is_set() and not resume.is_set():
                page.stop.click()
                message = page.message.text()
                assert page.heading.text() == 'Экспорт останавливается'
                assert 'Запрос принят' in message
                assert 'Уже опубликованные копии сохранятся' in message
                page.progress_received.emit('Запоздалый этап экспорта')
                assert page.message.text() == message
                resume.set()
            sleep(0.005)
        assert not page.running and window.tabs.isTabEnabled(0)
        assert page.report_path is not None
        assert page.report_status.text() == 'Отчёт доступен'
        assert page.open_report.isEnabled() and page.open_folder.isEnabled()
        opened: list[str] = []
        monkeypatch.setattr(
            export_gui,
            'QDesktopServices',
            type(
                'Desktop',
                (),
                {'openUrl': lambda url: opened.append(url.toLocalFile()) or True},
            ),
        )
        page.open_report.click()
        page.open_folder.click()
        assert list(map(Path, opened)) == [page.report_path, destination]

        entries = [
            json.loads(line)
            for line in page.report_path.read_text(encoding='utf-8').splitlines()
        ]
        assert page.table.topLevelItemCount() == len(entries)
        copies = set()
        for index, row in enumerate(entries):
            item = page.table.topLevelItem(index)
            assert item.text(0) == row['path']
            assert item.text(1) == export_gui.RESULT_LABELS[row['status']]
            page.table.setCurrentItem(item)
            details = page.details.toPlainText()
            if row['status'] in ('published', 'peak_limited'):
                copies.add(row['path'])
                assert (
                    f'{row["source_lufs"]:.2f} → {row["output_lufs"]:.2f} LUFS'
                    in details
                )
                assert f'{row["output_dbtp"]:.2f} dBTP' in details
                if row['status'] == 'peak_limited':
                    assert 'Усиление ограничено потолком' in details
            else:
                assert row['reason'].splitlines()[0] in details
        if stop:
            assert page.heading.text() == 'Экспорт остановлен'
            assert page.message.text() == 'Опубликованные копии сохранены.'
            assert len(copies) == 1
        else:
            assert page.heading.text() == 'Экспорт завершён с отказами'
            assert {row['path']: row['status'] for row in entries} == {
                normal: 'published',
                peak: 'peak_limited',
                occupied: 'skipped',
                broken: 'error',
            }
            summary = page.summary.text()
            ready = next(i for i, row in enumerate(entries) if row['path'] == normal)
            page.table.setCurrentItem(page.table.topLevelItem(ready))
            page.attention_only.click()
            visible = [
                page.table.topLevelItem(i).text(0)
                for i in range(len(entries))
                if not page.table.topLevelItem(i).isHidden()
            ]
            assert set(visible) == {occupied, broken}
            assert page.table.currentItem().text(0) == visible[0]
            assert visible[0] in page.details.toPlainText()
            assert page.summary.text() == summary
            page.attention_only.click()
            assert not any(
                page.table.topLevelItem(i).isHidden() for i in range(len(entries))
            )
        assert f'Готово: {len(copies)}' in page.summary.text()
        assert {path.name for path in destination.iterdir()} == {
            *copies,
            occupied,
            page.report_path.name,
        }
        for copy in copies:
            subprocess.run(
                [
                    ffmpeg,
                    '-v',
                    'error',
                    '-xerror',
                    '-err_detect',
                    'explode',
                    '-i',
                    str(destination / copy),
                    '-f',
                    'null',
                    '-',
                ],
                check=True,
                timeout=20,
            )
        assert {path: path.read_bytes() for path in source.iterdir()} == originals
        assert (destination / occupied).read_bytes() == b'occupied'
    finally:
        resume.set()
        window.close()


@pytest.mark.parametrize('outcome', ['completed', 'stopped', 'failed', 'unconfirmed'])
def test_export_result_without_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    app = gui.QApplication.instance() or gui.QApplication([])
    page = export_gui.ExportPage()
    requested = tmp_path / 'requested'
    requested.mkdir()
    actual = tmp_path / 'actual'
    actual.mkdir()

    def export(source: Path, destination: Path, **options: Any) -> int:
        if outcome == 'unconfirmed':
            raise OSError('Назначение не прошло проверку')
        report = actual / 'report.jsonl'
        report.touch()
        options['on_report'](report)
        options['on_entry'](Path('track.mp3'), 'skipped', {'reason': 'Уже существует'})
        report.unlink()
        if outcome == 'failed':
            raise OSError('Синтетический сбой после обработки трека')
        if outcome == 'stopped':
            raise export_gui.ExportCancelledError
        return 0

    monkeypatch.setattr(export_gui, 'export_mp3', export)
    page.source.setText(str(tmp_path / 'source'))
    page.destination.setText(str(requested))
    page.start.click()
    deadline = monotonic() + 5
    while page.running and monotonic() < deadline:
        app.processEvents()
        sleep(0.005)
    assert not page.running
    assert (
        page.heading.text()
        == {
            'completed': 'Экспорт завершён',
            'stopped': 'Экспорт остановлен',
            'failed': 'Экспорт прерван из-за ошибки',
            'unconfirmed': 'Экспорт прерван из-за ошибки',
        }[outcome]
    )
    assert page.report_status.text() == 'Отчёт недоступен'
    assert not page.open_report.isEnabled()
    assert page.open_folder.isEnabled() == (outcome != 'unconfirmed')
    opened: list[Path] = []

    def reject_open(url: Any) -> bool:
        opened.append(Path(url.toLocalFile()))
        return False

    monkeypatch.setattr(
        export_gui,
        'QDesktopServices',
        type('Desktop', (), {'openUrl': reject_open}),
    )
    page.show_folder()
    if outcome == 'unconfirmed':
        assert not opened
        assert page.table.topLevelItemCount() == 0
        assert 'Нет подтверждённых результатов' in page.summary.text()
    else:
        assert opened == [actual]
        assert 'Не удалось открыть' in page.message.text()
        assert page.table.topLevelItemCount() == 1
        assert 'Пропуски: 1' in page.summary.text()
        page.attention_only.click()
        assert 'Уже существует' in page.details.toPlainText()
    page.close()

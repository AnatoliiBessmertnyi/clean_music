"""Проверки команды экспорта на синтетических файлах."""

import errno
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TextIO

import pytest

import export_cli
from audio_verification import find_ffmpeg_tool
from export_publication import ExportDestinationError, windows_local_ntfs
from mp3_loudness import Loudness, NormalizedMP3
from tests.test_mp3_loudness import _make_mp3
from user_settings import settings_path


def test_startup_failure_leaves_destination_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, destination = tmp_path / 'source', tmp_path / 'output'
    source.mkdir()
    monkeypatch.setattr(export_cli, 'validate_export_roots', lambda *args: args)
    monkeypatch.setattr(export_cli, 'find_ffmpeg_tool', lambda _: None)

    assert export_cli.run_export([str(source), str(destination)]) == 1
    assert not destination.exists()
    assert export_cli.run_export([str(source)]) == 1


def test_mixed_export(tmp_path: Path) -> None:
    if not windows_local_ntfs(tmp_path):
        pytest.skip('для реальной публикации нужен локальный Windows/NTFS')
    ffmpeg = find_ffmpeg_tool('ffmpeg')
    if ffmpeg is None or find_ffmpeg_tool('ffprobe') is None:
        pytest.skip('для CLI нужны ffmpeg и ffprobe')
    source, destination = tmp_path / 'source', tmp_path / 'output'
    normal = Path('Альбом/обычный.MP3')
    peak = Path('peak.mp3')
    conflict = Path('occupied.mp3')
    broken = Path('broken.mp3')
    (source / normal.parent).mkdir(parents=True)
    destination.mkdir()
    _make_mp3(ffmpeg, source / normal, '0.04*sin(2*PI*997*t)')
    _make_mp3(
        ffmpeg,
        source / peak,
        r'0.015*sin(2*PI*997*t)+0.95*cos(2*PI*19501*t)*between(t\,1\,1.001)',
    )
    (source / conflict).write_bytes((source / normal).read_bytes())
    (source / broken).write_bytes(b'damaged synthetic file')
    (destination / conflict).write_bytes(b'occupied')
    originals = {
        path: (source / path).read_bytes() for path in (normal, peak, conflict, broken)
    }

    def run(output: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, dict]]:
        child = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / 'main.py'),
                'export-mp3',
                str(source),
                str(output),
            ],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
            encoding='utf-8',
            timeout=60,
            check=False,
        )
        (report,) = output.glob('export-mp3-*.jsonl')
        assert str(report) in child.stdout
        rows = [
            json.loads(line) for line in report.read_text(encoding='utf-8').splitlines()
        ]
        return child, {row['path']: row for row in rows}

    child, rows = run(destination)
    assert child.returncode == 1, child.stderr
    assert {path: row['status'] for path, row in rows.items()} == {
        normal.as_posix(): 'published',
        peak.as_posix(): 'peak_limited',
        conflict.as_posix(): 'skipped',
        broken.as_posix(): 'error',
    }
    assert rows[conflict.as_posix()]['reason']
    assert rows[broken.as_posix()]['reason']
    for path in (normal, peak):
        row = rows[path.as_posix()]
        assert row['output_dbtp'] <= -1
        assert row['deviation_lu'] == pytest.approx(row['output_lufs'] + 18)
        assert all(
            isinstance(row[key], (float, int))
            for key in ('source_lufs', 'source_dbtp', 'gain_db')
        )
        assert (destination / path).stat().st_size > 0
    assert abs(rows[normal.as_posix()]['deviation_lu']) <= 0.5
    assert rows[peak.as_posix()]['deviation_lu'] < -0.5
    assert {path: (source / path).read_bytes() for path in originals} == originals
    assert (destination / conflict).read_bytes() == b'occupied'
    assert {
        path.relative_to(destination)
        for path in destination.rglob('*')
        if path.is_file() and path.suffix != '.jsonl'
    } == {normal, peak, conflict}

    (source / broken).unlink()
    repeat = tmp_path / 'repeat'
    repeat.mkdir()
    (repeat / conflict).write_bytes(b'occupied')
    child, rows = run(repeat)
    assert child.returncode == 0, child.stderr
    assert rows[peak.as_posix()]['status'] == 'peak_limited'
    assert rows[conflict.as_posix()]['status'] == 'skipped'
    assert not settings_path().exists()


@pytest.mark.parametrize(
    'failure',
    [
        ExportDestinationError('destination'),
        OSError(errno.ENOSPC, 'full'),
        KeyboardInterrupt(),
    ],
)
def test_fatal_track_stops_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    visited = []

    def publish(source: Path, destination: Path, relative: Path) -> NormalizedMP3:
        visited.append(relative)
        if relative == Path('bad.mp3'):
            raise failure
        target = destination / relative
        target.write_bytes(b'published')
        return NormalizedMP3(target, Loudness(-20, -5), Loudness(-18, -3), 2, 1, False)

    monkeypatch.setattr(
        export_cli,
        'iter_export_mp3s',
        lambda *args, **kwargs: iter(map(Path, ('ok.mp3', 'bad.mp3', 'later.mp3'))),
    )
    monkeypatch.setattr(export_cli, 'publish_export_mp3', publish)
    with (
        (tmp_path / 'report').open('w', encoding='utf-8') as report,
        pytest.raises(type(failure)),
    ):
        export_cli._export_tracks(tmp_path, tmp_path, report)
    assert visited == [Path('ok.mp3'), Path('bad.mp3')]
    assert (tmp_path / 'ok.mp3').read_bytes() == b'published'
    assert '"error"' in (tmp_path / 'report').read_text(encoding='utf-8')


def test_report_failure_stops_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visited = []

    def publish(source: Path, destination: Path, relative: Path) -> NormalizedMP3:
        visited.append(relative)
        target = destination / relative
        target.write_bytes(b'published')
        return NormalizedMP3(target, Loudness(-20, -5), Loudness(-18, -3), 2, 1, False)

    def fail(report: TextIO, relative: Path, status: str, **fields: object) -> None:
        raise OSError('report')

    monkeypatch.setattr(
        export_cli,
        'iter_export_mp3s',
        lambda *args, **kwargs: iter(map(Path, ('ok.mp3', 'later.mp3'))),
    )
    monkeypatch.setattr(export_cli, 'publish_export_mp3', publish)
    monkeypatch.setattr(export_cli, '_write_entry', fail)
    with (
        (tmp_path / 'report').open('w', encoding='utf-8') as report,
        pytest.raises(OSError, match='report'),
    ):
        export_cli._export_tracks(tmp_path, tmp_path, report)
    assert visited == [Path('ok.mp3')]
    assert (tmp_path / 'ok.mp3').read_bytes() == b'published'

"""Неинтерактивный запуск экспорта MP3 и отчёт о его результатах."""

import errno
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import IO

from audio_verification import FFMPEG_CREATION_FLAGS, find_ffmpeg_tool, find_ffprobe
from export_publication import (
    ExportConflictError,
    ExportDestinationError,
    guarded_export_destination,
    iter_export_mp3s,
    publish_export_mp3,
    validate_export_roots,
)
from mp3_loudness import LoudnessError, LoudnessFailure


class ExportCancelledError(Exception):
    """Запрошена остановка между треками."""


def _tool_output(command: str, option: str) -> str:
    result = subprocess.run(
        [command, '-hide_banner', option],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding='utf-8',
        errors='replace',
        creationflags=FFMPEG_CREATION_FLAGS,
        check=False,
    )
    if result.returncode:
        raise OSError(f'{command} {option}: {result.stderr.strip()}')
    return result.stdout


def _check_tools() -> None:
    ffmpeg = find_ffmpeg_tool('ffmpeg')
    if ffmpeg is None:
        raise OSError('FFmpeg не найден в PATH')
    ffprobe = find_ffprobe()
    _tool_output(ffmpeg, '-version')
    _tool_output(ffprobe, '-version')
    for command, option, required in (
        (ffmpeg, '-filters', ('loudnorm', 'aresample', 'astats', 'volume')),
        (ffmpeg, '-encoders', ('libmp3lame', 'pcm_s16le')),
        (ffmpeg, '-decoders', ('mp3',)),
        (ffmpeg, '-muxers', ('mp3', 'null')),
        (ffmpeg, '-demuxers', ('mp3',)),
        (ffmpeg, '-protocols', ('file', 'pipe')),
        (ffprobe, '-demuxers', ('mp3',)),
        (ffprobe, '-protocols', ('file',)),
    ):
        names = re.findall(
            r'^[ \t]*(?:[A-Z.]+[ \t]+)?([\w,]+)(?:[ \t]|$)',
            _tool_output(command, option),
            re.M,
        )
        available = {name for group in names for name in group.split(',')}
        missing = set(required) - available
        if missing:
            raise OSError(
                f'{command} {option}: отсутствуют {", ".join(sorted(missing))}'
            )


def _write_entry(
    report: IO[str], relative: Path, status: str, **fields: object
) -> None:
    record = {'path': relative.as_posix(), 'status': status, **fields}
    report.write(json.dumps(record, ensure_ascii=False) + '\n')
    report.flush()
    os.fsync(report.fileno())


def _export_tracks(
    source: Path,
    destination: Path,
    report: IO[str],
    *,
    cancellation: Event | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_entry: Callable[[Path, str, dict[str, object]], None] | None = None,
) -> int:
    def checkpoint() -> None:
        if cancellation is not None and cancellation.is_set():
            raise ExportCancelledError

    def record(relative: Path, status: str, **fields: object) -> None:
        _write_entry(report, relative, status, **fields)
        if on_entry is not None:
            on_entry(relative, status, fields)

    def skip(relative: Path, reason: str) -> None:
        record(relative, 'skipped', reason=reason)

    failed = False

    def record_failure(relative: Path, exc: OSError) -> None:
        nonlocal failed
        notes = getattr(exc, '__notes__', ())
        reason = '\n'.join((str(exc), *notes))
        record(relative, 'error', reason=reason)
        if (
            isinstance(exc, ExportDestinationError)
            or exc.errno in (errno.ENOSPC, errno.EDQUOT)
            or getattr(exc, 'winerror', None) in (39, 112)
            or notes
        ):
            raise exc
        failed = True

    if on_progress is not None:
        on_progress('Поиск MP3')
    for relative in iter_export_mp3s(
        source, on_skip=skip, on_error=record_failure, checkpoint=checkpoint
    ):
        checkpoint()
        if on_progress is not None:
            on_progress(f'Обработка трека · {relative.as_posix()}')
        try:
            result = publish_export_mp3(source, destination, relative)
        except ExportConflictError as exc:
            skip(relative, str(exc))
        except KeyboardInterrupt:
            record(relative, 'error', reason='прервано пользователем')
            raise
        except OSError as exc:
            if (
                isinstance(exc, LoudnessError)
                and exc.reason
                in (
                    LoudnessFailure.SILENCE,
                    LoudnessFailure.TOO_SHORT,
                )
                and not getattr(exc, '__notes__', ())
            ):
                skip(relative, str(exc))
            else:
                record_failure(relative, exc)
        else:
            record(
                relative,
                'peak_limited' if result.peak_limited else 'published',
                source_lufs=result.source.integrated_lufs,
                source_dbtp=result.source.true_peak_dbtp,
                output_lufs=result.output.integrated_lufs,
                output_dbtp=result.output.true_peak_dbtp,
                gain_db=result.gain_db,
                deviation_lu=result.deviation_lu,
            )
        checkpoint()
        if on_progress is not None:
            on_progress('Поиск MP3')
    return int(failed)


def export_mp3(
    source: Path,
    destination: Path,
    *,
    on_report: Callable[[Path], None],
    cancellation: Event | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_entry: Callable[[Path, str, dict[str, object]], None] | None = None,
) -> int:
    """Выполняет общий запуск CLI и GUI с отчётом и публикацией без замены."""
    if on_progress is not None:
        on_progress('Проверка папок и FFmpeg/ffprobe')
    source, destination = validate_export_roots(source, destination)
    _check_tools()
    if cancellation is not None and cancellation.is_set():
        raise ExportCancelledError
    with (
        guarded_export_destination(source, destination),
        tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            errors='backslashreplace',
            prefix='export-mp3-',
            suffix='.jsonl',
            dir=destination,
            delete=False,
        ) as report,
    ):
        on_report(Path(report.name))
        return _export_tracks(
            source,
            destination,
            report.file,
            cancellation=cancellation,
            on_progress=on_progress,
            on_entry=on_entry,
        )


def run_export(args: list[str]) -> int:
    usage = 'Использование: python main.py export-mp3 <источник> <назначение>\n'
    if args in (['-h'], ['--help']):
        sys.stdout.write(usage)
        return 0
    if len(args) != 2 or not all(arg.strip() for arg in args):
        sys.stderr.write(usage)
        return 1

    def announce_report(path: Path) -> None:
        sys.stdout.write(f'Отчёт экспорта: {path}\n')

    try:
        return export_mp3(
            Path(args[0]),
            Path(args[1]),
            on_report=announce_report,
        )
    except KeyboardInterrupt:
        sys.stderr.write('Экспорт прерван пользователем.\n')
    except OSError as exc:
        sys.stderr.write(f'Экспорт остановлен: {exc}\n')
    return 1

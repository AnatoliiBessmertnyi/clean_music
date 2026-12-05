"""Неинтерактивный запуск экспорта MP3 и отчёт о его результатах."""

import errno
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import IO

from audio_verification import find_ffmpeg_tool, find_ffprobe
from export_publication import (
    ExportConflictError,
    ExportDestinationError,
    guarded_export_destination,
    iter_export_mp3s,
    publish_export_mp3,
    validate_export_roots,
)
from mp3_loudness import LoudnessError, LoudnessFailure


def _tool_output(command: str, option: str) -> str:
    result = subprocess.run(
        [command, '-hide_banner', option],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding='utf-8',
        errors='replace',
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


def _export_tracks(source: Path, destination: Path, report: IO[str]) -> int:
    def skip(relative: Path, reason: str) -> None:
        _write_entry(report, relative, 'skipped', reason=reason)

    failed = False

    def record_failure(relative: Path, exc: OSError) -> None:
        nonlocal failed
        notes = getattr(exc, '__notes__', ())
        reason = '\n'.join((str(exc), *notes))
        _write_entry(report, relative, 'error', reason=reason)
        if (
            isinstance(exc, ExportDestinationError)
            or exc.errno in (errno.ENOSPC, errno.EDQUOT)
            or getattr(exc, 'winerror', None) in (39, 112)
            or notes
        ):
            raise exc
        failed = True

    for relative in iter_export_mp3s(source, on_skip=skip, on_error=record_failure):
        try:
            result = publish_export_mp3(source, destination, relative)
        except ExportConflictError as exc:
            skip(relative, str(exc))
        except KeyboardInterrupt:
            _write_entry(report, relative, 'error', reason='прервано пользователем')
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
            _write_entry(
                report,
                relative,
                'peak_limited' if result.peak_limited else 'published',
                source_lufs=result.source.integrated_lufs,
                source_dbtp=result.source.true_peak_dbtp,
                output_lufs=result.output.integrated_lufs,
                output_dbtp=result.output.true_peak_dbtp,
                gain_db=result.gain_db,
                deviation_lu=result.deviation_lu,
            )
    return int(failed)


def run_export(args: list[str]) -> int:
    usage = 'Использование: python main.py export-mp3 <источник> <назначение>\n'
    if args in (['-h'], ['--help']):
        sys.stdout.write(usage)
        return 0
    if len(args) != 2 or not all(arg.strip() for arg in args):
        sys.stderr.write(usage)
        return 1
    try:
        source, destination = validate_export_roots(Path(args[0]), Path(args[1]))
        _check_tools()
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
            sys.stdout.write(f'Отчёт экспорта: {report.name}\n')
            return _export_tracks(source, destination, report.file)
    except KeyboardInterrupt:
        sys.stderr.write('Экспорт прерван пользователем.\n')
    except OSError as exc:
        sys.stderr.write(f'Экспорт остановлен: {exc}\n')
    return 1

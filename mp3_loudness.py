"""Подготовка временной MP3-копии с проверенной громкостью."""

import errno
import json
import math
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from audio_verification import FFMPEG_CREATION_FLAGS, find_ffmpeg_tool, find_ffprobe

_TARGET_LUFS = -18.0
_TOLERANCE_LU = 0.5
_PEAK_LIMIT_DBTP = -1.0
_PEAK_RETRY_MARGIN_DB = 0.05
_MAX_ATTEMPTS = 3
_TRUE_PEAK_RATE = 192_000
_MIN_SAMPLES = _TRUE_PEAK_RATE * 400 // 1000


class LoudnessFailure(StrEnum):
    SILENCE = 'silence'
    TOO_SHORT = 'too_short'
    DAMAGED_MP3 = 'damaged_mp3'
    UNVERIFIED = 'unverified'


class LoudnessError(OSError):
    def __init__(self, reason: LoudnessFailure, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Loudness:
    integrated_lufs: float
    true_peak_dbtp: float


@dataclass(frozen=True)
class NormalizedMP3:
    path: Path
    source: Loudness
    output: Loudness
    gain_db: float
    attempts: int
    peak_limited: bool

    @property
    def deviation_lu(self) -> float:
        return self.output.integrated_lufs - _TARGET_LUFS


def _run(ffmpeg: str, source: Path, *output: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            ffmpeg,
            '-hide_banner',
            '-nostdin',
            '-nostats',
            '-xerror',
            '-err_detect',
            'explode',
            '-protocol_whitelist',
            'file',
            '-f',
            'mp3',
            '-i',
            str(source.absolute()),
            '-map',
            '0:a:0',
            *output,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        encoding='utf-8',
        errors='replace',
        creationflags=FFMPEG_CREATION_FLAGS,
        check=False,
    )


def _measure(ffmpeg: str, path: Path, *, source: bool) -> Loudness:
    # astats видит декодированные сэмплы без задержки и дополнения MP3.
    # После передискретизации его peak даёт больше знаков, чем JSON loudnorm.
    result = _run(
        ffmpeg,
        path,
        '-af',
        f'aresample={_TRUE_PEAK_RATE}:osf=dbl,'
        'astats=measure_perchannel=none:measure_overall=Peak_level+Number_of_samples,'
        'loudnorm=print_format=json',
        '-f',
        'null',
        '-',
    )
    if result.returncode:
        reason = LoudnessFailure.DAMAGED_MP3 if source else LoudnessFailure.UNVERIFIED
        raise LoudnessError(reason, f'FFmpeg не смог декодировать MP3: {result.stderr}')

    try:
        (samples,) = re.findall(r'Number of samples: (\d+)', result.stderr)
        (peak,) = re.findall(r'Peak level dB: (\S+)', result.stderr)
        (summary,) = re.findall(r'\{\s*"input_i"[^{}]+\}', result.stderr)
        integrated_lufs = float(json.loads(summary)['input_i'])
        true_peak_dbtp = float(peak)
    except (ValueError, KeyError, TypeError) as exc:
        raise LoudnessError(
            LoudnessFailure.UNVERIFIED, 'FFmpeg не вернул метрики громкости'
        ) from exc

    if source and int(samples) < _MIN_SAMPLES:
        raise LoudnessError(LoudnessFailure.TOO_SHORT, 'Аудио короче 400 мс')
    if source and true_peak_dbtp == -math.inf:
        raise LoudnessError(LoudnessFailure.SILENCE, 'Аудио содержит только тишину')
    if (
        int(samples) < _MIN_SAMPLES
        or not math.isfinite(integrated_lufs)
        or not math.isfinite(true_peak_dbtp)
    ):
        raise LoudnessError(
            LoudnessFailure.UNVERIFIED, 'Громкость или true peak не измерены'
        )
    return Loudness(integrated_lufs, true_peak_dbtp)


def normalize_mp3(source: Path, work_directory: Path) -> NormalizedMP3:
    """Создаёт проверенную рабочую копию. Вызывающий код отвечает за её удаление."""
    ffmpeg, original = _measure_source(source)
    descriptor, name = tempfile.mkstemp(dir=work_directory, suffix='.mp3')
    path = Path(name)
    os.close(descriptor)
    try:
        return _encode(ffmpeg, source, path, original)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def normalize_mp3_into(source: Path, path: Path) -> NormalizedMP3:
    """Кодирует и проверяет MP3 в рабочем файле вызывающего кода."""
    probe = subprocess.run(
        [
            find_ffprobe(),
            '-v',
            'error',
            '-protocol_whitelist',
            'file',
            '-f',
            'mp3',
            '-select_streams',
            'a',
            '-show_entries',
            'stream=codec_name',
            '-of',
            'default=noprint_wrappers=1:nokey=1',
            str(source.absolute()),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding='utf-8',
        errors='replace',
        creationflags=FFMPEG_CREATION_FLAGS,
        check=False,
    )
    if probe.returncode or probe.stderr or probe.stdout.split() != ['mp3']:
        raise LoudnessError(
            LoudnessFailure.DAMAGED_MP3,
            f'ffprobe не подтвердил один аудиопоток MP3. {probe.stderr.strip()}'.rstrip(),
        )
    ffmpeg, original = _measure_source(source)
    return _encode(ffmpeg, source, path, original)


def _measure_source(source: Path) -> tuple[str, Loudness]:
    ffmpeg = find_ffmpeg_tool('ffmpeg')
    if ffmpeg is None:
        raise LoudnessError(LoudnessFailure.UNVERIFIED, 'FFmpeg не найден в PATH')
    with source.open('rb'):
        pass
    return ffmpeg, _measure(ffmpeg, source, source=True)


def _encode(ffmpeg: str, source: Path, path: Path, original: Loudness) -> NormalizedMP3:
    target_gain = _TARGET_LUFS - original.integrated_lufs
    gain_db = min(target_gain, _PEAK_LIMIT_DBTP - original.true_peak_dbtp)

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        encoded = _run(
            ffmpeg,
            source,
            '-af',
            f'volume={gain_db:.9f}dB:precision=double',
            '-map_metadata',
            '-1',
            '-c:a',
            'libmp3lame',
            '-b:a',
            '320k',
            '-ar',
            '44100',
            '-f',
            'mp3',
            '-y',
            str(path.absolute()),
        )
        if encoded.returncode:
            diagnostic = encoded.stderr.lower()
            if 'no space left on device' in diagnostic:
                raise OSError(errno.ENOSPC, 'Недостаточно места для MP3', path)
            if (
                'permission denied' in diagnostic
                and str(path.absolute()).lower() in diagnostic
            ):
                raise PermissionError(
                    errno.EACCES, 'Нет доступа к рабочей MP3-копии', path
                )
            raise LoudnessError(
                LoudnessFailure.UNVERIFIED,
                f'FFmpeg не смог закодировать MP3: {encoded.stderr}',
            )
        output = _measure(ffmpeg, path, source=False)
        excess = output.true_peak_dbtp - _PEAK_LIMIT_DBTP
        if excess > 0:
            gain_db -= excess + _PEAK_RETRY_MARGIN_DB
            continue
        deviation = output.integrated_lufs - _TARGET_LUFS
        peak_limited = gain_db < target_gain
        if abs(deviation) <= _TOLERANCE_LU or (
            peak_limited and deviation < -_TOLERANCE_LU
        ):
            return NormalizedMP3(path, original, output, gain_db, attempt, peak_limited)
        break
    raise LoudnessError(
        LoudnessFailure.UNVERIFIED, 'Итоговая громкость или потолок не подтверждены'
    )

"""Проверки нормализации на синтетических MP3."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

import mp3_loudness
from audio_verification import find_ffmpeg_tool
from mp3_loudness import LoudnessError, LoudnessFailure, normalize_mp3


@pytest.fixture
def ffmpeg() -> str:
    command = find_ffmpeg_tool('ffmpeg')
    if command is None:
        pytest.skip('для синтетических MP3 нужен ffmpeg')
    return command


def _make_mp3(ffmpeg: str, path: Path, signal: str, duration: float = 3) -> None:
    subprocess.run(
        [
            ffmpeg,
            '-v',
            'error',
            '-f',
            'lavfi',
            '-i',
            f'aevalsrc={signal}:s=48000:d={duration}',
            '-c:a',
            'libmp3lame',
            '-b:a',
            '192k',
            str(path),
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ('signal', 'channels', 'direction'),
    [
        ('0.04*sin(2*PI*997*t)', 1, 1),
        ('0.6*sin(2*PI*997*t)|0.5*sin(2*PI*503*t)', 2, -1),
    ],
)
def test_normalization(
    ffmpeg: str, tmp_path: Path, signal: str, channels: int, direction: int
) -> None:
    ffprobe = find_ffmpeg_tool('ffprobe')
    if ffprobe is None:
        pytest.skip('для проверки формата нужен ffprobe')
    source = tmp_path / 'source.mp3'
    _make_mp3(ffmpeg, source, signal)
    original = source.read_bytes()

    result = normalize_mp3(source, tmp_path)

    assert source.read_bytes() == original
    assert result.gain_db * direction > 0
    assert abs(result.deviation_lu) <= 0.5
    assert result.output.true_peak_dbtp <= -1
    assert not result.peak_limited
    assert result.attempts == 1
    assert (
        result.output.integrated_lufs - result.source.integrated_lufs
        == pytest.approx(result.gain_db, abs=0.5)
    )
    info = json.loads(
        subprocess.check_output(
            [
                ffprobe,
                '-v',
                'error',
                '-show_streams',
                '-show_packets',
                '-of',
                'json',
                str(result.path),
            ]
        )
    )
    (stream,) = info['streams']
    assert stream['codec_name'] == 'mp3'
    assert stream['sample_rate'] == '44100'
    assert stream['bit_rate'] == '320000'
    assert stream['channels'] == channels
    assert {packet['size'] for packet in info['packets']} == {'1044', '1045'}


def test_peak_limited_retry(ffmpeg: str, tmp_path: Path, mocker: MockerFixture) -> None:
    source = tmp_path / 'transient.mp3'
    _make_mp3(
        ffmpeg,
        source,
        r'0.015*sin(2*PI*997*t)+0.95*cos(2*PI*19501*t)*between(t\,1\,1.001)',
    )
    run = mocker.spy(mp3_loudness, '_run')
    measure = mocker.spy(mp3_loudness, '_measure')

    result = normalize_mp3(source, tmp_path)

    assert 2 <= result.attempts <= 3
    assert measure.spy_return_list[1].true_peak_dbtp > -1
    assert [
        call.args[1] for call in run.call_args_list if 'libmp3lame' in call.args
    ] == [source] * result.attempts
    assert result.peak_limited
    assert result.deviation_lu < -0.5
    assert result.output.true_peak_dbtp <= -1


def test_rejects_encoded_result_outside_tolerance(ffmpeg: str, tmp_path: Path) -> None:
    source = tmp_path / 'transient.mp3'
    _make_mp3(
        ffmpeg,
        source,
        r'0.015*sin(2*PI*997*t)+0.95*cos(2*PI*19501*t)*between(t\,1.001\,1.021)',
    )

    with pytest.raises(LoudnessError) as error:
        normalize_mp3(source, tmp_path)

    assert error.value.reason == LoudnessFailure.UNVERIFIED
    assert list(tmp_path.iterdir()) == [source]


def test_rejects_unconfirmed_ceiling_after_three_encodes(
    ffmpeg: str, tmp_path: Path, mocker: MockerFixture
) -> None:
    source = tmp_path / 'source.mp3'
    _make_mp3(ffmpeg, source, '0.04*sin(2*PI*997*t)')
    measure = mp3_loudness._measure

    def report_excess(
        command: str, path: Path, *, source: bool
    ) -> mp3_loudness.Loudness:
        metrics = measure(command, path, source=source)
        return metrics if source else replace(metrics, true_peak_dbtp=-0.9)

    mocker.patch.object(mp3_loudness, '_measure', side_effect=report_excess)
    run = mocker.spy(mp3_loudness, '_run')

    with pytest.raises(LoudnessError) as error:
        normalize_mp3(source, tmp_path)

    assert error.value.reason == LoudnessFailure.UNVERIFIED
    encodes = [call.args for call in run.call_args_list if 'libmp3lame' in call.args]
    assert [args[1] for args in encodes] == [source] * 3
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize(
    ('signal', 'duration', 'reason'),
    [
        ('0', 2, LoudnessFailure.SILENCE),
        ('0.5*sin(2*PI*997*t)', 0.39, LoudnessFailure.TOO_SHORT),
        (None, 0, LoudnessFailure.DAMAGED_MP3),
        ('0.00001*sin(2*PI*997*t)', 2, LoudnessFailure.UNVERIFIED),
    ],
)
def test_rejected_input(
    ffmpeg: str,
    tmp_path: Path,
    signal: str | None,
    duration: float,
    reason: LoudnessFailure,
) -> None:
    source = tmp_path / 'source.mp3'
    if signal is None:
        source.write_bytes(b'broken MP3')
    else:
        _make_mp3(ffmpeg, source, signal, duration)

    with pytest.raises(LoudnessError) as error:
        normalize_mp3(source, tmp_path)

    assert error.value.reason == reason
    assert list(tmp_path.iterdir()) == [source]

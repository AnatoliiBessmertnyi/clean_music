"""Контракт экспорта на синтетических деревьях."""

import hashlib
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
from mutagen.id3 import ID3, TIT2

import export_publication as export
from audio_verification import find_ffmpeg_tool
from mp3_loudness import Loudness, NormalizedMP3
from tests.test_mp3_loudness import _make_mp3


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    if not export.windows_local_ntfs(tmp_path):
        pytest.skip('для публикации требуется локальный Windows/NTFS')
    source = tmp_path / 'source'
    source.mkdir()
    return source, tmp_path / 'output'


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def stub_preparation(monkeypatch: pytest.MonkeyPatch) -> None:
    def normalize(source: Path, work: Path) -> NormalizedMP3:
        work.write_bytes(source.read_bytes() + b' prepared')
        return NormalizedMP3(work, Loudness(-20, -5), Loudness(-18, -3), 2, 1, False)

    monkeypatch.setattr(export, 'normalize_mp3_into', normalize)
    monkeypatch.setattr(export, 'transfer_export_metadata', lambda *_: None)


def test_roots(roots: tuple[Path, Path]) -> None:
    source, destination = roots
    for left, right in (
        (source, source),
        (source, source / 'missing'),
        (source, source.parent),
    ):
        with pytest.raises(OSError, match='раздельными'):
            export.validate_export_roots(left, right)
    assert export.validate_export_roots(source, destination) == roots
    assert not destination.exists()


def test_requires_ntfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    monkeypatch.setattr(export, 'windows_local_ntfs', lambda _: False)
    with pytest.raises(OSError, match='NTFS'):
        export.validate_export_roots(source, tmp_path / 'out')


def test_recursive_real_export(roots: tuple[Path, Path]) -> None:
    ffmpeg = find_ffmpeg_tool('ffmpeg')
    if ffmpeg is None or find_ffmpeg_tool('ffprobe') is None:
        pytest.skip('для реального экспорта нужны ffmpeg и ffprobe')
    source, destination = roots
    relative = Path('Artist/Album/Track.MP3')
    original = source / relative
    original.parent.mkdir(parents=True)
    _make_mp3(ffmpeg, original, '0.04*sin(2*PI*997*t)')
    tags = ID3()
    tags.add(TIT2(encoding=3, text=['Synthetic track']))
    tags.save(original)
    (source / 'other.flac').touch()
    (source / 'leftover.tmp').touch()
    before = _digest(original)

    assert list(export.iter_export_mp3s(source)) == [relative]
    result = export.publish_export_mp3(source, destination, relative)
    assert result.path == destination / relative
    assert result.output.integrated_lufs == pytest.approx(-18, abs=0.5)
    assert result.output.true_peak_dbtp <= -1
    published_before = _digest(result.path)
    written = ID3(result.path, translate=False)
    assert written.version == (2, 3, 0)
    assert written['TIT2'].text == ['Synthetic track']
    with pytest.raises(export.ExportConflictError):
        export.publish_export_mp3(source, destination, relative)
    assert _digest(original) == before
    assert _digest(result.path) == published_before
    assert list(result.path.parent.iterdir()) == [result.path]


def test_junctions_and_hardlinks(roots: tuple[Path, Path]) -> None:
    source, destination = roots
    outside = source.parent / 'outside'
    outside.mkdir()
    file = outside / 'song.mp3'
    file.write_bytes(b'outside')
    before = _digest(file)
    junction = source / 'junction'
    result = subprocess.run(
        ['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(outside)],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    os.link(file, source / 'hardlink.mp3')
    assert list(export.iter_export_mp3s(source)) == []
    with pytest.raises(OSError, match='reparse point'):
        export.validate_export_roots(junction, destination)
    with pytest.raises(OSError, match='reparse point'):
        export.validate_export_roots(source, junction / 'new')
    destination.mkdir()
    assert (
        subprocess.run(
            [
                'cmd.exe',
                '/d',
                '/c',
                'mklink',
                '/J',
                str(destination / 'junction'),
                str(outside),
            ],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    (source / 'album').mkdir()
    (source / 'album' / 'track.mp3').touch()
    (destination / 'junction').rename(destination / 'album')
    with pytest.raises(OSError, match='reparse point'):
        export.publish_export_mp3(source, destination, Path('album/track.mp3'))
    assert list(outside.iterdir()) == [file]
    assert _digest(file) == before


def _normalize_link_target(path: Path) -> Path:
    text = str(path)
    for prefix in ('\\\\?\\', '//?/'):
        if text.startswith(prefix):
            return Path(text.removeprefix(prefix))
    return path


def test_symlinks_and_dangling_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, destination = tmp_path / 'source', tmp_path / 'output'
    source.mkdir()
    if sys.platform != 'win32':
        monkeypatch.setattr(export, 'windows_local_ntfs', lambda _: True)
        monkeypatch.setattr(export, 'guarded_directory', lambda _: nullcontext())
    original = source / 'song.mp3'
    original.write_bytes(b'original')
    missing = source.parent / 'missing'
    link = source / 'link.mp3'
    try:
        link.symlink_to(missing)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows не разрешает создание symlink')
        raise
    assert list(export.iter_export_mp3s(source)) == [Path('song.mp3')]
    destination.mkdir()
    target = destination / original.name
    target.symlink_to(missing)
    expected_link = target.readlink()
    before = _digest(original)
    with pytest.raises(export.ExportConflictError):
        export.publish_export_mp3(source, destination, Path(original.name))
    assert target.is_symlink()
    assert target.readlink() == expected_link
    assert _normalize_link_target(target.readlink()) == missing
    assert _digest(original) == before


@pytest.mark.usefixtures('stub_preparation')
@pytest.mark.parametrize('kind', ['file', 'directory'])
def test_late_conflict_uses_real_rename(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    source, destination = roots
    relative = Path('song.mp3')
    original = source / relative
    original.write_bytes(b'original')
    before = _digest(original)
    move = export.move_open_file
    occupied_digest = None

    def compete(handle: int, target: Path) -> None:
        nonlocal occupied_digest
        if kind == 'directory':
            target.mkdir()
        else:
            target.write_bytes(b'competitor')
            occupied_digest = _digest(target)
        move(handle, target)

    monkeypatch.setattr(export, 'move_open_file', compete)
    with pytest.raises(export.ExportConflictError):
        export.publish_export_mp3(source, destination, relative)
    assert _digest(original) == before
    target = destination / relative
    if kind == 'directory':
        assert target.is_dir()
        assert list(target.iterdir()) == []
    else:
        assert occupied_digest == _digest(target)
    assert list(destination.iterdir()) == [target]


@pytest.mark.usefixtures('stub_preparation')
def test_error_cleanup_and_restart(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, destination = roots
    relative = Path('song.mp3')
    original = source / relative
    original.write_bytes(b'original')
    before = _digest(original)

    def fail(_handle: int, _target: Path) -> None:
        raise PermissionError('synthetic failure')

    with monkeypatch.context() as patch:
        patch.setattr(export, 'move_open_file', fail)
        with pytest.raises(export.ExportDestinationError, match='synthetic failure'):
            export.publish_export_mp3(source, destination, relative)
    assert list(destination.iterdir()) == []
    assert _digest(original) == before

    crash = """
import os
import sys
from pathlib import Path
import export_publication as export

def stop(source, work):
    work.write_bytes(b'partial')
    os._exit(42)

export.normalize_mp3_into = stop
export.publish_export_mp3(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
"""
    result = subprocess.run(
        [sys.executable, '-c', crash, str(source), str(destination), str(relative)],
        check=False,
    )
    assert result.returncode == 42
    (leftover,) = destination.iterdir()
    assert leftover.suffix == '.tmp' and leftover.read_bytes() == b'partial'
    assert not (destination / relative).exists()
    assert _digest(original) == before

    result_path = export.publish_export_mp3(source, destination, relative).path
    assert result_path.read_bytes() == b'original prepared'
    assert leftover.read_bytes() == b'partial'
    assert _digest(original) == before

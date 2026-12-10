"""Публикация на Windows/NTFS через штатный файловый исполнитель."""

import errno
import io
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import BinaryIO, Never
from unittest.mock import patch

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TIT2, TPE1

import tag_publication
from audio_verification import audio_signature, container_signature, find_ffprobe
from cleanup_interaction import Answer, CleanupInteractor, Question
from context import SessionContext
from file_operations import FileExecutor
from file_state import OperationStatus, inspect_file
from id3v23 import preserved_frames, preserved_v24_repeated_frames, write_text
from recovery import recover_renames
from recovery_store import DIRECTORY_NAME, RecoveryStore
from tag_repository import AudioTags, TagRepository
from tests.test_pipeline_utils import Interactor
from tests.test_tag_repository import write_mp3

windows = pytest.mark.skipif(os.name != 'nt', reason='требуется Windows/NTFS')


def synthetic_audio(
    path: Path,
    *,
    codec: str = 'libmp3lame',
    artist: str = 'Artist',
    title: str = 'Old',
    frequency: int = 440,
) -> None:
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None or shutil.which('ffprobe') is None:
        pytest.skip('требуются ffmpeg и ffprobe')
    subprocess.run(
        [
            ffmpeg,
            '-v',
            'error',
            '-f',
            'lavfi',
            '-i',
            f'sine=frequency={frequency}:duration=1',
            '-c:a',
            codec,
            '-metadata',
            f'artist={artist}',
            '-metadata',
            f'title={title}',
            str(path),
        ],
        check=True,
    )


@windows
@pytest.mark.parametrize(
    'scenario',
    [
        'case',
        'rename',
        'occupied',
        'late_conflict',
        'ads',
        'zone',
        'zone_write_error',
        'zone_extra',
        'v1',
        'v1_only',
        'v1_tenc',
        'v1_write_error',
        'audio_changed',
        'metadata_changed',
        'safe',
    ],
)
def test_deep_v23_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    source = tmp_path / 'Artist - Old.mp3'
    target = tmp_path / (
        'ARTIST - Old.mp3' if scenario == 'case' else 'Artist - New.mp3'
    )
    synthetic_audio(source)
    tags = ID3(source)
    tags.add(TALB(encoding=1, text='Keep'))
    tags.save(source, v2_version=3)
    if scenario == 'v1_tenc':
        before_tenc = source.read_bytes()
        tenc = b'TENC\x00\x00\x00\x08\x40\x00\x00Encoder'
        tag_size = 0
        for byte in before_tenc[6:10]:
            tag_size = (tag_size << 7) | byte
        tag_size += len(tenc)
        size = bytes((tag_size >> shift) & 127 for shift in (21, 14, 7, 0))
        source.write_bytes(before_tenc[:6] + size + tenc + before_tenc[10:])
    if scenario == 'occupied':
        target.write_bytes(b'foreign')
    if scenario == 'v1_only':
        ID3(source).delete(source)
    if scenario.startswith('v1'):
        with source.open('ab') as stream:
            stream.write(b'TAG' + b'Old'.ljust(30, b'\0') + b'Artist'.ljust(30, b'\0'))
            stream.write(b'Legacy album'.ljust(30, b'\0') + bytes(34) + b'\xff')
    stream_name = (
        'extra'
        if scenario == 'ads'
        else 'Zone.Identifier'
        if scenario.startswith('zone')
        else None
    )
    if stream_name:
        Path(f'{source}:{stream_name}').write_bytes(b'stream')
    if scenario == 'zone_extra':
        Path(f'{source}:extra').write_bytes(b'other stream')
    if scenario == 'late_conflict':
        move = tag_publication.move_open_file

        def conflict(handle: int, path: Path) -> None:
            move(handle, path)
            if path.suffix == '.original':
                target.write_bytes(b'foreign')

        monkeypatch.setattr(tag_publication, 'move_open_file', conflict)
    if scenario in ('v1_write_error', 'zone_write_error'):

        def fail_write(stream: BinaryIO, artist: str | None, title: str | None) -> None:
            write_text(stream, artist, title)
            raise OSError('искусственный отказ после записи копии')

        monkeypatch.setattr(tag_publication, 'write_text', fail_write)
    if scenario in ('audio_changed', 'metadata_changed'):

        def altered_copy(
            stream: BinaryIO, artist: str | None, title: str | None
        ) -> None:
            write_text(stream, artist, title)
            if scenario == 'audio_changed':
                stream.seek(-1, os.SEEK_END)
                previous = stream.read(1)
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([previous[0] ^ 1]))
            else:
                stream.seek(0)
                tags = ID3(stream)
                tags.add(TALB(encoding=1, text='Changed'))
                stream.seek(0)
                tags.save(stream, v2_version=3)

        monkeypatch.setattr(tag_publication, 'write_text', altered_copy)
    original = source.read_bytes()
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(
        False, False, target_dir=tmp_path, recovery=store, deep=scenario != 'safe'
    )
    ctx.registry.register(source, identity=inspect_file(source))
    artist, title = ('ARTIST', 'Old') if scenario == 'case' else ('Artist', 'New')
    with store.session():
        if scenario == 'safe':
            result = FileExecutor().write_tags(
                source, artist, title, ctx, TagRepository(), Interactor()
            )
        else:
            result = FileExecutor().write_v23(
                source, target, artist, title, ctx, TagRepository(), Interactor()
            )
        assert not store.records(), result.reason
    if scenario in ('case', 'rename', 'v1', 'v1_only', 'v1_tenc', 'zone'):
        assert result.is_confirmed_change, result.reason
        assert [p.name for p in tmp_path.glob('*.mp3')] == [target.name]
        assert ID3(target).version == (2, 3, 0)
        assert TagRepository().get_tags(target).tags == AudioTags(artist, title)
        assert ID3(target)['TALB'].text == [
            'Legacy album' if scenario == 'v1_only' else 'Keep'
        ]
        if stream_name:
            assert Path(f'{target}:{stream_name}').read_bytes() == b'stream'
        if scenario.startswith('v1'):
            trailer = target.read_bytes()[-128:]
            assert trailer == b'TAG' + b'New'.ljust(30, b'\0') + original[-95:]
            before_repeat = target.read_bytes()
            with store.session():
                result = FileExecutor().write_tags(
                    target, artist, title, ctx, TagRepository(), Interactor()
                )
            assert result.status is OperationStatus.NOOP
            assert target.read_bytes() == before_repeat
            assert ctx.get_stat('tags_written') == 1
        if scenario == 'v1_tenc':
            assert original[10:28] == target.read_bytes()[10:28]
            with store.session():
                result = FileExecutor().write_v23(
                    target,
                    target,
                    'Artist',
                    'Again',
                    ctx,
                    TagRepository(),
                    Interactor(),
                )
                assert result.is_confirmed_change, result.reason
                assert not store.records()
            second = target.read_bytes()
            assert second[10:28] == original[10:28]
            assert second[-128:] == b'TAG' + b'Again'.ljust(30, b'\0') + original[-95:]
            assert ID3(target, load_v1=False)['TIT2'].text == ['Again']
    else:
        assert result.status is OperationStatus.ERROR
        assert source.read_bytes() == original
        if scenario in ('v1_write_error', 'zone_write_error'):
            assert 'искусственный отказ' in result.reason
            assert not target.exists()
        if scenario in ('occupied', 'late_conflict'):
            assert target.read_bytes() == b'foreign'
        if stream_name:
            assert Path(f'{source}:{stream_name}').read_bytes() == b'stream'
        if scenario in ('ads', 'zone_extra'):
            assert 'extra' in result.reason
        if scenario == 'zone_extra':
            assert Path(f'{source}:extra').read_bytes() == b'other stream'


def test_v23_preserves_opaque_frames_and_mpeg_bytes() -> None:
    def frame(name: bytes, payload: bytes) -> bytes:
        return name + len(payload).to_bytes(4, 'big') + bytes(2) + payload

    kept = [
        frame(name, value)
        for name, value in (
            (b'APIC', b'cover1'),
            (b'APIC', b'cover2'),
            (b'USLT', b'lyrics'),
            (b'COMM', b'comment'),
            (b'TXXX', b'REPLAYGAIN_TRACK_GAIN'),
            (b'XABC', b'unknown'),
            (b'TIT2', b'\x00Old title'),
        )
    ]
    body = b''.join(kept + [frame(b'TPE1', b'\x00A')])
    audio = bytes(range(256)) * 9000
    stream = io.BytesIO(
        b'ID3\x03\x00\x00'
        + bytes((0, 0, len(body) >> 7, len(body) & 127))
        + body
        + audio
    )
    before = preserved_frames(stream, 'Новый', None)
    write_text(stream, 'Новый', None)
    assert preserved_frames(stream, 'Новый', None) == before
    assert stream.getvalue()[10:].startswith(b''.join(kept))
    assert stream.getvalue().endswith(audio)


@pytest.mark.parametrize(
    ('name', 'flags'),
    [(b'XABC', b'\x40\x00'), (b'TENC', b'\x20\x00'), (b'TENC', b'\x40\x20')],
)
def test_v23_reports_id_of_flagged_frame_without_editing(
    name: bytes, flags: bytes
) -> None:
    frame = name + b'\0\0\0\x01' + flags + b'\x01'
    original = b'ID3\x03\x00\x00\0\0\0' + bytes([len(frame)]) + frame
    stream = io.BytesIO(original)
    with pytest.raises(OSError, match=rf'ID3v2\.3.*{name.decode()}'):
        write_text(stream, 'Artist', None)
    assert stream.getvalue() == original


@pytest.mark.parametrize('version', [3, 4])
def test_repeated_id3_artist_frames_are_not_collapsed(version: int) -> None:
    frames = b'TPE1\0\0\0\x02\0\0\0A' * 2
    original = b'ID3' + bytes((version, 0, 0, 0, 0, 0, len(frames))) + frames
    stream = io.BytesIO(original)
    with pytest.raises(OSError, match='TPE1'):
        if version == 3:
            write_text(stream, 'New', None)
        else:
            preserved_v24_repeated_frames(stream)
    assert stream.getvalue() == original


@pytest.mark.parametrize('version', [3, 4])
def test_id3_multiple_values_refuse_ambiguous_edit(
    tmp_path: Path, version: int
) -> None:
    source = write_mp3(tmp_path / 'track.mp3')
    # ID3v2.3 can contain NUL-separated values in existing files.
    frames = b'TPE1\0\0\0\x05\0\0\0A\0B\0'
    original = (
        b'ID3'
        + bytes((version, 0, 0, 0, 0, 0, len(frames)))
        + frames
        + source.read_bytes()
    )
    source.write_bytes(original)
    repo = TagRepository()
    with pytest.raises(OSError, match='TPE1'):
        repo.tag_snapshot(source, 'New', None)
    assert source.read_bytes() == original


@windows
@pytest.mark.parametrize(('deep', 'version'), [(False, 4), (True, 4), (True, 3)])
def test_id3_publication_leaves_ambiguous_artist_untouched(
    tmp_path: Path, deep: bool, version: int
) -> None:
    source = tmp_path / 'Track.mp3'
    synthetic_audio(source)
    tags = ID3(source)
    tags.add(TPE1(encoding=1, text=['Artist', 'Guest']))
    tags.save(source, v2_version=version, v23_sep=None)
    original = source.read_bytes()
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store, deep=deep)
    ctx.registry.register(source, identity=inspect_file(source))
    with store.session():
        result = FileExecutor().write_tags(
            source, 'New artist', 'Old', ctx, TagRepository(), Interactor()
        )
        assert result.status is OperationStatus.ERROR
        assert 'TPE1' in result.reason
        assert not store.records()
    assert source.read_bytes() == original


@windows
def test_v24_publication_refuses_collapsed_non_target_frames(tmp_path: Path) -> None:
    source = tmp_path / 'Track.mp3'
    synthetic_audio(source)
    ID3(source).save(source, v2_version=4, padding=lambda _: 0)
    data = source.read_bytes()
    frames = b'TXXX\0\0\0\x04\0\0\0x\0y' * 2
    size = int.from_bytes(data[6:10], 'big') + len(frames)
    assert size < 128
    original = data[:9] + bytes([size]) + frames + data[10:]
    source.write_bytes(original)
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store)
    ctx.registry.register(source, identity=inspect_file(source))
    with store.session():
        result = FileExecutor().write_tags(
            source, 'Artist', 'New title', ctx, TagRepository(), Interactor()
        )
        assert result.status is OperationStatus.ERROR
        assert 'повторяющиеся фреймы' in result.reason
        assert not store.records()
    assert source.read_bytes() == original


def test_flac_work_copy_keeps_additional_values_and_checks_them(tmp_path: Path) -> None:
    path = tmp_path / 'Track.flac'
    synthetic_audio(path, codec='flac')
    audio = FLAC(path)
    audio['artist'] = ['Lead', 'Guest', 'Guest']
    audio['title'] = ['Old', 'Alternative']
    audio.save()
    repo = TagRepository()
    for artist in ('First', 'Second'):
        before = repo.tag_snapshot(path, artist, 'New')
        with path.open('r+b') as stream:
            repo.save_work_tags(path, stream, artist, 'New')
        assert repo.tag_snapshot(path, artist, 'New', result=True) == before
        audio = FLAC(path)
        assert audio['artist'] == [artist, 'Guest', 'Guest']
        assert audio['title'] == ['New', 'Alternative']
    audio['artist'] = ['Second', 'Guest']
    audio.save()
    assert repo.tag_snapshot(path, 'Second', 'New', result=True) != before


@pytest.mark.parametrize('has_v23', [False, True])
def test_v23_updates_v1_without_changing_mpeg(tmp_path: Path, has_v23: bool) -> None:
    source = write_mp3(tmp_path / 'track.mp3')
    audio = source.read_bytes()
    if has_v23:
        tags = ID3()
        tags.add(TALB(encoding=1, text='Keep'))
        tags.save(source, v2_version=3)
    trailer = b'TAG' + b'Old'.ljust(30, b'\0') + bytes(94) + b'\xff'
    with source.open('ab') as stream:
        stream.write(trailer)
    signature = container_signature(source, id3v23=True)
    with source.open('r+b') as stream:
        write_text(stream, None, 'Café')
    actual = source.read_bytes()
    assert actual.endswith(audio + b'TAG' + b'Caf\xe9'.ljust(30, b'\0') + trailer[33:])
    assert ID3(source, load_v1=False).version == (2, 3, 0)
    assert ID3(source, load_v1=False)['TIT2'].text == ['Café']
    assert container_signature(source, id3v23=True) == signature
    with source.open('r+b') as stream, pytest.raises(OSError, match='ID3v1'):
        write_text(stream, None, 'Название')
    assert source.read_bytes() == actual


@windows
@pytest.mark.parametrize(
    ('version', 'title', 'answer'),
    [
        (4, 'Café', ''),
        (4, 'Ж' * 3, ''),
        (4, 'Ж' * 3, 'y'),
        (3, 'a' * 31, ''),
        (3, 'a' * 31, 'y'),
    ],
)
def test_deep_id3v1_publication(
    tmp_path: Path, version: int, title: str, answer: str
) -> None:
    source = tmp_path / 'Track.mp3'
    target = tmp_path / 'Chosen.mp3'
    synthetic_audio(source)
    tags = ID3(source)
    tags.add(TALB(encoding=1, text='Keep' * 40))
    tags.save(source, v2_version=version)
    trailer = b'TAG' + b'Legacy title'.ljust(30, b'\0') + bytes(94) + b'\xff'
    with source.open('ab') as append_stream:
        append_stream.write(trailer)
    original = source.read_bytes()
    signature = audio_signature(find_ffprobe(), source, id3v23=True)
    with source.open('rb') as stream:
        frames = preserved_frames(stream, None, title)
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store, deep=True)
    ctx.registry.register(source, identity=inspect_file(source))
    cli = Interactor(answer)
    questions: list[Question] = []

    def ask(question: Question, _cancellation: Event) -> Answer:
        questions.append(question)
        return Answer(answer)

    ui = CleanupInteractor(cli, Event(), ask) if version == 4 else cli
    executor = FileExecutor()
    assert executor.is_deep_v23(source, ctx)
    with store.session():
        result = executor.write_v23(
            source, target, 'Artist', title, ctx, TagRepository(), ui
        )
        assert not store.records()
    needs_choice = title.startswith('Ж') or len(title) > 30
    assert bool(questions or cli.prompts) == needs_choice
    if needs_choice:
        if version == 4:
            [question] = questions
            assert question.kind == 'id3v2_only' and question.default == 'n'
            assert 'Legacy title' in question.message and title in question.message
        else:
            assert 'Legacy title' in cli.prompts[0] and title in cli.prompts[0]
    if needs_choice and not answer:
        assert result.status is OperationStatus.ERROR
        assert source.read_bytes() == original and not target.exists()
        return
    assert result.is_confirmed_change, result.reason
    assert not source.exists()
    actual_tags = ID3(target, load_v1=False)
    assert actual_tags.version == (2, version, 0)
    assert actual_tags['TIT2'].text == [title]
    with target.open('rb') as stream:
        assert preserved_frames(stream, None, title) == frames
    assert audio_signature(find_ffprobe(), target, id3v23=True) == signature
    expected = (
        trailer
        if needs_choice
        else b'TAG' + title.encode('latin-1').ljust(30, b'\0') + trailer[33:]
    )
    assert target.read_bytes()[-128:] == expected


@windows
def test_rename_keeps_zone_identifier(tmp_path: Path) -> None:
    source = write_mp3(tmp_path / 'Old.mp3')
    target = tmp_path / 'New.mp3'
    zone = b'[ZoneTransfer]\r\nZoneId=3\r\n'
    Path(f'{source}:Zone.Identifier').write_bytes(zone)
    ctx = SessionContext(False, False, target_dir=tmp_path, deep=True)
    ctx.registry.register(source, identity=inspect_file(source))
    result = FileExecutor().rename(source, target, ctx, TagRepository(), Interactor())
    assert result.is_confirmed_change, result.reason
    assert not source.exists()
    assert Path(f'{target}:Zone.Identifier').read_bytes() == zone


@windows
@pytest.mark.parametrize('with_zone', [False, True])
def test_write_then_rename(tmp_path: Path, with_zone: bool) -> None:
    path = tmp_path / 'Old.mp3'
    synthetic_audio(path)
    if with_zone:
        Path(f'{path}:Zone.Identifier').write_bytes(b'zone')
    original = inspect_file(path)
    ctx = SessionContext(False, False, target_dir=tmp_path, deep=with_zone)
    record = ctx.registry.register(path, identity=original)
    repo = TagRepository()
    assert repo.get_tags(path).tags == AudioTags('Artist', 'Old')
    ui = Interactor()
    store = RecoveryStore(tmp_path)
    with store.session():
        ctx.recovery = store
        executor = FileExecutor()
        result = executor.write_tags(path, 'Artist', 'New', ctx, repo, ui)
        assert result.status is OperationStatus.SUCCESS, ui.messages
        assert ctx.registry.id_for(path) == record.id
        assert (
            ctx.registry.record_of(record.id).identity == inspect_file(path) != original
        )
        assert repo.get_tags(path).tags == AudioTags('Artist', 'New')
        assert not store.records()
        target = tmp_path / 'Artist - New.mp3'
        renamed = executor.rename(path, target, ctx, repo, ui)
        assert renamed.status is OperationStatus.SUCCESS, ui.messages
        assert ctx.registry.id_for(target) == record.id
        if with_zone:
            assert ID3(target).version == (2, 4, 0)
            assert Path(f'{target}:Zone.Identifier').read_bytes() == b'zone'


@windows
@pytest.mark.parametrize(
    ('extension', 'codec'),
    [
        ('m4a', 'aac'),
        ('mp4', 'aac'),
        ('flac', 'flac'),
        ('ogg', 'libvorbis'),
        ('wma', 'wmav2'),
    ],
)
def test_format_writes_through_executor(
    tmp_path: Path, extension: str, codec: str
) -> None:
    path = tmp_path / f'Track.{extension}'
    synthetic_audio(path, codec=codec)
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store)
    record = ctx.registry.register(path, identity=inspect_file(path))
    executor, repo, ui = FileExecutor(), TagRepository(), Interactor()
    parser, _, title_key = repo._tag_parser(path)
    if extension != 'wma':
        audio = parser(path)
        assert audio.tags is not None
        audio.tags[title_key] = ['Old', 'Alternative']
        audio.save()
    with store.session():
        for title in ('First', 'Second'):
            assert executor.write_tags(
                path, 'Artist', title, ctx, repo, ui
            ).is_confirmed_change, ui.messages
            assert repo.get_tags(path).tags == AudioTags('Artist', title)
            if extension != 'wma':
                tags = parser(path).tags
                assert tags is not None
                assert tags[title_key] == [title, 'Alternative']
            assert ctx.registry.id_for(path) == record.id
            assert not store.records()


def test_noop_and_dry_run_do_not_need_ffprobe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_mp3(tmp_path / 'Track.mp3', artist='Artist', title='Old')
    original = path.read_bytes()
    repo = TagRepository()
    ui = Interactor()
    ctx = SessionContext(False, False)
    ctx.registry.register(path, identity=inspect_file(path))
    monkeypatch.setattr('file_operations.modification_allowed', lambda *_: True)

    def missing() -> str:
        raise OSError('ffprobe missing')

    monkeypatch.setattr('file_operations.find_ffprobe', missing)
    executor = FileExecutor()
    assert (
        executor.write_tags(path, 'Artist', 'Old', ctx, repo, ui).status
        is OperationStatus.NOOP
    )
    assert (
        executor.write_tags(path, 'Artist', 'New', ctx, repo, ui).status
        is OperationStatus.ERROR
    )
    assert ui.messages == ['ffprobe missing']
    assert repo.get_tags(path).tags == AudioTags('Artist', 'Old')
    dry = SessionContext(True, False)
    result = executor.write_tags(path, 'Artist', 'New', dry, repo, ui)
    assert result.status is OperationStatus.SIMULATED
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@windows
@pytest.mark.parametrize(
    'point', ['publishing', 'between', 'published', 'confirmed', 'cleaned', 'conflict']
)
def test_stopped_process_and_two_recoveries(tmp_path: Path, point: str) -> None:
    root = tmp_path / 'music'
    root.mkdir()
    source = root / 'Track.mp3'
    synthetic_audio(source)
    original = source.read_bytes()
    original_id = inspect_file(source)
    run_stopped_worker(root, point)
    directory = root / DIRECTORY_NAME
    assert len(list(directory.glob('*.json'))) == 1
    work = list(directory.glob('*.work.mp3'))
    original_entries = list(directory.glob('*.original'))
    assert bool(work) == (point in ('publishing', 'between', 'conflict'))
    assert bool(original_entries) == (
        point in ('between', 'published', 'confirmed', 'conflict')
    )
    if original_entries:
        assert original_entries[0].read_bytes() == original
        assert inspect_file(original_entries[0]) == original_id
    assert source.exists() == (point not in ('between', 'conflict'))
    if point == 'conflict':
        source.write_bytes(b'foreign')
    for _ in range(2):
        ctx = SessionContext(False, False)
        store = RecoveryStore(root)
        with store.session():
            recover_renames(store, ctx, Interactor())
            assert bool(store.records()) == (point == 'conflict')
        assert ctx.is_path_blocked(source) == (point == 'conflict')
        if point == 'conflict':
            assert source.read_bytes() == b'foreign'
            assert original_entries[0].read_bytes() == original and work[0].exists()
        elif point in ('publishing', 'between'):
            assert source.read_bytes() == original
            assert inspect_file(source) == original_id
        else:
            assert TagRepository().get_tags(source).tags == AudioTags('Artist', 'New')
            assert inspect_file(source) != original_id


def run_stopped_worker(root: Path, point: str) -> None:
    worker = subprocess.run(
        [
            sys.executable,
            '-X',
            'utf8',
            '-m',
            'tests.test_tag_publication',
            str(root),
            point,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert worker.returncode == 23, worker.stdout + worker.stderr


@windows
@pytest.mark.parametrize('registered', [False, True], ids=['before-id', 'after-id'])
def test_recovery_at_work_id_registration(tmp_path: Path, registered: bool) -> None:
    source = tmp_path / 'Track.mp3'
    synthetic_audio(source)
    original = inspect_file(source), source.read_bytes()
    run_stopped_worker(tmp_path, 'after-id' if registered else 'before-id')
    store = RecoveryStore(tmp_path)
    [record] = store.directory.glob('*.json')
    journal = record.read_bytes()
    with store.session():
        data = store.read(record)
    work = record.with_suffix('.work.mp3')
    saved = record.with_suffix('.original')
    work_id = inspect_file(work)
    assert work_id != original[0] and work.read_bytes() == b''
    assert data['phase'] == 'COPYING'
    assert data['work_id'] == (list(work_id) if registered else None)
    assert (inspect_file(source), source.read_bytes()) == original
    assert not saved.exists()
    for _ in range(2):
        ctx, ui = SessionContext(False, False), Interactor()
        with store.session():
            recover_renames(store, ctx, ui)
        assert (inspect_file(source), source.read_bytes()) == original
        assert not saved.exists()
        assert ctx.is_path_blocked(source) == (not registered)
        if registered:
            assert not work.exists() and not record.exists()
        else:
            assert record.read_bytes() == journal
            assert (inspect_file(work), work.read_bytes()) == (work_id, b'')
            [message] = [line for line in ui.messages if 'STOP' in line]
            assert str(record) in message and 'COPYING' in message
            assert 'ID рабочей копии в журнале: не зафиксирован' in message
            assert f'{source} — оригинал подтверждён' in message
            assert f'{work} — принадлежность не подтверждена' in message
            assert f'{saved} — отсутствует' in message


def stop_worker(root: Path, point: str) -> None:
    truncated = point.startswith('truncated-')
    source = root / ('Artist - Full Song.mp3' if truncated else 'Track.mp3')
    preserve_id3v1 = point.startswith('v2-only-')
    v23 = preserve_id3v1 or point.startswith('v23-')
    point = (
        point.removeprefix('v23-').removeprefix('v2-only-').removeprefix('truncated-')
    )
    final = root / 'Artist - New.mp3' if v23 else source
    store = RecoveryStore(root)
    move = tag_publication.move_open_file
    delete = tag_publication.delete_open_file
    log = RecoveryStore.write

    def write(
        self: RecoveryStore, path: Path, data: dict[str, object], *, initial: bool
    ) -> None:
        registering = data.get('phase') == 'COPYING' and data.get('work_id') is not None
        if registering and point == 'before-id':
            os._exit(23)
        log(self, path, data, initial=initial)
        if registering and point == 'after-id':
            os._exit(23)
        if str(data.get('phase')).lower() == point:
            os._exit(23)

    def rename(handle: int, target: Path) -> None:
        move(handle, target)
        if (target == final and point == 'published') or (
            target.suffix == '.original' and point in ('between', 'conflict')
        ):
            os._exit(23)

    def remove(handle: int) -> None:
        delete(handle)
        if point == 'cleaned':
            os._exit(23)

    with (
        patch.object(RecoveryStore, 'write', write),
        patch.object(tag_publication, 'move_open_file', rename),
        patch.object(tag_publication, 'delete_open_file', remove),
        store.session(),
    ):
        if truncated:
            from stages import TagRenamingStage
            from tests.test_pipeline_utils import admit

            def ask(question: Question, _stop: Event) -> Answer:
                if question.kind == 'mismatch_review':
                    return Answer(('e',))
                assert question.kind == 'truncated_tag_confirm'
                return Answer('y')

            ctx = SessionContext(
                False, False, deep=True, target_dir=root, recovery=store
            )
            admit(ctx, source)
            TagRenamingStage().execute(
                [source],
                ctx,
                TagRepository(),
                CleanupInteractor(Interactor(), Event(), ask),
            )
            return
        tag_publication.publish_tags(
            store,
            source,
            inspect_file(source),
            TagRepository(),
            find_ffprobe(),
            None,
            'a' * 31 if preserve_id3v1 else 'New',
            target=final if v23 else None,
            preserve_id3v1=preserve_id3v1,
            expected=TagRepository().get_tags(source),
        )


@windows
@pytest.mark.parametrize('point', ['between', 'published'])
def test_truncated_tag_repair_recovers_under_original_name(
    tmp_path: Path, point: str
) -> None:
    source = tmp_path / 'Artist - Full Song.mp3'
    synthetic_audio(source, title='Full')
    original = source.read_bytes()
    signature = audio_signature(find_ffprobe(), source)
    run_stopped_worker(tmp_path, f'truncated-{point}')

    store = RecoveryStore(tmp_path)
    for _ in range(2):
        with store.session():
            recover_renames(store, SessionContext(False, False), Interactor())
            assert not store.records()
        assert list(tmp_path.glob('*.mp3')) == [source]
        if point == 'between':
            assert source.read_bytes() == original
        else:
            assert TagRepository().read_tags_uncached(source).tags == AudioTags(
                'Artist', 'Full Song'
            )
            assert audio_signature(find_ffprobe(), source) == signature


@windows
@pytest.mark.parametrize('with_zone', [False, True])
@pytest.mark.parametrize(
    'point', ['ready', 'publishing', 'between', 'published', 'confirmed', 'cleaned']
)
def test_v23_restart_recovers_tags_and_name(
    tmp_path: Path, point: str, with_zone: bool
) -> None:
    source = tmp_path / 'Track.mp3'
    final = tmp_path / 'Artist - New.mp3'
    synthetic_audio(source)
    ID3(source).save(source, v2_version=3)
    zone = b'[ZoneTransfer]\r\nZoneId=3\r\n'
    if with_zone:
        Path(f'{source}:Zone.Identifier').write_bytes(zone)
    original = source.read_bytes()
    run_stopped_worker(tmp_path, 'v23-' + point)
    for _ in range(2):
        store = RecoveryStore(tmp_path)
        with store.session():
            recover_renames(store, SessionContext(False, False), Interactor())
            assert not store.records()
        if point in ('published', 'confirmed', 'cleaned'):
            assert not source.exists()
            assert ID3(final).version == (2, 3, 0)
            assert TagRepository().get_tags(final).tags == AudioTags('Artist', 'New')
            path = final
        else:
            assert not final.exists()
            assert source.read_bytes() == original
            path = source
        if with_zone:
            assert Path(f'{path}:Zone.Identifier').read_bytes() == zone


@windows
@pytest.mark.parametrize('point', ['ready', 'published'])
def test_deep_id3v2_only_recovery(tmp_path: Path, point: str) -> None:
    source = tmp_path / 'Track.mp3'
    final = tmp_path / 'Artist - New.mp3'
    synthetic_audio(source)
    trailer = b'TAG' + b'Old'.ljust(30, b'\0') + bytes(95)
    with source.open('ab') as stream:
        stream.write(trailer)
    original = source.read_bytes()
    signature = audio_signature(find_ffprobe(), source, id3v23=True)
    run_stopped_worker(tmp_path, f'v2-only-{point}')
    for _ in range(2):
        store = RecoveryStore(tmp_path)
        with store.session():
            recover_renames(store, SessionContext(False, False), Interactor())
            assert not store.records()
        if point == 'ready':
            assert not final.exists() and source.read_bytes() == original
        else:
            assert not source.exists()
            assert ID3(final, load_v1=False)['TIT2'].text == ['a' * 31]
            assert final.read_bytes()[-128:] == trailer
            assert audio_signature(find_ffprobe(), final, id3v23=True) == signature


@windows
def test_recovery_keeps_original_if_published_zone_changed(tmp_path: Path) -> None:
    source = tmp_path / 'Track.mp3'
    final = tmp_path / 'Artist - New.mp3'
    synthetic_audio(source)
    ID3(source).save(source, v2_version=3)
    Path(f'{source}:Zone.Identifier').write_bytes(b'original zone')
    original = source.read_bytes()
    run_stopped_worker(tmp_path, 'v23-published')
    Path(f'{final}:Zone.Identifier').write_bytes(b'changed zone')
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False)
    with store.session():
        recover_renames(store, ctx, Interactor())
        assert store.records()
    [saved] = store.directory.glob('*.original')
    assert saved.read_bytes() == original
    assert Path(f'{saved}:Zone.Identifier').read_bytes() == b'original zone'
    assert Path(f'{final}:Zone.Identifier').read_bytes() == b'changed zone'


@windows
@pytest.mark.parametrize(
    'fault', ['copy', 'save', 'tags', 'audio', 'publish', 'conflict', 'cleanup']
)
def test_write_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    source = tmp_path / 'Track.mp3'
    synthetic_audio(source)
    original = source.read_bytes()
    identity = inspect_file(source)
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store)
    file_id = ctx.registry.register(source, identity=identity).id
    repo, ui = TagRepository(), Interactor()

    def fail(*args: object, **kwargs: object) -> Never:
        raise OSError(fault)

    if fault == 'copy':

        def partial_copy(src: BinaryIO, dst: BinaryIO, **kwargs: object) -> Never:
            dst.write(src.read(32))
            raise OSError(errno.ENOSPC, 'недостаточно места')

        monkeypatch.setattr(shutil, 'copyfileobj', partial_copy)
    elif fault == 'save':

        def partial_save(
            path: Path, stream: BinaryIO, artist: str | None, title: str | None
        ) -> Never:
            stream.write(b'partial tag data')
            raise OSError('Mutagen save failed')

        monkeypatch.setattr(repo, 'save_work_tags', partial_save)
    elif fault == 'tags':
        save = repo.save_work_tags

        def spoil_tags(
            path: Path, stream: BinaryIO, artist: str | None, title: str | None
        ) -> None:
            save(path, stream, artist, title)
            stream.seek(0)
            tags = ID3(stream)
            tags.add(TALB(encoding=3, text=['Unexpected album']))
            stream.seek(0)
            tags.save(stream)

        monkeypatch.setattr(repo, 'save_work_tags', spoil_tags)
    elif fault == 'audio':
        signature = tag_publication.audio_signature

        def altered(command: str, path: Path) -> tuple[str, str]:
            result = signature(command, path)
            return ('mismatch', result[1]) if path != source else result

        monkeypatch.setattr(tag_publication, 'audio_signature', altered)
    elif fault in ('publish', 'conflict'):
        move = tag_publication.move_open_file

        def fail_publish(handle: int, target: Path) -> None:
            if target == source and fault == 'publish':
                fail()
            move(handle, target)
            if target.suffix == '.original' and fault == 'conflict':
                source.write_bytes(b'foreign')

        monkeypatch.setattr(tag_publication, 'move_open_file', fail_publish)
    else:
        monkeypatch.setattr(tag_publication, 'delete_open_file', fail)

    with store.session():
        outcome = FileExecutor().write_tags(source, 'Artist', 'New', ctx, repo, ui)
        if fault == 'cleanup':
            assert outcome.status is OperationStatus.SUCCESS and ctx.is_path_blocked(
                source
            )
            assert (
                ctx.registry.record_of(file_id).identity
                == inspect_file(source)
                != identity
            )
            assert repo.get_tags(source).tags == AudioTags('Artist', 'New')
            assert len(store.records()) == 1
        elif fault == 'conflict':
            assert (
                outcome.status is OperationStatus.UNCERTAIN
                and source.read_bytes() == b'foreign'
            )
            assert next(store.directory.glob('*.original')).read_bytes() == original
        else:
            assert outcome.status in (OperationStatus.ERROR, OperationStatus.UNCERTAIN)
            path = (
                next(store.directory.glob('*.original'))
                if fault == 'publish'
                else source
            )
            assert path.read_bytes() == original and inspect_file(path) == identity
            if fault != 'publish':
                assert not store.records()


@pytest.mark.parametrize('dry_run', [False, True])
def test_cli_write_then_rename_or_read_only(tmp_path: Path, dry_run: bool) -> None:
    root = tmp_path / 'music'
    root.mkdir()
    source = root / 'Artist - Filename.mp3'
    synthetic_audio(source)
    with source.open('r+b') as stream:
        # Пустой исполнитель, заполненное название: этап 4 запишет первое,
        # затем переименует файл по полному набору тегов.
        TagRepository().save_work_tags(source, stream, '', 'New')
    original = source.read_bytes()
    argv = [
        sys.executable,
        '-X',
        'utf8',
        '-c',
        'import main, sys; main.__file__ = sys.argv[1]; main.main()',
        str(tmp_path / 'launcher.py'),
    ]
    if dry_run:
        argv.append('--dry-run')
    result = subprocess.run(
        argv,
        input=f'\n{root}\ny\nn\nn\n',
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if os.name == 'nt' and not dry_run:
        target = root / 'Artist - New.mp3'
        assert not source.exists(), result.stdout
        assert TagRepository().get_tags(target).tags == AudioTags('Artist', 'New')
        assert not list((root / DIRECTORY_NAME).glob('*.json'))
    else:
        assert source.read_bytes() == original
        assert list(root.iterdir()) == [source]


@windows
def test_ntfs_refuses_alternate_stream(tmp_path: Path) -> None:
    source = tmp_path / 'Track.mp3'
    synthetic_audio(source)
    ads = Path(f'{source}:synthetic')
    ads.write_bytes(b'preserve me')
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store)
    ctx.registry.register(source, identity=inspect_file(source))
    with store.session():
        outcome = FileExecutor().write_tags(
            source, 'Artist', 'New', ctx, TagRepository(), Interactor()
        )
        assert outcome.status is OperationStatus.ERROR
        assert 'именованный поток' in outcome.reason
        assert ads.read_bytes() == b'preserve me'
        assert not store.records()


@windows
@pytest.mark.parametrize(
    ('deep', 'extension'), [(False, 'flac'), (True, 'flac'), (True, 'mp3')]
)
def test_external_edit_before_guard_preserves_file_and_requires_fresh_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deep: bool, extension: str
) -> None:
    source = tmp_path / f'Track.{extension}'
    mp3 = extension == 'mp3'
    synthetic_audio(source, codec='libmp3lame' if mp3 else 'flac')
    if mp3:
        ID3(source).save(source, v2_version=3)
    repo, ui = TagRepository(), Interactor()
    store = RecoveryStore(tmp_path)
    executor = FileExecutor()
    expected = repo.get_tags(source)
    original_guard = tag_publication.guarded_file
    edited = b''

    @contextmanager
    def guard(
        path: Path, *, delete: bool = False, write: bool = False
    ) -> Iterator[tuple[int, BinaryIO]]:
        nonlocal edited
        if path == source and not edited:
            if mp3:
                tags = ID3(source)
                tags.add(TIT2(encoding=1, text='External title'))
                tags.save(source, v2_version=3)
            else:
                audio = FLAC(source)
                audio['artist'] = ['Artist', 'External guest']
                audio['title'] = ['External title']
                audio.save()
            edited = source.read_bytes()
        with original_guard(path, delete=delete, write=write) as opened:
            yield opened

    monkeypatch.setattr(tag_publication, 'guarded_file', guard)
    with store.session():
        for _ in range(2):
            ctx = SessionContext(
                False, False, target_dir=tmp_path, recovery=store, deep=deep
            )
            ctx.registry.register(source, identity=inspect_file(source))
            result = executor.write_tags(
                source, 'New artist', 'Old', ctx, repo, ui, expected=expected
            )
            assert result.status is OperationStatus.ERROR
            assert 'изменились после выбора' in result.reason
            assert source.read_bytes() == edited
            assert not store.records()
        fresh = repo.get_tags(source)
        ctx = SessionContext(
            False, False, target_dir=tmp_path, recovery=store, deep=deep
        )
        ctx.registry.register(source, identity=inspect_file(source))
        result = executor.write_tags(
            source, 'New artist', 'External title', ctx, repo, ui, expected=fresh
        )
        assert result.is_confirmed_change, result.reason
        assert repo.get_tags(source).tags == AudioTags('New artist', 'External title')
        if not mp3:
            assert FLAC(source)['artist'] == ['New artist', 'External guest']


@windows
@pytest.mark.parametrize(('deep', 'v23'), [(False, False), (True, False), (True, True)])
def test_external_edit_before_publication_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deep: bool, v23: bool
) -> None:
    source = tmp_path / 'Track.mp3'
    synthetic_audio(source)
    if v23:
        ID3(source).save(source, v2_version=3)
    identity = inspect_file(source)
    original = source.read_bytes()
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store, deep=deep)
    ctx.registry.register(source, identity=identity)
    original_guard = tag_publication.guarded_file
    edited = False

    @contextmanager
    def guard(
        path: Path, *, delete: bool = False, write: bool = False
    ) -> Iterator[tuple[int, BinaryIO]]:
        nonlocal edited
        with original_guard(path, delete=delete, write=write) as owned:
            yield owned
        if path == source and not edited and not delete:
            with source.open('ab') as external:
                external.write(b'external edit')
            edited = True

    monkeypatch.setattr(tag_publication, 'guarded_file', guard)
    with store.session():
        result = FileExecutor().write_tags(
            source, 'Artist', 'New', ctx, TagRepository(), Interactor()
        )
        assert result.status is (
            OperationStatus.ERROR if v23 else OperationStatus.UNCERTAIN
        )
        assert source.read_bytes() == original + b'external edit'
        assert inspect_file(source) == identity
        assert not list(store.directory.glob('*.original'))
        assert len(list(store.directory.glob('*.work.mp3'))) == 1
        assert len(store.records()) == 1


if __name__ == '__main__':
    stop_worker(Path(sys.argv[1]), sys.argv[2])

"""Перенос метаданных между синтетическими MP3."""

import errno
from base64 import b64decode
from pathlib import Path

import pytest
from mutagen.id3 import (
    APIC,
    ID3,
    RVA2,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    TXXX,
    TYER,
)
from pytest_mock import MockerFixture

from tag_repository import transfer_export_metadata
from tests.test_tag_repository import write_mp3

_JPEG = b64decode(
    '/9j/4AAQSkZJRgABAgAAAQABAAD//gAPTGF2YzYzLjEuMTAyAP/bAEMACAQEBAQEBQUFBQUFBgYGBgYGBgYG'
    'BgYGBgcHBwgICAcHBwYGBwcICAgICQkJCAgICAkJCgoKDAwLCw4ODhERFP/EAEwAAQEAAAAAAAAAAAAAAAAA'
    'AAAGAQEBAAAAAAAAAAAAAAAAAAAGBxABAAAAAAAAAAAAAAAAAAAAABEBAAAAAAAAAAAAAAAAAAAAAP/AABE'
    'IAAIAAgMBIgACEQADEQD/2gAMAwEAAhEDEQA/AIsATX9//9k='
)
_PNG = b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAACXBIWXMAAAABAAAAAQBPJcTWAAAAEElEQVR4'
    'nGP8ywACLGCSAQANEQED1LYyQAAAAABJRU5ErkJggg=='
)


@pytest.mark.parametrize('version', [3, 4])
def test_transfer_id3v2(tmp_path: Path, version: int) -> None:
    source = write_mp3(tmp_path / 'source.mp3')
    copy = write_mp3(tmp_path / 'work.mp3')
    audio = copy.read_bytes()
    tags = ID3()
    frames = [
        TPE1(text=['  Исполнитель / Дуэт  ', 'Второй']),
        TIT2(text=' Название  '),
        TALB(text='Альбом'),
        TPE2(text='Исполнитель альбома'),
        TRCK(text='03/17'),
        TPOS(text='02/03'),
        TCON(text='(17) Рок'),
    ]
    for frame in frames:
        tags.add(frame)
    if version == 3:
        tags.add(TYER(text='2024'))
    else:
        tags.add(TDRC(text='2024-06-07'))
    covers = [
        APIC(mime='image/jpeg', type=3, desc='Передняя', data=_JPEG),
        APIC(mime='image/png', type=4, desc='Задняя', data=_PNG),
    ]
    for cover in covers:
        tags.add(cover)
    tags.add(APIC(mime='image/gif', desc='GIF', data=b'GIF89a'))
    tags.add(TXXX(desc='REPLAYGAIN_TRACK_GAIN', text='-4.0 dB'))
    tags.add(TXXX(desc='MP3GAIN_UNDO', text='+003,+003,N'))
    tags.add(TXXX(desc='arbitrary', text='extra'))
    if version == 4:
        tags.add(RVA2(desc='track', channel=1, gain=-4, peak=0.5))
    tags.save(source, v2_version=version, v23_sep=None)
    before = source.read_bytes()
    stale = ID3()
    stale.add(TXXX(desc='encoder', text='temporary'))
    stale.save(copy)

    transfer_export_metadata(source, copy)

    written = ID3(copy, translate=False)
    assert written.version == (2, 3, 0)
    assert set(written) == {frame.HashKey for frame in [*frames, *covers]} | {'TYER'}
    for frame in frames:
        assert written[frame.HashKey].text == list(frame)
    assert written['TYER'].text == ['2024']
    for cover in covers:
        actual = written[cover.HashKey]
        expected = tags[cover.HashKey]
        assert (actual.mime, actual.type, actual.desc, actual.data) == (
            expected.mime,
            expected.type,
            expected.desc,
            expected.data,
        )
    assert source.read_bytes() == before
    assert copy.read_bytes()[written.size :] == audio


def test_transfer_id3v1(tmp_path: Path) -> None:
    source = write_mp3(tmp_path / 'source.mp3')
    copy = write_mp3(tmp_path / 'work.mp3', title='Лишнее название')
    with source.open('ab') as stream:
        stream.write(
            b'TAG'
            + b'Track'.ljust(30, b'\0')
            + b'Artist'.ljust(30, b'\0')
            + b'Album'.ljust(30, b'\0')
            + b'1999'
            + bytes(29)
            + bytes((7, 17))
        )
    before = source.read_bytes()

    transfer_export_metadata(source, copy)

    written = ID3(copy, translate=False)
    assert written.version == (2, 3, 0)
    assert {key: frame.text for key, frame in written.items()} == {
        'TIT2': ['Track'],
        'TPE1': ['Artist'],
        'TALB': ['Album'],
        'TYER': ['1999'],
        'TRCK': ['7'],
        'TCON': ['17'],
    }
    assert source.read_bytes() == before


def test_transfer_without_tags(tmp_path: Path) -> None:
    source = write_mp3(tmp_path / 'source.mp3')
    copy = write_mp3(tmp_path / 'work.mp3', title='Лишнее')

    transfer_export_metadata(source, copy)

    written = ID3(copy, translate=False)
    assert written.version == (2, 3, 0)
    assert not written


def test_reject_invalid_source(tmp_path: Path) -> None:
    source = tmp_path / 'source.mp3'
    source.write_bytes(b'ID3\x03')
    copy = write_mp3(tmp_path / 'work.mp3')
    before = copy.read_bytes()

    with pytest.raises(OSError):
        transfer_export_metadata(source, copy)

    assert copy.read_bytes() == before


def test_reject_source_as_copy(tmp_path: Path) -> None:
    source = write_mp3(tmp_path / 'source.mp3', title='Исходник')
    before = source.read_bytes()

    with pytest.raises(OSError, match='совпадает'):
        transfer_export_metadata(source, source)

    assert source.read_bytes() == before


def test_write_error_reaches_caller(tmp_path: Path, mocker: MockerFixture) -> None:
    source = write_mp3(tmp_path / 'source.mp3', title='Исходник')
    copy = write_mp3(tmp_path / 'work.mp3')
    mocker.patch.object(ID3, 'save', side_effect=OSError(errno.ENOSPC, 'disk full'))

    with pytest.raises(OSError) as exc:
        transfer_export_metadata(source, copy)

    assert exc.value.errno == errno.ENOSPC


@pytest.mark.parametrize('version', [3, 4])
def test_reject_unverified_copy(
    tmp_path: Path, mocker: MockerFixture, version: int
) -> None:
    source = write_mp3(tmp_path / 'source.mp3', title='Исходник')
    copy = write_mp3(tmp_path / 'work.mp3')
    save = ID3.save

    def save_wrong_tags(_tags: ID3, stream: object, **_kwargs: object) -> None:
        tags = ID3()
        tags.add(TIT2(text='Исходник' if version == 4 else 'Изменённое название'))
        save(tags, stream, v2_version=version)

    mocker.patch.object(ID3, 'save', autospec=True, side_effect=save_wrong_tags)
    with pytest.raises(OSError, match='проверка метаданных'):
        transfer_export_metadata(source, copy)

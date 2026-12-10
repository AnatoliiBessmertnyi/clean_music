"""Проверка и замена текстовых фреймов обычного ID3v2.3 на рабочей копии."""

import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from typing import BinaryIO


def _read(stream: BinaryIO, length: int) -> bytes:
    data = stream.read(length)
    if len(data) != length:
        raise OSError('неполный ID3v2.3')
    return data


def id3v1_trailer(stream: BinaryIO) -> bytes:
    size = stream.seek(0, 2)
    if size >= 128:
        stream.seek(-128, 2)
        trailer = _read(stream, 128)
        if trailer.startswith(b'TAG'):
            return trailer
    return b''


def id3_tag_digest(stream: BinaryIO) -> bytes:
    """Фиксирует байты тегов, включая ID3v1, скрытый при чтении ID3v2."""
    digest = hashlib.sha256()
    stream.seek(0)
    header = stream.read(10)
    if header.startswith(b'ID3') and len(header) == 10:
        digest.update(header)
        remaining = 0
        for byte in header[6:]:
            remaining = (remaining << 7) | (byte & 127)
        while remaining:
            data = stream.read(min(remaining, 1024 * 1024))
            if not data:
                break
            digest.update(data)
            remaining -= len(data)
    digest.update(id3v1_trailer(stream))
    return digest.digest()


class ID3v1ValueError(OSError):
    """Новое значение нельзя сохранить в ID3v1 без потерь."""


def updated_trailer(
    stream: BinaryIO,
    artist: str | None,
    title: str | None,
    *,
    preserve_id3v1: bool = False,
) -> bytes:
    original = id3v1_trailer(stream)
    if preserve_id3v1 or not original:
        return original
    trailer = bytearray(original)
    for offset, value in ((3, title), (33, artist)):
        if value is None:
            continue
        try:
            encoded = value.encode('latin-1')
        except UnicodeEncodeError as exc:
            raise ID3v1ValueError('поле ID3v1 не представимо в Latin-1') from exc
        if b'\x00' in encoded or encoded != encoded.strip():
            raise OSError('поле ID3v1 нельзя записать без потерь')
        if len(encoded) > 30:
            raise ID3v1ValueError('поле ID3v1 нельзя записать без потерь')
        trailer[offset : offset + 30] = encoded.ljust(30, b'\0')
    return bytes(trailer)


def _frames(
    stream: BinaryIO, *, version: int = 3, strict_v24: bool = False
) -> tuple[int, list[tuple[bytes, bytes]]]:
    stream.seek(0)
    header = _read(stream, 10)
    if not header.startswith(b'ID3') and (version == 4 or id3v1_trailer(stream)):
        return -10, []  # Начало аудио совпадает с началом файла.
    if header[:6] != b'ID3' + bytes((version, 0, 0)) or any(
        n >= 128 for n in header[6:]
    ):
        raise OSError(f'требуется обычный ID3v2.{version} без флагов')
    size = 0
    for n in header[6:]:
        size = (size << 7) | n
    frames = []
    remaining = size
    while remaining:
        prefix = _read(stream, min(remaining, 10))
        if prefix[0] == 0:
            if any(prefix) or any(_read(stream, remaining - len(prefix))):
                raise OSError(f'неоднозначный padding ID3v2.{version}')
            break
        if (
            len(prefix) != 10
            or not re.fullmatch(b'[A-Z0-9]{4}', prefix[:4])
            or (strict_v24 and any(prefix[8:]))
            or (
                version == 3
                and prefix[8:] != bytes(2)
                and prefix[:4] + prefix[8:] != b'TENC\x40\x00'
            )
        ):
            raise OSError(f'неподдерживаемый фрейм ID3v2.{version}: {prefix[:4]!r}')
        length = int.from_bytes(prefix[4:8], 'big')
        if version == 4:
            length = 0
            for byte in prefix[4:8]:
                if byte >= 128:
                    raise OSError('неверная длина фрейма ID3v2.4')
                length = (length << 7) | byte
        if not 0 < length <= remaining - 10:
            raise OSError(f'неверная длина фрейма ID3v2.{version}')
        frames.append((prefix[:4], prefix + _read(stream, length)))
        remaining -= 10 + length
    return size, frames


def preserved_v24_repeated_frames(stream: BinaryIO) -> tuple[bytes, ...]:
    # Mutagen объединяет повторяющиеся текстовые фреймы по HashKey.
    _, frames = _frames(stream, version=4)
    _require_unique(frames, (b'TPE1', b'TIT2'), 4)
    counts = Counter(name for name, _ in frames)
    return tuple(
        sorted(hashlib.sha256(raw).digest() for name, raw in frames if counts[name] > 1)
    )


def _require_unique(
    frames: list[tuple[bytes, bytes]], keys: Iterable[bytes], version: int
) -> None:
    for key in keys:
        if sum(name == key for name, _ in frames) > 1:
            raise OSError(
                f'несколько экземпляров фрейма {key.decode()} ID3v2.{version}'
            )


def _syncsafe(size: int) -> bytes:
    return bytes((size >> shift) & 127 for shift in (21, 14, 7, 0))


def write_version(stream: BinaryIO) -> int:
    stream.seek(0)
    if stream.read(4) == b'ID3\x04' and id3v1_trailer(stream):
        return 4
    return 3


def preserved_frames(
    stream: BinaryIO, artist: str | None, title: str | None
) -> tuple[bytes, ...]:
    """Сверяем исходные байты, порядок и кратность всех сохраняемых фреймов."""
    version = write_version(stream)
    _, frames = _frames(stream, version=version, strict_v24=version == 4)
    changed = {
        key for key, value in ((b'TPE1', artist), (b'TIT2', title)) if value is not None
    }
    _require_unique(frames, changed, version)
    return tuple(
        hashlib.sha256(raw).digest() for name, raw in frames if name not in changed
    )


def _text_frames(
    artist: str | None, title: str | None, version: int
) -> list[tuple[bytes, bytes]]:
    frames = []
    for key, value in ((b'TPE1', artist), (b'TIT2', title)):
        if value is None:
            continue
        if '\x00' in value:
            raise OSError(f'неоднозначное текстовое значение ID3v2.{version}')
        if version == 4:
            body = b'\x03' + value.encode('utf-8')
            length = _syncsafe(len(body))
        else:
            body = b'\x01\xff\xfe' + value.encode('utf-16-le')
            length = len(body).to_bytes(4, 'big')
        frames.append((key, key + length + bytes(2) + body))
    return frames


def verify_text(stream: BinaryIO, artist: str | None, title: str | None) -> None:
    version = write_version(stream)
    size, frames = _frames(stream, version=version, strict_v24=version == 4)
    for key, expected in _text_frames(artist, title, version):
        if size < 0 or [raw for name, raw in frames if name == key] != [expected]:
            raise OSError(
                f'проверка целевого фрейма ID3v2.{version} не пройдена: {key!r}'
            )


def write_text(
    stream: BinaryIO,
    artist: str | None,
    title: str | None,
    *,
    preserve_id3v1: bool = False,
) -> None:
    version = write_version(stream)
    trailer = updated_trailer(stream, artist, title, preserve_id3v1=preserve_id3v1)
    old_size, frames = _frames(stream, version=version, strict_v24=version == 4)
    replacements = _text_frames(artist, title, version)
    _require_unique(frames, (key for key, _ in replacements), version)
    for key, replacement in replacements:
        frames = [(name, raw) for name, raw in frames if name != key]
        frames.append((key, replacement))
    length = sum(len(raw) for _, raw in frames)
    size = max(length, old_size)
    if size >= 1 << 28:
        raise OSError(f'слишком большой ID3v2.{version}')
    growth = size - old_size
    if growth:
        end = stream.seek(0, 2)
        while end > 10 + old_size:
            start = max(10 + old_size, end - 1024 * 1024)
            stream.seek(start)
            chunk = _read(stream, end - start)
            stream.seek(start + growth)
            stream.write(chunk)
            end = start
    stream.seek(0)
    stream.write(b'ID3' + bytes((version, 0, 0)) + _syncsafe(size))
    for _, raw in frames:
        stream.write(raw)
    stream.write(bytes(size - length))
    if trailer:
        stream.seek(-128, 2)
        stream.write(trailer)

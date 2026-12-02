"""Проверка и замена текстовых фреймов обычного ID3v2.3 на рабочей копии."""

import hashlib
import re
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


def updated_trailer(stream: BinaryIO, artist: str | None, title: str | None) -> bytes:
    trailer = bytearray(id3v1_trailer(stream))
    if trailer:
        for offset, value in ((3, title), (33, artist)):
            if value is None:
                continue
            try:
                encoded = value.encode('latin-1')
            except UnicodeEncodeError as exc:
                raise OSError('поле ID3v1 не представимо в Latin-1') from exc
            if len(encoded) > 30 or b'\x00' in encoded or encoded != encoded.strip():
                raise OSError('поле ID3v1 нельзя записать без потерь')
            trailer[offset : offset + 30] = encoded.ljust(30, b'\0')
    return bytes(trailer)


def _frames(stream: BinaryIO) -> tuple[int, list[tuple[bytes, bytes]]]:
    stream.seek(0)
    header = _read(stream, 10)
    if not header.startswith(b'ID3') and id3v1_trailer(stream):
        return -10, []  # Начало аудио совпадает с началом файла.
    if header[:6] != b'ID3\x03\x00\x00' or any(n >= 128 for n in header[6:]):
        raise OSError('требуется обычный ID3v2.3 без флагов')
    size = 0
    for n in header[6:]:
        size = (size << 7) | n
    frames = []
    remaining = size
    while remaining:
        prefix = _read(stream, min(remaining, 10))
        if prefix[0] == 0:
            if any(prefix) or any(_read(stream, remaining - len(prefix))):
                raise OSError('неоднозначный padding ID3v2.3')
            break
        if (
            len(prefix) != 10
            or not re.fullmatch(b'[A-Z0-9]{4}', prefix[:4])
            or prefix[8:] != bytes(2)
        ):
            raise OSError(f'неподдерживаемый фрейм ID3v2.3: {prefix[:4]!r}')
        length = int.from_bytes(prefix[4:8], 'big')
        if not 0 < length <= remaining - 10:
            raise OSError('неверная длина фрейма ID3v2.3')
        frames.append((prefix[:4], prefix + _read(stream, length)))
        remaining -= 10 + length
    return size, frames


def preserved_frames(
    stream: BinaryIO, artist: str | None, title: str | None
) -> tuple[bytes, ...]:
    """Сверяем исходные байты, порядок и кратность всех сохраняемых фреймов."""
    _, frames = _frames(stream)
    changed = {
        key for key, value in ((b'TPE1', artist), (b'TIT2', title)) if value is not None
    }
    if any(sum(name == key for name, _ in frames) > 1 for key in changed):
        raise OSError('несколько экземпляров целевого фрейма ID3v2.3')
    return tuple(
        hashlib.sha256(raw).digest() for name, raw in frames if name not in changed
    )


def _text_frames(artist: str | None, title: str | None) -> list[tuple[bytes, bytes]]:
    frames = []
    for key, value in ((b'TPE1', artist), (b'TIT2', title)):
        if value is None:
            continue
        if '\x00' in value:
            raise OSError('неоднозначное текстовое значение ID3v2.3')
        body = b'\x01\xff\xfe' + value.encode('utf-16-le')
        frames.append((key, key + len(body).to_bytes(4, 'big') + bytes(2) + body))
    return frames


def verify_text(stream: BinaryIO, artist: str | None, title: str | None) -> None:
    size, frames = _frames(stream)
    for key, expected in _text_frames(artist, title):
        if size < 0 or [raw for name, raw in frames if name == key] != [expected]:
            raise OSError(f'проверка целевого фрейма ID3v2.3 не пройдена: {key!r}')


def write_text(stream: BinaryIO, artist: str | None, title: str | None) -> None:
    trailer = updated_trailer(stream, artist, title)
    old_size, frames = _frames(stream)
    for key, replacement in _text_frames(artist, title):
        frames = [(name, raw) for name, raw in frames if name != key]
        frames.append((key, replacement))
    length = sum(len(raw) for _, raw in frames)
    size = max(length, old_size)
    if size >= 1 << 28:
        raise OSError('слишком большой ID3v2.3')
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
    stream.write(
        b'ID3\x03\x00\x00' + bytes((size >> shift) & 127 for shift in (21, 14, 7, 0))
    )
    for _, raw in frames:
        stream.write(raw)
    stream.write(bytes(size - length))
    if trailer:
        stream.seek(-128, 2)
        stream.write(trailer)

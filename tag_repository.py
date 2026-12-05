"""Репозиторий для работы с тегами аудиофайлов с кэшированием."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from os import fstat, stat_result
from os import path as os_path
from pathlib import Path
from typing import Any, BinaryIO

from mutagen import FileType, MutagenError
from mutagen.asf import ASF, ASFBaseAttribute
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2, TPE1, TYER, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggvorbis import OggVorbis

from file_state import OperationResult, OperationStatus
from id3v23 import id3_tag_digest, id3v1_trailer
from report_events import log_operation

logger = logging.getLogger('clean_music')

_EXPORT_TEXT_FRAMES = ('TPE1', 'TIT2', 'TALB', 'TPE2', 'TRCK', 'TPOS', 'TYER', 'TCON')
_EXPORT_COVER_TYPES = {'image/jpeg', 'image/png'}


def _export_tag_values(
    tags: ID3,
) -> tuple[dict[str, tuple[str, ...]], set[tuple[str, int, str, bytes]]]:
    text = {key: tuple(tags[key].text) for key in _EXPORT_TEXT_FRAMES if key in tags}
    pictures = {
        (frame.mime, int(frame.type), frame.desc, frame.data)
        for frame in tags.getall('APIC')
    }
    return text, pictures


def transfer_export_metadata(source: Path, work_copy: Path) -> None:
    """Записывает и проверяет теги рабочей MP3-копии, при отказе поднимает OSError."""
    try:
        with source.open('rb') as stream:
            if os_path.samestat(fstat(stream.fileno()), work_copy.stat()):
                raise OSError('рабочая копия совпадает с исходным MP3')
            has_id3v2 = stream.read(3) == b'ID3'
            stream.seek(0)
            try:
                original = ID3(stream, translate=False, v2_version=3)
            except ID3NoHeaderError:
                if has_id3v2:
                    raise
                stream.seek(0)
                MP3(stream)
                original = ID3()
            if has_id3v2 and original.version[0] != 2:
                raise OSError('не удалось прочитать исходный ID3v2')

        export = ID3()
        for key in _EXPORT_TEXT_FRAMES:
            if key in original:
                export.add(original[key])
        if 'TDRC' in original:
            years = [
                f'{date.year:04d}'
                for date in original['TDRC'].text
                if date.year is not None
            ]
            if years:
                export.add(TYER(encoding=1, text=years))
        for picture in original.getall('APIC'):
            if picture.mime.lower() in _EXPORT_COVER_TYPES:
                export.add(picture)

        expected = _export_tag_values(export)
        with work_copy.open('r+b') as stream:
            # Mutagen сохраняет списки значений через NUL при v23_sep=None.
            export.save(stream, v1=0, v2_version=3, v23_sep=None)
        with work_copy.open('rb') as stream:
            written = ID3(stream, translate=False, load_v1=False)
            if (
                written.version != (2, 3, 0)
                or id3v1_trailer(stream)
                or written.unknown_frames
                or written.keys() != export.keys()
                or _export_tag_values(written) != expected
            ):
                raise OSError('проверка метаданных экспортной MP3-копии не пройдена')
    except (MutagenError, ValueError) as exc:
        raise OSError('не удалось перенести метаданные экспортной MP3-копии') from exc


@dataclass(frozen=True)
class AudioTags:
    """Теги аудиофайла (исполнитель и название).

    Attributes:
        artist: Имя исполнителя
        title: Название трека
    """

    artist: str
    title: str


class ReadStatus(Enum):
    COMPLETE = auto()
    PARTIAL = auto()
    EMPTY = auto()
    ERROR = auto()


@dataclass(frozen=True)
class AudioInfo:
    format: str
    codec: str | None
    duration: float | None
    bitrate: int | None
    sample_rate: int | None
    channels: int | None
    bits_per_sample: int | None


@dataclass(frozen=True)
class MetadataRead:
    """Результат чтения. Пустые строки обозначают отсутствующие поля."""

    tags: AudioTags | None
    info: AudioInfo | None = None
    error: str | None = None
    stamp: tuple[int, ...] | None = field(default=None, compare=False)
    fields: tuple[object, ...] = ()

    @property
    def status(self) -> ReadStatus:
        if self.tags is None:
            return ReadStatus.ERROR
        if self.tags.artist and self.tags.title:
            return ReadStatus.COMPLETE
        if self.tags.artist or self.tags.title:
            return ReadStatus.PARTIAL
        return ReadStatus.EMPTY

    @property
    def complete_tags(self) -> AudioTags | None:
        return self.tags if self.status is ReadStatus.COMPLETE else None


def _positive[T: (int, float)](value: T | None) -> T | None:
    return value if value is not None and value > 0 else None


def _fingerprint(stat: stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _tag_value(value: object) -> object:
    """Сохраняет типы, кратность и свойства значений Mutagen."""
    if isinstance(value, dict):
        return {key: _tag_value(item) for key, item in value.items()}
    if isinstance(value, ASFBaseAttribute):
        # В профиле без таблицы языков ASF нулевые индексы эквивалентны
        # отсутствующему языку и привязке ко всему файлу.
        return type(value), value.value, value.language or 0, value.stream or 0
    if isinstance(value, Enum):
        return type(value), value.name
    if isinstance(value, (str, int, bool, float)):
        return type(value), value
    fields = getattr(value, '__dict__', None)
    state = _tag_value(fields) if fields else None
    if isinstance(value, (list, tuple)):
        payload: object = tuple(_tag_value(item) for item in value)
    elif isinstance(value, bytes):
        payload = bytes(value)
    else:
        payload = repr(value) if state is None else None
    return type(value), payload, state


class TagRepository:
    """Читает метаданные и хранит модельные изменения dry-run."""

    def __init__(self) -> None:
        self._cache: dict[Path, tuple[tuple[int, ...] | None, MetadataRead]] = {}
        self._model_sources: dict[Path, Path] = {}

    def get_tags(self, filepath: Path) -> MetadataRead:
        key = filepath.absolute()
        source = self._model_sources.get(key, key)
        try:
            stamp = _fingerprint(source.stat())
        except FileNotFoundError:
            stamp = None
        except OSError as exc:
            self._cache.pop(key, None)
            return MetadataRead(None, error=str(exc))

        cached = self._cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        self._cache.pop(key, None)
        result = self.read_tags_uncached(source)
        if stamp is not None and result.tags is not None:
            try:
                if _fingerprint(source.stat()) == stamp:
                    result = replace(result, stamp=stamp)
                    self._cache[key] = (stamp, result)
                    return result
            except OSError as exc:
                return MetadataRead(None, error=str(exc))
            return MetadataRead(None, error='файл изменился во время чтения')
        return result

    def apply_tags(
        self,
        filepath: Path,
        artist: str,
        title: str,
        *,
        simulated: bool,
        publish: Callable[[str | None, str | None], tuple[OperationStatus, str]]
        | None = None,
        expected: MetadataRead | None = None,
    ) -> OperationResult:
        """Применяет запись тегов и публикует её результат."""
        tags = AudioTags(artist, title)
        key = filepath.absolute()
        before = self.get_tags(filepath)
        if expected is not None and (
            before != expected or before.stamp != expected.stamp
        ):
            reason = 'теги или файл изменились после выбора'
            log_operation('tags', filepath, 'отказ', reason, proposed=simulated)
            return OperationResult(OperationStatus.ERROR, filepath, reason)
        if before.tags == tags:
            return OperationResult(OperationStatus.NOOP, filepath, 'теги не изменились')
        if simulated and before.tags is not None:
            self._update_model(filepath, tags, before)
            return OperationResult(
                OperationStatus.SIMULATED, filepath, 'запись запланирована'
            )

        if before.tags is None:
            status = OperationStatus.ERROR
            reason = before.error or 'чтение метаданных не подтверждено'
        elif publish is None:
            status, reason = OperationStatus.ERROR, 'требуется исполнитель публикации'
        else:
            status, reason = publish(
                artist if artist != before.tags.artist else None,
                title if title != before.tags.title else None,
            )
        if status in (OperationStatus.SUCCESS, OperationStatus.UNCERTAIN):
            self._cache.pop(key, None)
        if status is OperationStatus.SUCCESS:
            logger.info(
                'Теги записаны: %s; artist=%r; title=%r',
                filepath,
                artist,
                title,
                extra={'duplicate_record': filepath.is_absolute()},
            )
        log_operation(
            'tags',
            filepath,
            'успех' if status is OperationStatus.SUCCESS else 'отказ',
            reason,
            artist=artist,
            title=title,
            proposed=simulated,
        )
        return OperationResult(status, filepath, reason)

    def read_tags_uncached(self, filepath: Path) -> MetadataRead:
        """Читает физический файл в обход кэша и модели."""
        return self._read_tags(filepath, filepath)

    def read_open_tags(self, filepath: Path, stream: BinaryIO) -> MetadataRead:
        """Читает теги защищённого объекта, используя имя для выбора формата."""
        stream.seek(0)
        return self._read_tags(filepath, stream)

    def require_expected(
        self, path: Path, stream: BinaryIO, expected: MetadataRead
    ) -> None:
        # Windows stat и fstat могут по-разному передать st_ctime.
        if (
            expected.stamp is None
            or _fingerprint(fstat(stream.fileno()))[:4] != expected.stamp[:4]
            or self.read_open_tags(path, stream) != expected
        ):
            raise OSError('теги или файл изменились после выбора')

    @staticmethod
    def _read_tags(filepath: Path, source: Path | BinaryIO) -> MetadataRead:
        ext = filepath.suffix.lower()
        parsers = {
            '.mp3': (MP3, 'MPEG audio', 'TPE1', 'TIT2'),
            '.m4a': (MP4, 'MP4', '©ART', '©nam'),
            '.mp4': (MP4, 'MP4', '©ART', '©nam'),
            '.flac': (FLAC, 'FLAC', 'artist', 'title'),
            '.ogg': (OggVorbis, 'Ogg', 'artist', 'title'),
            '.wma': (ASF, 'ASF', 'Author', 'Title'),
        }
        if ext not in parsers:
            return MetadataRead(None, error='формат файла не поддерживается')
        parser, format_name, artist_key, title_key = parsers[ext]
        try:
            audio = parser(source)
            artist = audio.tags.get(artist_key) if audio.tags is not None else None
            title = audio.tags.get(title_key) if audio.tags is not None else None
            raw_id3 = None
            if ext == '.mp3':
                tags = AudioTags(
                    str(artist) if artist else '', str(title) if title else ''
                )
                if isinstance(source, Path):
                    with source.open('rb') as stream:
                        raw_id3 = id3_tag_digest(stream)
                else:
                    raw_id3 = id3_tag_digest(source)
            else:
                tags = AudioTags(
                    str(artist[0]) if artist else '', str(title[0]) if title else ''
                )

            info = getattr(audio, 'info', None)
            codec = None
            if ext == '.mp3':
                layer = getattr(info, 'layer', None)
                if layer is not None:
                    codec = f'MPEG audio layer {layer}'
            elif ext == '.flac':
                codec = 'FLAC'
            elif ext == '.ogg':
                codec = 'Vorbis'
            elif ext == '.wma':
                codec = getattr(info, 'codec_type', None) or getattr(
                    info, 'codec_name', None
                )
            else:
                codec = getattr(info, 'codec', None)
            return MetadataRead(
                tags,
                AudioInfo(
                    format_name,
                    codec or None,
                    _positive(getattr(info, 'length', None)),
                    _positive(getattr(info, 'bitrate', None)),
                    _positive(getattr(info, 'sample_rate', None)),
                    _positive(getattr(info, 'channels', None)),
                    _positive(getattr(info, 'bits_per_sample', None)),
                ),
                fields=(
                    _tag_value(dict(audio.tags.items()))
                    if audio.tags is not None
                    else None,
                    tuple(getattr(audio.tags, 'unknown_frames', ())),
                    raw_id3,
                ),
            )
        except (MutagenError, OSError, ValueError) as exc:
            return MetadataRead(None, error=str(exc) or type(exc).__name__)

    def invalidate(self, filepath: Path) -> None:
        key = filepath.absolute()
        self._cache.pop(key, None)
        self._model_sources.pop(key, None)

    def clear_cache(self) -> None:
        self._cache.clear()
        self._model_sources.clear()

    @staticmethod
    def _tag_parser(path: Path) -> tuple[type[FileType], str, str]:
        return {
            '.mp3': (MP3, 'TPE1', 'TIT2'),
            '.m4a': (MP4, '©ART', '©nam'),
            '.mp4': (MP4, '©ART', '©nam'),
            '.flac': (FLAC, 'artist', 'title'),
            '.ogg': (OggVorbis, 'artist', 'title'),
            '.wma': (ASF, 'Author', 'Title'),
        }[path.suffix.lower()]

    def tag_snapshot(
        self, path: Path, artist: str | None, title: str | None, *, result: bool = False
    ) -> tuple[object, ...]:
        parser, artist_key, title_key = self._tag_parser(path)
        try:
            audio = parser(path)
            tags = audio.tags
            values: dict[str, Any] = dict(tags.items()) if tags is not None else {}
            tails = []
            for key, proposed in ((artist_key, artist), (title_key, title)):
                if proposed is None:
                    continue
                value = values.pop(key, None)
                items = self._text_items(path, key, value)
                if result and (not items or str(items[0]) != proposed):
                    raise OSError(f'записанное поле {key} отличается')
                tails.append(_tag_value(items[1:]))
            pictures = [picture.write() for picture in getattr(audio, 'pictures', [])]
            unknown = tuple(getattr(tags, 'unknown_frames', ()))
            return _tag_value(values), tuple(pictures), unknown, tuple(tails)
        except (MutagenError, ValueError) as exc:
            raise OSError('не удалось перечитать теги для проверки') from exc

    @staticmethod
    def _text_items(path: Path, key: str, value: Any) -> list[Any]:
        if value is None:
            return []
        if path.suffix.lower() == '.mp3':
            if len(value.text) > 1:
                raise OSError(f'несколько значений поля {key} ID3: выбор неоднозначен')
            return list(value.text)
        return list(value)

    def save_work_tags(
        self, path: Path, stream: BinaryIO, artist: str | None, title: str | None
    ) -> None:
        """Редактирует открытый дескриптор отдельной рабочей копии."""
        parser, artist_key, title_key = self._tag_parser(path)
        try:
            stream.seek(0)
            audio = parser(stream)
            if audio.tags is None:
                audio.add_tags()
            if audio.tags is None:
                raise OSError('запись тегов недоступна для контейнера')
            for key, value, frame in (
                (artist_key, artist, TPE1),
                (title_key, title, TIT2),
            ):
                if value is not None:
                    items = self._text_items(path, key, audio.tags.get(key))
                    if (
                        items
                        and isinstance(items[0], ASFBaseAttribute)
                        and (items[0].language or items[0].stream)
                    ):
                        raise OSError(f'поле {key} привязано к языку или потоку ASF')
                    audio.tags[key] = (
                        frame(encoding=3, text=[value])
                        if parser is MP3
                        else [value, *items[1:]]
                    )
            stream.seek(0)
            audio.save(stream)
        except (MutagenError, ValueError) as exc:
            raise OSError('Mutagen не смог сохранить рабочую копию') from exc

    def simulate_update_tags(self, filepath: Path, artist: str, title: str) -> None:
        """Имитирует обновление тегов для dry-run режима."""
        self._update_model(filepath, AudioTags(artist, title), self.get_tags(filepath))

    def _update_model(
        self, filepath: Path, tags: AudioTags, before: MetadataRead
    ) -> None:
        key = filepath.absolute()
        cached = self._cache.get(key)
        source = self._model_sources.get(key, key)
        try:
            stamp = cached[0] if cached is not None else _fingerprint(source.stat())
        except OSError:
            stamp = None
        self._cache[key] = (stamp, replace(before, tags=tags, error=None))
        log_operation(
            'tags',
            filepath,
            'ПРЕДЛОЖЕНИЕ',
            'план записи выбранных artist/title; диск не изменён',
            artist=tags.artist,
            title=tags.title,
        )

    def simulate_rename(self, old_path: Path, new_path: Path) -> None:
        """Имитирует переименование файла для dry-run режима.

        Переносит кэшированные теги со старого пути на новый.

        Args:
            old_path: Старый путь к файлу
            new_path: Новый путь к файлу
        """
        old_key, new_key = old_path.absolute(), new_path.absolute()
        source = self._model_sources.pop(old_key, old_key)
        cached = self._cache.pop(old_key, None)
        self.invalidate(new_key)
        self._model_sources[new_key] = source
        if cached is not None:
            self._cache[new_key] = cached

    def simulate_unlink(self, filepath: Path) -> None:
        """Имитирует удаление файла для dry-run режима.

        Удаляет файл из кэша.

        Args:
            filepath: Путь к удаляемому файлу
        """
        self.invalidate(filepath)

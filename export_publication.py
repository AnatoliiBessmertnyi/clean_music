"""Подготовка и публикация экспортных MP3."""

import ntpath
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from file_state import (
    FileIdentity,
    ReparsePointError,
    check_directory,
    entry_exists,
    entry_info,
    inspect_file,
)
from mp3_loudness import NormalizedMP3, normalize_mp3_into
from pipeline_utils import windows_local_ntfs
from tag_ntfs import (
    delete_open_file,
    guard_work_name,
    guarded_directory,
    guarded_file,
    move_open_file,
    require_path_binding,
    require_single_live_link,
)
from tag_repository import transfer_export_metadata


class ExportConflictError(FileExistsError):
    """Имя назначения занято."""


def _check_components(path: Path) -> None:
    parts = path.parts[1:] if path.anchor else path.parts
    if path.drive.startswith(('\\\\?\\', '\\\\.\\')) or any(
        ntpath.isreserved(part) for part in parts
    ):
        raise OSError(f'недопустимый путь экспорта: {path}')


def _absolute_root(path: Path) -> Path:
    _check_components(path)
    if '..' in path.parts:
        raise OSError(f'путь экспорта содержит родительский переход: {path}')
    return path.absolute()


def _existing_destination(destination: Path) -> Path:
    existing = Path(destination.anchor)
    for path in (*reversed(destination.parents), destination):
        try:
            info = entry_info(path)
        except FileNotFoundError:
            if path == existing:
                raise
            break
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f'не является каталогом: {path}')
        existing = path
    return existing


def validate_export_roots(source: Path, destination: Path) -> tuple[Path, Path]:
    """Проверяет корни и возвращает абсолютные пути без создания каталогов."""
    source, destination = _absolute_root(source), _absolute_root(destination)
    check_directory(source)
    existing = _existing_destination(destination)
    # Сравнение идентификаторов учитывает короткие имена и другие алиасы тома.
    source_info = source.stat()
    existing_info = existing.stat()
    if any(
        os.path.samestat(source_info, path.stat())
        for path in (existing, *existing.parents)
    ) or (
        existing == destination
        and any(
            os.path.samestat(existing_info, path.stat())
            for path in (source, *source.parents)
        )
    ):
        raise OSError('корни экспорта должны быть раздельными и невложенными')
    if not windows_local_ntfs(existing):
        raise OSError('для назначения требуется локальный NTFS в Windows')
    return source, destination


def iter_export_mp3s(source: Path) -> Iterator[Path]:
    """Возвращает относительные пути обычных MP3 из дерева источника."""
    source = _absolute_root(source)
    directories = [source]
    while directories:
        directory = directories.pop()
        with guarded_directory(directory), os.scandir(directory) as entries:
            files = []
            for entry in entries:
                path = Path(entry.path)
                try:
                    info = entry_info(path)
                except (FileNotFoundError, ReparsePointError):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    directories.append(path)
                elif (
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and path.suffix.lower() == '.mp3'
                ):
                    files.append(path.relative_to(source))
        yield from files


def _require_free(target: Path) -> None:
    if entry_exists(target):
        raise ExportConflictError(f'путь назначения занят: {target}')


def _create_parents(anchor: Path, directory: Path) -> None:
    for part in directory.relative_to(anchor).parts:
        with guarded_directory(anchor), suppress(FileExistsError):
            anchor /= part
            anchor.mkdir()
        check_directory(anchor)


def _clean_work(path: Path, identity: FileIdentity) -> None:
    with guarded_file(path, delete=True) as (handle, stream):
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) == identity:
            require_path_binding(path, handle)
            delete_open_file(handle)


def _publish(source: Path, target: Path) -> NormalizedMP3:
    descriptor, name = tempfile.mkstemp(
        dir=target.parent, prefix='.clean-music-export-', suffix='.tmp'
    )
    work = Path(name)
    with os.fdopen(descriptor, 'wb') as stream:
        info = os.fstat(stream.fileno())
    identity = info.st_dev, info.st_ino
    try:
        with guard_work_name(work, identity):
            result = normalize_mp3_into(source, work)
            transfer_export_metadata(source, work)
        with guarded_file(work, delete=True, write=True) as (handle, stream):
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino) != identity:
                raise OSError('рабочий файл подменён')
            require_path_binding(work, handle)
            require_single_live_link(handle)
            os.fsync(stream.fileno())
            _require_free(target)
            try:
                move_open_file(handle, target)
            except OSError as exc:
                if getattr(exc, 'winerror', None) in (80, 183) or isinstance(
                    exc, FileExistsError
                ):
                    raise ExportConflictError(
                        f'путь назначения занят: {target}'
                    ) from exc
                # Windows может вернуть другой код, например при занятом каталоге.
                _require_free(target)
                raise
    except BaseException as exc:
        try:
            _clean_work(work, identity)
        except OSError as cleanup:
            exc.add_note(f'не удалось удалить временный файл {work}: {cleanup}')
        raise
    return replace(result, path=target)


def publish_export_mp3(
    source: Path, destination: Path, relative: Path
) -> NormalizedMP3:
    """Публикует трек. Занятое имя вызывает ExportConflictError, сбой — OSError."""
    _check_components(relative)
    if relative.anchor or '..' in relative.parts or relative.suffix.lower() != '.mp3':
        raise OSError(f'недопустимый относительный путь MP3: {relative}')
    source, destination = validate_export_roots(source, destination)
    original, target = source / relative, destination / relative
    with guarded_directory(original.parent):
        inspect_file(original)
        _create_parents(_existing_destination(destination), target.parent)
        with guarded_directory(target.parent):
            # Повторная сверка под защитой каталогов перед любой записью файла.
            validate_export_roots(source, destination)
            _require_free(target)
            with guarded_file(original):
                return _publish(original, target)

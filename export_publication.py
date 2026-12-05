"""Подготовка и публикация экспортных MP3."""

import ntpath
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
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


class ExportDestinationError(OSError):
    """Запись в назначение или доступ к нему потеряны."""


@contextmanager
def _destination_operation() -> Iterator[None]:
    try:
        yield
    except ExportConflictError:
        raise
    except OSError as exc:
        raise ExportDestinationError(str(exc)) from exc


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
    # Сравнение идентификаторов учитывает короткие имена и другие алиасы тома.
    source_info = source.stat()
    with _destination_operation():
        existing = _existing_destination(destination)
        existing_info = existing.stat()
        inside_source = any(
            os.path.samestat(source_info, path.stat())
            for path in (existing, *existing.parents)
        )
        if not windows_local_ntfs(existing):
            raise OSError('для назначения требуется локальный NTFS в Windows')
    if inside_source or (
        existing == destination
        and any(
            os.path.samestat(existing_info, path.stat())
            for path in (source, *source.parents)
        )
    ):
        raise OSError('корни экспорта должны быть раздельными и невложенными')
    return source, destination


def iter_export_mp3s(
    source: Path,
    *,
    on_skip: Callable[[Path, str], None] | None = None,
    on_error: Callable[[Path, OSError], None] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> Iterator[Path]:
    """Возвращает относительные пути обычных MP3 из дерева источника."""
    source = _absolute_root(source)
    directories = [source]
    while directories:
        if checkpoint is not None:
            checkpoint()
        directory = directories.pop()
        with guarded_directory(directory), os.scandir(directory) as entries:
            files = []
            for entry in entries:
                if checkpoint is not None:
                    checkpoint()
                path = Path(entry.path)
                try:
                    info = entry_info(path)
                except (FileNotFoundError, ReparsePointError) as exc:
                    if on_skip is not None and path.suffix.lower() == '.mp3':
                        on_skip(path.relative_to(source), str(exc))
                    continue
                except OSError as exc:
                    if on_error is None or path.suffix.lower() != '.mp3':
                        raise
                    on_error(path.relative_to(source), exc)
                    continue
                if stat.S_ISDIR(info.st_mode):
                    directories.append(path)
                elif path.suffix.lower() == '.mp3':
                    relative = path.relative_to(source)
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        files.append(relative)
                    elif on_skip is not None:
                        on_skip(relative, 'требуется обычный файл с одной ссылкой')
        yield from files


def _require_free(target: Path) -> None:
    if entry_exists(target):
        raise ExportConflictError(f'путь назначения занят: {target}')


def _create_parents(anchor: Path, directory: Path) -> None:
    for part in directory.relative_to(anchor).parts:
        with guarded_directory(anchor), suppress(FileExistsError):
            anchor /= part
            anchor.mkdir()
        if not stat.S_ISDIR(entry_info(anchor).st_mode):
            raise ExportConflictError(f'путь назначения занят: {anchor}')
        check_directory(anchor)


@contextmanager
def guarded_export_destination(source: Path, destination: Path) -> Iterator[None]:
    """Создаёт каталог отчёта, проверяет корни и удерживает назначение."""
    _create_parents(_existing_destination(destination), destination)
    with guarded_directory(destination):
        validate_export_roots(source, destination)
        yield


def _clean_work(path: Path, identity: FileIdentity) -> None:
    with guarded_file(path, delete=True) as (handle, stream):
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) == identity:
            require_path_binding(path, handle)
            delete_open_file(handle)


def _publish(source: Path, target: Path) -> NormalizedMP3:
    with _destination_operation():
        descriptor, name = tempfile.mkstemp(
            dir=target.parent, prefix='.clean-music-export-', suffix='.tmp'
        )
    work = Path(name)
    with os.fdopen(descriptor, 'wb') as stream:
        info = os.fstat(stream.fileno())
    identity = info.st_dev, info.st_ino
    try:
        with ExitStack() as stack:
            with _destination_operation():
                stack.enter_context(guard_work_name(work, identity))
            try:
                result = normalize_mp3_into(source, work)
                transfer_export_metadata(source, work)
            except PermissionError as exc:
                if exc.filename and Path(exc.filename) == source:
                    raise
                raise ExportDestinationError(str(exc)) from exc
        with (
            _destination_operation(),
            guarded_file(work, delete=True, write=True) as (handle, stream),
        ):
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
    with guarded_directory(original.parent), ExitStack() as stack:
        inspect_file(original)
        with _destination_operation():
            _create_parents(_existing_destination(destination), target.parent)
            stack.enter_context(guarded_directory(target.parent))
            validate_export_roots(source, destination)
            _require_free(target)
        with guarded_file(original):
            return _publish(original, target)

"""Типизированные результаты файловых операций."""

import os
from collections.abc import Callable
from pathlib import Path

from audio_verification import audio_signature, find_ffprobe
from cleanup_interaction import ask_cleanup
from context import SessionContext
from file_state import FileRecord, OperationResult, OperationStatus
from id3v23 import ID3v1ValueError, id3v1_trailer, preserved_frames, updated_trailer
from interactor import UserInteractor
from naming import (
    feat_filename_stems,
    is_artist_digit_removal,
    normalize_feat_pair,
    remove_junk,
    split_qualifiers,
)
from parsing import parse_artist_title
from pipeline_utils import modification_allowed, safe_rename
from report_events import log_operation
from tag_ntfs import guarded_file, read_attributes
from tag_publication import PublicationError, publish_tags, validate_v23_target
from tag_repository import AudioTags, MetadataRead, TagRepository

type RenameFn = Callable[
    [Path, Path, SessionContext, TagRepository, UserInteractor], tuple[str, Path | None]
]

_CONFLICT_REASON = 'конфликт целевого имени; оба файла сохранены'
_RENAME_RESULTS = {
    'renamed': (OperationStatus.SUCCESS, 'файл переименован'),
    'unchanged': (OperationStatus.NOOP, 'имя файла не изменилось'),
    'planned': (OperationStatus.SIMULATED, 'переименование запланировано'),
    'duplicate_exists': (OperationStatus.CONFLICT, _CONFLICT_REASON),
    'skipped': (OperationStatus.ERROR, 'переименование пропущено'),
    'failed': (OperationStatus.UNCERTAIN, 'результат переименования не подтверждён'),
}


class FileExecutor:
    def __init__(self, rename_fn: RenameFn = safe_rename) -> None:
        self._rename_fn = rename_fn

    @staticmethod
    def is_deep_v23(path: Path, ctx: SessionContext) -> bool:
        if not ctx.deep or path.suffix.lower() != '.mp3':
            return False
        physical = ctx.registry.physical_path(ctx.registry.track(path))
        try:
            with physical.open('rb') as stream:
                header = stream.read(4)
                return header == b'ID3\x03' or (
                    (not header.startswith(b'ID3') or header == b'ID3\x04')
                    and bool(id3v1_trailer(stream))
                )
        except OSError:
            return False

    def write_v23(
        self,
        source: Path,
        target: Path,
        artist: str,
        title: str,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        *,
        expected: MetadataRead | None = None,
    ) -> OperationResult:
        ctx.check_cancelled()
        record = ctx.registry.track(source)
        physical = ctx.registry.physical_path(record)
        try:
            if not ctx.deep or not modification_allowed(source, ctx, interactor):
                raise OSError(
                    ctx.get_block_reason(source) or 'нет допуска записи ID3v2 в Deep'
                )
            metadata = repo.get_tags(source)
            before = metadata.tags
            if before is None or record.identity is None:
                raise OSError('не подтверждены теги или идентичность источника')
            if expected is not None and (
                metadata != expected or metadata.stamp != expected.stamp
            ):
                raise OSError('теги изменились после выбора')
            if before == AudioTags(artist, title):
                if source.name != target.name:
                    return self.rename(source, target, ctx, repo, interactor)
                return OperationResult(
                    OperationStatus.NOOP, source, 'теги и имя уже совпадают'
                )
            if self.truncation_reason(source, target, ctx, interactor):
                raise OSError('потеря окончания имени')
            owner = ctx.registry.id_for(target)
            if ctx.is_path_blocked(target) or (
                owner is not None and owner != record.id
            ):
                raise OSError('конечное имя занято или заблокировано')
            command = find_ffprobe()
            new_artist = artist if before.artist != artist else None
            new_title = title if before.title != title else None
            preserve_id3v1 = False
            try:
                with guarded_file(physical) as (_, stream):
                    if not ctx.dry_run:
                        repo.require_expected(physical, stream, metadata)
                    preserved_frames(stream, new_artist, new_title)
                    id3v1 = id3v1_trailer(stream)
                    updated_trailer(stream, new_artist, new_title)
            except ID3v1ValueError as exc:
                legacy_artist = id3v1[33:63].rstrip(b'\0 ').decode('latin-1')
                legacy_title = id3v1[3:33].rstrip(b'\0 ').decode('latin-1')
                changes = ', '.join(
                    f'{field} {value!r}'
                    for field, value in (
                        ('исполнитель', new_artist),
                        ('название', new_title),
                    )
                    if value is not None
                )
                preview = (
                    f'{source.name}: {exc}\n'
                    f'Изменения в ID3v2 — {changes}\n'
                    f'ID3v1 сохранится — исполнитель {legacy_artist!r}, название {legacy_title!r}'
                )
                choice = ask_cleanup(
                    interactor,
                    f'{preview}\nЗаписать только в ID3v2? (y/n) [n]: ',
                    description=preview,
                    kind='id3v2_only',
                    default='n',
                    options=(('y', 'Записать только в ID3v2'), ('n', 'Пропустить')),
                    paths=(source,),
                )
                if choice != 'y':
                    raise
                preserve_id3v1 = True
            ctx.check_cancelled()
            if ctx.dry_run:
                validate_v23_target(source, target)
                if (
                    target != source
                    and os.path.lexists(target)
                    and not ctx.registry.source_vacated(target)
                ):
                    raise OSError('конечное имя занято')
                with guarded_file(physical) as (handle, stream):
                    read_attributes(handle, stream, zone_path=physical)
                    audio_signature(command, physical, id3v23=True)
                repo.simulate_update_tags(source, artist, title)
                ctx.registry.mark_content_modeled(record.id)
                if target.name != source.name:
                    repo.simulate_rename(source, target)
            else:
                if ctx.recovery is None:
                    raise OSError('нет блокировки восстановления')
                try:
                    identity = publish_tags(
                        ctx.recovery,
                        source.absolute(),
                        record.identity,
                        repo,
                        command,
                        new_artist,
                        new_title,
                        target=target.absolute(),
                        expected=metadata,
                        preserve_id3v1=preserve_id3v1,
                    )
                except PublicationError as exc:
                    if exc.confirmed is None:
                        raise
                    identity = exc.confirmed
                    ctx.block_path(target, str(exc))
                    interactor.display_error(
                        f'{target.name}: результат подтверждён, очистка не завершена: {exc}'
                    )
                ctx.registry.confirm_replacement(record.id, identity)
                repo.invalidate(source)
                repo.invalidate(target)
                log_operation(
                    'tags',
                    source,
                    'успех',
                    'ID3v2 обновлён, ID3v1 сохранён по выбору пользователя'
                    if preserve_id3v1
                    else 'проверены теги ID3v2',
                    artist=artist,
                    title=title,
                )
                if ctx.report is not None:
                    ctx.report.record_tag_publication(source, identity)
                    if source.name != target.name:
                        ctx.report.record_rename(source, target)
            if source.name != target.name:
                ctx.registry.update_path(record.id, target, simulated=ctx.dry_run)
                log_operation(
                    'rename',
                    source,
                    'ПРЕДЛОЖЕНИЕ' if ctx.dry_run else 'успех',
                    'публикация тегов и имени',
                    target=target,
                )
            if source in ctx.missing_files:
                ctx.missing_files.remove(source)
            ctx.increment_stat('tags_written')
            return OperationResult(
                OperationStatus.SIMULATED if ctx.dry_run else OperationStatus.SUCCESS,
                target,
                'теги и имя ID3v2',
            )
        except OSError as exc:
            reason = str(exc)
            ctx.block_path(source, reason)
            if isinstance(exc, PublicationError):
                ctx.block_path(target, reason)
            log_operation(
                'tags', source, 'отказ', reason, target=target, proposed=ctx.dry_run
            )
            interactor.display_error(f'{source.name}: {reason}')
            return OperationResult(OperationStatus.ERROR, source, reason)

    @staticmethod
    def truncation_reason(
        source: Path, target: Path, ctx: SessionContext, interactor: UserInteractor
    ) -> str:
        if source.stem == target.stem:
            return ''
        before = parse_artist_title(remove_junk(source.stem))
        after = parse_artist_title(remove_junk(target.stem))
        if before and after:
            if ctx.deep:
                artist, title = normalize_feat_pair(*before)
                _, target_title = normalize_feat_pair(*after)
                if (
                    artist != before[0]
                    and artist.casefold() == after[0].casefold()
                    and title.casefold() == target_title.casefold()
                ):
                    return ''
            for field, old, new in zip(
                ('исполнителя', 'названия'), before, after, strict=True
            ):
                old_base, _ = split_qualifiers(old)
                new_base, _ = split_qualifiers(new)
                old_key, new_key = (
                    ''.join(c for c in value.casefold() if c.isalnum())
                    for value in (old_base, new_base)
                )
                if new_key and old_key != new_key and old_key.startswith(new_key):
                    reason = f'потеря окончания {field}: {old} → {new}'
                    interactor.display(
                        f'{source.name} → {target.name}: блокировка, {reason}'
                    )
                    log_operation(
                        'rename',
                        source,
                        'блокировка',
                        reason,
                        target=target,
                        proposed=ctx.dry_run,
                    )
                    return reason
        return ''

    def write_tags(
        self,
        path: Path,
        artist: str,
        title: str,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        *,
        expected: MetadataRead | None = None,
    ) -> OperationResult:
        ctx.check_cancelled()
        if self.is_deep_v23(path, ctx):
            return self.write_v23(
                path, path, artist, title, ctx, repo, interactor, expected=expected
            )
        record = ctx.registry.track(path)
        current = ctx.present_path(record.id)
        if current is None:
            reason = 'файл отсутствует'
            log_operation(
                'tags',
                record.path,
                'отказ',
                reason,
                artist=artist,
                title=title,
                proposed=ctx.dry_run,
            )
            return OperationResult(OperationStatus.ERROR, None, reason)

        if not modification_allowed(current, ctx, interactor):
            reason = (
                ctx.get_block_reason(current)
                or 'запись тегов заблокирована, причина не указана'
            )
            log_operation(
                'tags',
                current,
                'блокировка',
                reason,
                artist=artist,
                title=title,
                proposed=ctx.dry_run,
            )
            return OperationResult(OperationStatus.ERROR, current, reason)

        metadata = expected if expected is not None else repo.get_tags(current)

        def publish(
            artist: str | None, title: str | None
        ) -> tuple[OperationStatus, str]:
            return self._publish_tag_change(
                current, record, artist, title, ctx, repo, interactor, metadata
            )

        ctx.check_cancelled()
        result = repo.apply_tags(
            current,
            artist,
            title,
            simulated=ctx.dry_run,
            publish=publish,
            expected=metadata,
        )
        if result.is_model_change:
            ctx.registry.mark_content_modeled(record.id)
        if result.is_confirmed_change or result.is_model_change:
            ctx.increment_stat('tags_written')
            if current in ctx.missing_files:
                ctx.missing_files.remove(current)
        if result.status in (OperationStatus.ERROR, OperationStatus.UNCERTAIN):
            ctx.block_path(current, result.reason)
            if result.reason != 'ffprobe недоступен':
                interactor.display_error(f'{current.name}: {result.reason}')
        return result

    @staticmethod
    def _publish_tag_change(
        current: Path,
        record: FileRecord,
        artist: str | None,
        title: str | None,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        expected: MetadataRead,
    ) -> tuple[OperationStatus, str]:
        try:
            command = find_ffprobe()
        except OSError as exc:
            if not ctx.ffprobe_missing_reported:
                interactor.display_error(str(exc))
                ctx.ffprobe_missing_reported = True
            return OperationStatus.ERROR, 'ffprobe недоступен'
        if ctx.recovery is None or record.identity is None:
            return (
                OperationStatus.ERROR,
                'нет блокировки восстановления или идентичности файла',
            )
        ctx.check_cancelled()
        try:
            identity = publish_tags(
                ctx.recovery,
                current.absolute(),
                record.identity,
                repo,
                command,
                artist,
                title,
                allow_zone=ctx.deep,
                expected=expected,
            )
        except PublicationError as exc:
            if exc.confirmed is None:
                return OperationStatus.UNCERTAIN, str(exc)
            ctx.registry.confirm_replacement(record.id, exc.confirmed)
            if ctx.report is not None:
                ctx.report.record_tag_publication(current, exc.confirmed)
            ctx.block_path(current, str(exc))
            interactor.display_error(
                f'{current.name}: теги записаны, очистка не завершена: {exc}'
            )
            return (
                OperationStatus.SUCCESS,
                f'теги записаны, очистка не завершена: {exc}',
            )
        except OSError as exc:
            return OperationStatus.ERROR, str(exc)
        ctx.registry.confirm_replacement(record.id, identity)
        if ctx.report is not None:
            ctx.report.record_tag_publication(current, identity)
        return OperationStatus.SUCCESS, 'запись выбранных artist/title подтверждена'

    def rename(
        self,
        old_path: Path,
        new_path: Path,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        *,
        allow_feat_move: bool = False,
        allow_artist_digit_removal: bool = False,
    ) -> OperationResult:
        ctx.check_cancelled()
        registry = ctx.registry
        record = registry.track(old_path.absolute())
        if not record.present:
            return OperationResult(OperationStatus.ERROR, None, 'файл отсутствует')
        if str(record.path.absolute()) != str(old_path.absolute()):
            old_path = record.path
        target = new_path.absolute()
        source_tags = parse_artist_title(old_path.stem) if allow_feat_move else None
        feat_names = feat_filename_stems(*source_tags) if source_tags else None
        feat_move = feat_names and feat_names[1].casefold() == target.stem.casefold()
        digit_removal = allow_artist_digit_removal and is_artist_digit_removal(
            parse_artist_title(old_path.stem), parse_artist_title(target.stem)
        )
        if not (ctx.deep and (feat_move or digit_removal)):
            reason = self.truncation_reason(old_path, target, ctx, interactor)
            if reason:
                return OperationResult(OperationStatus.ERROR, old_path, reason)
        status, path = self._rename_fn(old_path, new_path, ctx, repo, interactor)
        try:
            operation_status, default_reason = _RENAME_RESULTS[status]
        except KeyError:
            raise ValueError(f'Неизвестный статус переименования: {status!r}') from None

        if operation_status is OperationStatus.SUCCESS:
            owner = registry.id_for(target)
            if owner is not None and owner != record.id:
                registry.mark_missing(owner)

        if operation_status in (OperationStatus.SUCCESS, OperationStatus.SIMULATED):
            missing_ids = ctx.file_ids(ctx.missing_files)
            registry.update_path(
                record.id,
                target,
                simulated=operation_status is OperationStatus.SIMULATED,
            )
            ctx.missing_files = [
                entry.path
                for file_id in missing_ids
                if (entry := registry.record_of(file_id)).present
            ]
        elif operation_status in (OperationStatus.ERROR, OperationStatus.UNCERTAIN):
            path = None

        reason = ctx.get_block_reason(old_path) or default_reason
        if operation_status is OperationStatus.UNCERTAIN:
            for candidate in (old_path, new_path):
                if not ctx.is_path_blocked(candidate):
                    ctx.block_path(candidate, reason)
        return OperationResult(operation_status, path, reason)

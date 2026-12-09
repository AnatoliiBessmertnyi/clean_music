"""Конкретные этапы (Stages) конвейера обработки аудиофайлов."""

import re
from collections.abc import Callable
from pathlib import Path

from cleanup_interaction import ask_cleanup, numbered_options
from config import (
    INVALID_FILENAME_CHARS,
)
from context import SessionContext
from deep_review import review_missing_tags
from interactor import UserInteractor
from naming import (
    build_safe_filename,
    normalize_dash,
    normalize_filename_stem,
    preserve_name_qualifiers,
    remove_junk,
)
from parsing import (
    filename_tag_defaults,
    parse_artist_title,
)
from pipeline_utils import (
    clean_filename_safely,
    find_artist_variations,
    modification_allowed,
    process_duplicates,
    select_indices,
)
from tag_renaming import TagRenamingStage as TagRenamingStage
from tag_renaming import _file_executor, _update_tags
from tag_repository import AudioTags, MetadataRead, ReadStatus, TagRepository


def process_rename_batch(
    files: list[Path],
    candidates: list[Path],
    transform: Callable[[str], str],
    description: str,
    ctx: SessionContext,
    repo: TagRepository,
    interactor: UserInteractor,
    stat_key: str,
) -> list[Path]:
    """Универсальная обработка пакета переименований."""
    if not candidates:
        return files

    labels = [f'{f.name}  ->  {transform(f.stem)}{f.suffix}' for f in candidates]
    idx = select_indices(
        labels,
        f'Найдено {len(candidates)} {description}',
        interactor,
        paths=tuple(candidates),
    )
    chosen = {candidates[i] for i in idx}

    new_files = []
    for f in files:
        if f not in chosen:
            new_files.append(f)
            continue
        new_path = f.with_name(transform(f.stem) + f.suffix)
        result = _file_executor.rename(f, new_path, ctx, repo, interactor)
        if result.is_confirmed_change or result.is_model_change:
            ctx.increment_stat(stat_key)
        if (
            result.is_confirmed_change or result.is_model_change
        ) and result.path is not None:
            new_files.append(result.path)
        else:
            new_files.append(f)

    count = (ctx.planned_stats if ctx.dry_run else ctx.stats).get(stat_key, 0)
    if count:
        label = 'Запланировано переименований' if ctx.dry_run else 'Обработано файлов'
        interactor.display(f'  {label}: {count}')

    return new_files


class JunkCleaningStage:
    """Этап 1: Очистка имён файлов и тегов от мусорных вставок (например, vksaver)."""

    @property
    def name(self) -> str:
        return 'Очистка от мусора'

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        files = ctx.present_paths(ctx.file_ids(files))
        # Подэтап 1.1: Очистка имён файлов
        junk_files = [f for f in files if remove_junk(f.stem) != f.stem.strip()]
        current_files = process_rename_batch(
            files=files,
            candidates=junk_files,
            transform=remove_junk,
            description='файлов с мусором (vksaver)',
            ctx=ctx,
            repo=repo,
            interactor=interactor,
            stat_key='junk_removed',
        )

        # Подэтап 1.2: Очистка тегов
        self._clean_tag_junk(current_files, ctx, repo, interactor)

        return current_files

    def _clean_tag_junk(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> None:
        """Очищает мусор из тегов исполнителя и названия."""
        candidates = []
        for f in files:
            metadata = repo.get_tags(f)
            tags = metadata.complete_tags
            if not tags:
                continue

            artist, title = str(tags.artist), str(tags.title)
            new_artist = remove_junk(artist)
            new_title = remove_junk(title)

            if new_artist != artist or new_title != title:
                candidates.append((f, artist, title, new_artist, new_title, metadata))

        if not candidates:
            interactor.display('  Файлов с мусором в тегах не найдено.')
            return

        interactor.display(f'\nНайдено {len(candidates)} файлов с мусором в тегах:')
        for i, (f, artist, title, new_artist, new_title, _) in enumerate(candidates, 1):
            interactor.display(f'  {i}. {f.name}')
            if new_artist != artist:
                interactor.display(f'      Исполнитель: {artist!r} → {new_artist!r}')
            if new_title != title:
                interactor.display(f'      Название:    {title!r} → {new_title!r}')

        idx = select_indices(
            [f.name for f, *_ in candidates],
            'Какие файлы очистить?',
            interactor,
            paths=tuple(f for f, *_ in candidates),
        )

        cleaned_count = 0
        for i in idx:
            f, _, _, new_artist, new_title, metadata = candidates[i]
            if _update_tags(f, new_artist, new_title, ctx, repo, interactor, metadata):
                label = 'Запланирована очистка тегов' if ctx.dry_run else 'Теги очищены'
                interactor.display(f'  {label}: {f.name}')
                cleaned_count += 1

        if cleaned_count:
            ctx.increment_stat('tags_cleaned', cleaned_count)


class NormalizationStage:
    """Этап 2: Нормализация тире и пробелов в именах файлов."""

    @property
    def name(self) -> str:
        return 'Нормализация тире и пробелов'

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        files = ctx.present_paths(ctx.file_ids(files))

        def normalize_text(text: str) -> str:
            text = normalize_dash(text)
            return normalize_filename_stem(text)

        candidates = [f for f in files if normalize_text(f.stem) != f.stem]

        return process_rename_batch(
            files=files,
            candidates=candidates,
            transform=normalize_text,
            description='файлов с нестандартными тире или лишними пробелами',
            ctx=ctx,
            repo=repo,
            interactor=interactor,
            stat_key='dash_normalized',
        )


class TagWritingStage:
    """Этап 4: Запись тегов из имени файла для файлов без тегов."""

    @property
    def name(self) -> str:
        return 'Запись тегов из имени файла'

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        file_ids = ctx.file_ids(files)
        files = ctx.present_paths(file_ids)
        tags_to_write: list[tuple[Path, MetadataRead, str, str]] = []

        for f in files:
            parsed = parse_artist_title(f.stem)
            if not parsed:
                continue
            metadata = repo.get_tags(f)
            tags = metadata.tags
            if tags is None or metadata.status is ReadStatus.COMPLETE:
                continue
            artist, title = filename_tag_defaults(parsed, tags.title)
            tags_to_write.append(
                (f, metadata, tags.artist or artist, tags.title or title)
            )

        if not tags_to_write:
            return files

        labels: list[str] = []
        for f, _, artist, title in tags_to_write:
            new_filename = build_safe_filename(
                artist, title, f.suffix, source_stem=f.stem
            )
            if new_filename != f.name:
                labels.append(
                    f'{f.name} → {new_filename} (artist: {artist!r}, title: {title!r})'
                )
            else:
                labels.append(f'{f.name} (artist: {artist!r}, title: {title!r})')

        selected_indices = select_indices(
            labels,
            f'Найдено {len(tags_to_write)} файлов с корректным именем и незаполненными тегами. Записать теги?',
            interactor,
            paths=tuple(f for f, *_ in tags_to_write),
        )

        written_count = 0
        renamed_count = 0

        for i in selected_indices:
            f, metadata, artist, title = tags_to_write[i]
            current_metadata = repo.get_tags(f)
            if current_metadata != metadata:
                reason = current_metadata.error or 'метаданные изменились после выбора'
                interactor.display_error(f'{f.name}: запись тегов пропущена: {reason}')
                continue

            new_filename = build_safe_filename(
                artist, title, f.suffix, source_stem=f.stem
            )
            target = f.with_name(new_filename)
            if ctx.deep and _file_executor.truncation_reason(
                f, target, ctx, interactor
            ):
                continue

            combined = _file_executor.is_deep_v23(f, ctx)
            if combined:
                result = _file_executor.write_v23(
                    f,
                    target,
                    artist,
                    title,
                    ctx,
                    repo,
                    interactor,
                    expected=metadata,
                )
            else:
                result = _file_executor.write_tags(
                    f, artist, title, ctx, repo, interactor, expected=metadata
                )
            if not (result.is_confirmed_change or result.is_model_change):
                continue
            written_count += 1
            if new_filename != f.name:
                if combined:
                    ctx.increment_stat('renamed_by_tags')
                    renamed_count += 1
                    continue
                renamed = _file_executor.rename(f, target, ctx, repo, interactor)
                if renamed.is_confirmed_change or renamed.is_model_change:
                    ctx.increment_stat('renamed_by_tags')
                    renamed_count += 1

        if written_count:
            label = 'Запланировано записей тегов' if ctx.dry_run else 'Записано тегов'
            interactor.display(f'  {label}: {written_count}')
        if renamed_count:
            label = (
                'Запланировано переименований'
                if ctx.dry_run
                else 'Переименовано файлов'
            )
            interactor.display(f'  {label}: {renamed_count}')

        return ctx.present_paths(file_ids)


class DuplicateResolutionStage:
    """Этап 5: Анализ кандидатов и применение подтверждённых решений в deep."""

    @property
    def name(self) -> str:
        return 'Поиск кандидатов в дубликаты'

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        return process_duplicates(
            ctx.present_paths(ctx.file_ids(files)), ctx, repo, interactor
        )


class ArtistNormalizationStage:
    """Этап 6: Нормализация имён исполнителей."""

    @property
    def name(self) -> str:
        return 'Нормализация имён исполнителей'

    @staticmethod
    def _target(
        f: Path, new_full_artist: str, ctx: SessionContext, interactor: UserInteractor
    ) -> Path | None:
        parsed = parse_artist_title(f.stem)
        if parsed and parsed[0] != new_full_artist:
            raw_name = f'{new_full_artist} - {parsed[1]}'

            if INVALID_FILENAME_CHARS.search(raw_name):
                base_name = clean_filename_safely(raw_name, f.name, ctx, interactor)
                if not base_name or base_name == 'SKIP':
                    ctx.log_debug(f'Пропущен из-за недопустимых символов: {f.name}')
                    return None
            else:
                base_name = raw_name

            new_name = (
                f'{preserve_name_qualifiers(base_name, f.stem, raw_name)}{f.suffix}'
            )
            return f.with_name(new_name)
        return f

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        file_ids = ctx.file_ids(files)
        files = ctx.present_paths(file_ids)

        metadata_by_path = {path: repo.get_tags(path) for path in files}
        artist_variations = find_artist_variations(metadata_by_path)
        ids_by_path = {path: ctx.registry.track(path).id for path in files}
        unique_normalized: set[str] = set()

        if not artist_variations:
            return files

        interactor.display(
            f'\nНайдено {len(artist_variations)} исполнителей с разными вариантами написания.'
        )

        for key, entries in artist_variations.items():
            artist_counts: dict[str, int] = {}
            for _, _, individual_artist in entries:
                artist_counts[individual_artist] = (
                    artist_counts.get(individual_artist, 0) + 1
                )

            sorted_artists = sorted(
                artist_counts.items(), key=lambda x: x[1], reverse=True
            )

            interactor.display(f'\nИсполнитель: {key}')
            interactor.display('Варианты написания:')
            for i, (artist, count) in enumerate(sorted_artists, 1):
                interactor.display(f'  {i}. {artist} ({count} файлов)')

            choice = ask_cleanup(
                interactor,
                'Выберите номер варианта (n - пропустить) [1]: ',
                kind='artist_spelling',
                default='1',
                cli_default='',
                options=(
                    *numbered_options(
                        f'{artist} ({count} файлов)' for artist, count in sorted_artists
                    ),
                    ('n', 'Пропустить'),
                ),
            )
            if choice in ('n', 'no', 'н', 'нет'):
                continue

            if choice in ('', '1'):
                selected_idx = 0
            else:
                try:
                    selected_idx = int(choice) - 1
                    if not (0 <= selected_idx < len(sorted_artists)):
                        interactor.display('Некорректный номер, пропускаю.')
                        continue
                except ValueError:
                    interactor.display_error('Некорректный ввод. Группа пропущена.')
                    continue

            canonical = sorted_artists[selected_idx][0]
            ctx.log_debug(
                f'Обрабатываю исполнителя {key!r}, канонический вариант: {canonical!r}'
            )

            processed_files: set[int] = set()
            for original, _, individual_artist in entries:
                file_id = ids_by_path[original]
                if file_id in processed_files or individual_artist == canonical:
                    continue
                f = ctx.present_path(file_id)
                metadata = metadata_by_path[original]
                if f is None or (tags := metadata.complete_tags) is None:
                    continue

                new_full_artist = re.sub(
                    r'\b' + re.escape(individual_artist) + r'\b',
                    canonical,
                    tags.artist,
                    flags=re.IGNORECASE,
                )
                combined = _file_executor.is_deep_v23(f, ctx)
                if combined:
                    target = self._target(f, new_full_artist, ctx, interactor)
                    if target is None:
                        continue
                    result = _file_executor.write_v23(
                        f,
                        target,
                        new_full_artist,
                        tags.title,
                        ctx,
                        repo,
                        interactor,
                        expected=metadata,
                    )
                else:
                    result = _file_executor.write_tags(
                        f,
                        new_full_artist,
                        tags.title,
                        ctx,
                        repo,
                        interactor,
                        expected=metadata,
                    )
                if not (result.is_confirmed_change or result.is_model_change):
                    continue
                processed_files.add(file_id)
                ctx.increment_stat('artists_normalized')
                unique_normalized.add(key)
                if combined:
                    if result.path and result.path.name != f.name:
                        ctx.increment_stat('renamed_by_tags')
                else:
                    target = self._target(f, new_full_artist, ctx, interactor)
                    if target and target.name != f.name:
                        renamed = _file_executor.rename(
                            f, target, ctx, repo, interactor
                        )
                        if renamed.is_confirmed_change or renamed.is_model_change:
                            ctx.increment_stat('renamed_by_tags')

                current = ctx.present_path(file_id)
                if current is not None:
                    updated = repo.get_tags(current)
                    if updated.tags == AudioTags(new_full_artist, tags.title):
                        metadata_by_path[original] = updated

        ctx.increment_stat('artists_normalized_unique', len(unique_normalized))
        return ctx.present_paths(file_ids)


class ManualInputStage:
    """Этап 7: Заполнение отсутствующих полей тегов."""

    @property
    def name(self) -> str:
        return 'Ручное заполнение отсутствующих тегов'

    @staticmethod
    def _target(
        f: Path,
        artist: str,
        title: str,
        ctx: SessionContext,
        interactor: UserInteractor,
    ) -> Path | None:
        raw_name = f'{artist} - {title}'

        if INVALID_FILENAME_CHARS.search(raw_name):
            base_name = clean_filename_safely(raw_name, f.name, ctx, interactor)
            if not base_name or base_name == 'SKIP':
                interactor.display(f'  Переименование пропущено: {f.name}')
                return None
        else:
            base_name = raw_name

        new_name = f'{preserve_name_qualifiers(base_name, f.stem, raw_name)}{f.suffix}'
        return f.with_name(new_name)

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        file_ids = ctx.file_ids(files)
        files = ctx.present_paths(file_ids)

        candidates: list[tuple[Path, MetadataRead]] = []
        for f in files:
            metadata = repo.get_tags(f)
            if metadata.tags is None:
                interactor.display_error(
                    f'{f.name}: обработка тегов пропущена: '
                    f'{metadata.error or "чтение метаданных не подтверждено"}'
                )
            elif metadata.status is not ReadStatus.COMPLETE:
                candidates.append((f, metadata))
        ctx.missing_files = [f for f, _ in candidates]

        if not candidates:
            ctx._still_missing = []  # type: ignore[attr-defined]
            return files

        selected_indices = select_indices(
            [f.name for f, _ in candidates],
            f'Найдено {len(candidates)} файлов с незаполненными тегами. Заполнить вручную?',
            interactor,
            paths=tuple(f for f, _ in candidates),
        )

        for i in selected_indices:
            f, metadata = candidates[i]
            tags = metadata.tags
            assert tags is not None
            if not modification_allowed(f, ctx, interactor):
                continue
            interactor.display(f'\n  Файл: {f.name}')
            if ctx.deep:
                selected_tags = review_missing_tags(f, metadata, ctx, interactor)
                if selected_tags is None:
                    continue
                tags = selected_tags
            artist = tags.artist
            title = tags.title
            if not artist:
                if title:
                    interactor.display(f'  Название из тега: {title}')
                elif (parsed := parse_artist_title(f.stem)) is not None:
                    _, title = filename_tag_defaults(parsed, '')
                    if title:
                        interactor.display(f'  Название из имени: {title}')
                artist = ask_cleanup(
                    interactor,
                    '  Введите исполнителя (Enter - пропустить): ',
                    kind='artist',
                    paths=(f,),
                    input_kind='text',
                ).strip()
            if not artist:
                continue
            if not title:
                title = ask_cleanup(
                    interactor,
                    '  Введите название (Enter - пропустить): ',
                    kind='title',
                    paths=(f,),
                    input_kind='text',
                ).strip()
            if not title:
                continue

            current_metadata = repo.get_tags(f)
            if current_metadata != metadata or current_metadata.stamp != metadata.stamp:
                reason = current_metadata.error or 'метаданные изменились после выбора'
                interactor.display_error(f'{f.name}: запись тегов пропущена: {reason}')
                continue
            combined = _file_executor.is_deep_v23(f, ctx)
            if combined:
                target = self._target(f, artist, title, ctx, interactor)
                if target is None:
                    continue
                result = _file_executor.write_v23(
                    f, target, artist, title, ctx, repo, interactor, expected=metadata
                )
            else:
                result = _file_executor.write_tags(
                    f, artist, title, ctx, repo, interactor, expected=metadata
                )
            if not (result.is_confirmed_change or result.is_model_change):
                continue
            ctx.increment_stat('manual_input')
            if not combined:
                target = self._target(f, artist, title, ctx, interactor)
                if target and target.name != f.name:
                    _file_executor.rename(f, target, ctx, repo, interactor)

        ctx._still_missing = ctx.missing_files.copy()  # type: ignore[attr-defined]
        return ctx.present_paths(file_ids)

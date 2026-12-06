"""Этап переименования файлов по тегам и обработки расхождений."""

from pathlib import Path

from cleanup_interaction import ReviewRow, ask_cleanup, review_cleanup
from config import (
    FEAT_VARIANTS_PATTERN,
    INVALID_FILENAME_CHARS,
)
from context import SessionContext
from file_operations import FileExecutor
from file_state import OperationResult, OperationStatus
from filename_choices import (
    already_sanitized,
    choose_strategy_for_group,
    invalid_name_group,
)
from interactor import UserInteractor
from naming import (
    build_safe_filename,
    feat_filename_stems,
    filename_artist,
    is_artist_digit_removal,
    normalize_artist_separators,
    normalize_feat_pair,
    normalize_title_spacing,
    preserve_name_qualifiers,
    qualifier_name_candidate,
    remove_feat_guests_from_artist,
    remove_junk,
)
from parsing import (
    extract_title_from_filename,
    parse_artist_title,
    tags_from_filename,
)
from pipeline_utils import (
    categorize_mismatch,
    select_indices,
)
from strategies import StrategyFactory
from tag_repository import AudioTags, MetadataRead, ReadStatus, TagRepository

_file_executor = FileExecutor()


def _update_tags(
    path: Path,
    artist: str,
    title: str,
    ctx: SessionContext,
    repo: TagRepository,
    interactor: UserInteractor,
    expected: MetadataRead,
) -> bool:
    result = _file_executor.write_tags(
        path, artist, title, ctx, repo, interactor, expected=expected
    )
    return result.is_confirmed_change or result.is_model_change


class TagRenamingStage:
    """Этап 3: Переименование файлов по тегам с нормализацией метаданных."""

    def __init__(self) -> None:
        self._pending_v23: dict[Path, tuple[MetadataRead, AudioTags]] = {}
        self._protected_mismatches: dict[Path, str] = {}

    def _tags(self, path: Path, repo: TagRepository) -> AudioTags | None:
        pending = self._pending_v23.get(path)
        return pending[1] if pending else repo.get_tags(path).complete_tags

    @staticmethod
    def _deep_feat_target(
        path: Path, tags: AudioTags, ctx: SessionContext
    ) -> str | None:
        if not ctx.deep:
            return None
        artist, title = tags.artist, tags.title
        prefix = FEAT_VARIANTS_PATTERN.match(title)
        if prefix:
            guest_and_title = parse_artist_title(title[prefix.end() :])
            if guest_and_title is None:
                return None
            guest, title = guest_and_title
            artist = f'{artist} feat. {guest}'
        names = feat_filename_stems(artist, title)
        if names and path.stem.casefold() in {name.casefold() for name in names}:
            return f'{names[1]}{path.suffix}'
        return None

    def _stage_tags(
        self,
        path: Path,
        artist: str,
        title: str,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        expected: MetadataRead,
    ) -> bool:
        if _file_executor.is_deep_v23(path, ctx):
            if expected.complete_tags is not None:
                pending = self._pending_v23.get(path)
                self._pending_v23[path] = (
                    pending[0] if pending else expected,
                    AudioTags(artist, title),
                )
                interactor.display(
                    f'{path.name}: теги подготовлены до выбора конечного имени'
                )
            return False
        return _update_tags(path, artist, title, ctx, repo, interactor, expected)

    def _rename(
        self,
        path: Path,
        target: Path,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> OperationResult:
        pending = self._pending_v23.pop(path, None)
        if pending:
            original, tags = pending
            return _file_executor.write_v23(
                path,
                target,
                tags.artist,
                tags.title,
                ctx,
                repo,
                interactor,
                expected=original,
            )
        return _file_executor.rename(path, target, ctx, repo, interactor)

    def _use_filename_tags(
        self,
        path: Path,
        artist: str,
        title: str,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        expected: MetadataRead,
    ) -> bool:
        self._pending_v23.pop(path, None)
        return _update_tags(path, artist, title, ctx, repo, interactor, expected)

    @property
    def name(self) -> str:
        return 'Переименование по тегам'

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        self._pending_v23.clear()
        self._protected_mismatches.clear()
        files = ctx.present_paths(ctx.file_ids(files))
        interactor.display(
            '\n  [Подэтап 3.1] Нормализация участников (feat./ft./featuring)'
        )
        interactor.display('  Приводим все вариации к единому формату: (feat. Guest)')
        files = self._normalize_feat(files, ctx, repo, interactor)

        interactor.display('\n  [Подэтап 3.2] Нормализация разделителей исполнителей')
        interactor.display(
            "  Нормализуем запятые и точки с запятой: 'Artist1, Artist2'"
        )
        files = self._normalize_separators(files, ctx, repo, interactor)

        interactor.display('\n  [Подэтап 3.3] Формирование новых имён файлов по тегам')
        files = self._rename_by_tags(files, ctx, repo, interactor)

        interactor.display('\n  [Подэтап 3.4] Обработка расхождений имён и тегов')
        files = self._handle_mismatches(files, ctx, repo, interactor)
        for path in self._pending_v23:
            interactor.display(
                f'{path.name}: связанное переименование пропущено, исходные теги сохранены'
            )
        self._pending_v23.clear()

        interactor.display('\n' + '=' * 60)
        interactor.display('  Этап нормализации тегов и имён завершён.')
        interactor.display('  Переход к поиску дубликатов.')
        interactor.display('=' * 60)

        return files

    # === Подэтап 3.1: feat ===

    def _normalize_feat(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        feat_candidates: list[tuple[Path, str, str, str, str, str, MetadataRead]] = []
        for f in files:
            metadata = repo.get_tags(f)
            pending = self._pending_v23.get(f)
            tags = pending[1] if pending else metadata.complete_tags
            if not tags:
                continue

            if self._deep_feat_target(f, tags, ctx) is not None:
                continue

            artist, title = str(tags.artist), str(tags.title)
            if not (
                FEAT_VARIANTS_PATTERN.search(artist)
                or FEAT_VARIANTS_PATTERN.search(title)
            ):
                continue

            new_artist, new_title = normalize_feat_pair(artist, title)
            new_artist = remove_feat_guests_from_artist(new_artist, new_title)

            if new_artist != artist or new_title != title:
                new_filename = build_safe_filename(
                    new_artist, new_title, f.suffix, source_stem=f.stem
                )
                feat_candidates.append(
                    (f, artist, title, new_artist, new_title, new_filename, metadata)
                )

        if not feat_candidates:
            interactor.display('  Файлов для нормализации (feat.) не найдено.')
            return files

        interactor.display(
            f'\nНайдено {len(feat_candidates)} файлов для нормализации (feat.):'
        )
        for i, (f, artist, title, new_artist, new_title, new_filename, _) in enumerate(
            feat_candidates, 1
        ):
            interactor.display(f'\n  {i}. {f.name}')
            interactor.display('      БЫЛО:')
            interactor.display(f'        Исполнитель: {artist!r}')
            interactor.display(f'        Название:    {title!r}')
            interactor.display('      СТАНЕТ:')
            interactor.display(f'        Исполнитель: {new_artist!r}')
            interactor.display(f'        Название:    {new_title!r}')
            if new_filename != f.name:
                interactor.display(f'        Файл:        {new_filename}')

        selected_indices = select_indices(
            [f.name for f, *_ in feat_candidates],
            '\nКакие файлы нормализовать?',
            interactor,
            paths=tuple(f for f, *_ in feat_candidates),
        )

        normalized_count = 0
        for i in selected_indices:
            f, _, _, new_artist, new_title, _, metadata = feat_candidates[i]
            if self._stage_tags(
                f, new_artist, new_title, ctx, repo, interactor, metadata
            ):
                ctx.log_debug(f'Нормализован (feat.): {f.name}')
                normalized_count += 1

        if normalized_count:
            interactor.display(f'  Нормализовано (feat.): {normalized_count}')

        return files

    # === Подэтап 3.2: разделители ===

    def _normalize_separators(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        sep_candidates: list[tuple[Path, str, str, str, MetadataRead]] = []
        for f in files:
            metadata = repo.get_tags(f)
            pending = self._pending_v23.get(f)
            tags = pending[1] if pending else metadata.complete_tags
            if not tags:
                continue
            artist, title = str(tags.artist), str(tags.title)
            new_artist = normalize_artist_separators(artist)
            if new_artist != artist:
                sep_candidates.append((f, artist, title, new_artist, metadata))

        if not sep_candidates:
            interactor.display('  Файлов для нормализации разделителей не найдено.')
            return files

        interactor.display(
            f'\nНайдено {len(sep_candidates)} файлов для нормализации разделителей:'
        )
        for i, (f, artist, _title, new_artist, _) in enumerate(sep_candidates, 1):
            interactor.display(f'\n  {i}. {f.name}')
            interactor.display('      БЫЛО:')
            interactor.display(f'        Исполнитель: {artist!r}')
            interactor.display('      СТАНЕТ:')
            interactor.display(f'        Исполнитель: {new_artist!r}')

        selected_indices = select_indices(
            [f.name for f, *_ in sep_candidates],
            '\nКакие файлы нормализовать?',
            interactor,
            paths=tuple(f for f, *_ in sep_candidates),
        )

        normalized_count = 0
        for i in selected_indices:
            f, _, title, new_artist, metadata = sep_candidates[i]
            if self._stage_tags(f, new_artist, title, ctx, repo, interactor, metadata):
                ctx.log_debug(f'Нормализован (разделители): {f.name}')
                normalized_count += 1

        if normalized_count:
            interactor.display(f'  Нормализовано разделителей: {normalized_count}')

        return files

    # === Подэтап 3.3: формирование имён по тегам ===

    def _rename_by_tags(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        ctx.log_debug('Подэтап 3.3: формирование имён из тегов')

        interactor.display('  Поиск файлов с недопустимыми символами...')
        invalid_files = self._collect_invalid_filename_files(files, repo)

        strategies: dict[str, tuple[str, dict]] = {}
        if invalid_files:
            interactor.display(
                f'\n  Найдено {sum(len(v) for v in invalid_files.values())} файлов '
                f'с недопустимыми символами в {len(invalid_files)} группах'
            )

            priority_order = ['bilingual_title', 'artist_name']
            other_keys = [k for k in invalid_files if k not in priority_order]
            ordered_keys = priority_order + sorted(other_keys)

            for problem_key in ordered_keys:
                if problem_key not in invalid_files:
                    continue
                examples = invalid_files[problem_key]
                strategy, params = choose_strategy_for_group(
                    problem_key, examples, interactor
                )
                strategies[problem_key] = (strategy, params)

        confirmed: list[tuple[int, Path, str]] = []
        punctuation: list[tuple[int, Path, str]] = []
        safe_candidates: list[tuple[int, Path, str]] = []
        mismatch_candidates: list[tuple[Path, str, str]] = []
        feat_moves: set[Path] = set()
        digit_removals: set[Path] = set()
        missing: list[Path] = []

        for position, f in enumerate(files):
            file_title = extract_title_from_filename(f.stem)
            metadata = repo.get_tags(f)
            pending = self._pending_v23.get(f)
            tags = pending[1] if pending else metadata.complete_tags
            ctx.log_debug(
                f'Анализ: {f.name}, теги: {tags}, извлечённое название: {file_title!r}'
            )

            if tags:
                feat_target = self._deep_feat_target(f, tags, ctx)
                if feat_target is not None and pending is None:
                    if feat_target != f.name:
                        safe_candidates.append((position, f, feat_target))
                        feat_moves.add(f)
                    continue

                artist = remove_junk(str(tags.artist))
                title = remove_junk(str(tags.title))
                raw_name = f'{filename_artist(artist)} - {title}'
                raw_name = normalize_title_spacing(raw_name)
                user_already_chose = False

                invalid_chars = set(INVALID_FILENAME_CHARS.findall(raw_name))
                if invalid_chars or '/' in artist:
                    problem_key = invalid_name_group(artist, title, invalid_chars)

                    if already_sanitized(raw_name, f.stem, problem_key):
                        if f in self._pending_v23:
                            self._rename(f, f, ctx, repo, interactor)
                        continue
                    if problem_key in strategies:
                        strategy, params = strategies[problem_key]

                        if strategy != 'skip':
                            strategy_obj = StrategyFactory.create(
                                strategy, params, interactor, f.name
                            )
                            base_name = strategy_obj.apply(
                                raw_name, set(INVALID_FILENAME_CHARS.findall(raw_name))
                            )
                            if base_name:
                                user_already_chose = True
                                if (
                                    problem_key == 'artist_name'
                                    and strategy == 'remove'
                                ):
                                    # Если исполнитель уже совпадает, остаётся
                                    # отдельное решение о расхождении названий.
                                    current_parts = parse_artist_title(f.stem)
                                    proposed_parts = parse_artist_title(base_name)
                                    if current_parts and proposed_parts:
                                        user_already_chose = (
                                            current_parts[0] != proposed_parts[0]
                                        )
                            else:
                                interactor.display(
                                    f'{f.name}: новое имя не выбрано, файл пропущен.'
                                )
                                continue
                        else:
                            interactor.display(
                                f'{f.name}: выбрано пропустить переименование.'
                            )
                            continue
                    else:
                        interactor.display_error(
                            f'{f.name}: способ исправления имени не выбран.'
                        )
                        continue
                else:
                    base_name = raw_name

                proposed, ambiguous = qualifier_name_candidate(
                    base_name, f.stem, raw_name
                )
                new_name = f'{proposed}{f.suffix}'
                if new_name == f.name:
                    if f in self._pending_v23:
                        self._rename(f, f, ctx, repo, interactor)
                    continue
                if (
                    ctx.deep
                    and pending is None
                    and not ambiguous
                    and is_artist_digit_removal(
                        parse_artist_title(f.stem), parse_artist_title(proposed)
                    )
                ):
                    choice = ask_cleanup(
                        interactor,
                        f'{f.name} → {new_name}: убрать цифру из исполнителя? (y/n) [n]: ',
                        default='n',
                        kind='artist_digit',
                        options=(('y', new_name), ('n', f.name)),
                        paths=(f,),
                    )
                    if choice in ('y', 'yes', 'д', 'да'):
                        confirmed.append((position, f, new_name))
                        digit_removals.add(f)
                    continue
                refusal = _file_executor.truncation_reason(
                    f, f.with_name(new_name), ctx, interactor
                )
                if refusal:
                    self._pending_v23.pop(f, None)
                    if ctx.deep:
                        self._protected_mismatches[f] = refusal
                        mismatch_candidates.append((f, file_title, new_name))
                    continue
                if ambiguous:
                    punctuation.append((position, f, new_name))
                    continue

                if user_already_chose or (
                    self._titles_match(file_title, title)
                    and not self._deep_artist_mismatch(f, new_name, tags, ctx)
                ):
                    safe_candidates.append((position, f, new_name))
                else:
                    mismatch_candidates.append((f, file_title, new_name))
            elif metadata.status is ReadStatus.EMPTY:
                missing.append(f)

        resulting_files = files.copy()
        if punctuation:
            confirmed.extend(self._choose_qualifier_names(punctuation, interactor))
        if safe_candidates:
            labels = [f'{f.name}  ->  {new_name}' for _, f, new_name in safe_candidates]
            selected_indices = select_indices(
                labels,
                f'Найдено {len(safe_candidates)} файлов для переименования по тегам (названия совпадают)',
                interactor,
                paths=tuple(f for _, f, _ in safe_candidates),
            )

            confirmed.extend(safe_candidates[i] for i in selected_indices)

        if confirmed:
            renamed_count = 0
            duplicates_found: list[tuple[Path, Path]] = []

            for position, old_path, new_name in confirmed:
                new_path = old_path.with_name(new_name)
                if old_path in feat_moves or old_path in digit_removals:
                    result = _file_executor.rename(
                        old_path,
                        new_path,
                        ctx,
                        repo,
                        interactor,
                        allow_feat_move=old_path in feat_moves,
                        allow_artist_digit_removal=old_path in digit_removals,
                    )
                else:
                    result = self._rename(old_path, new_path, ctx, repo, interactor)

                if (
                    result.is_confirmed_change or result.is_model_change
                ) and result.path is not None:
                    resulting_files[position] = result.path
                if result.is_confirmed_change or result.is_model_change:
                    ctx.increment_stat('renamed_by_tags')
                    renamed_count += 1
                elif result.status is OperationStatus.CONFLICT:
                    duplicates_found.append((old_path, new_path))

            if renamed_count:
                label = (
                    'Запланировано переименований'
                    if ctx.dry_run
                    else 'Переименовано файлов'
                )
                interactor.display(f'  {label}: {renamed_count}')

            if duplicates_found:
                self._handle_rename_duplicates(duplicates_found, ctx, repo, interactor)

        # Сохраняем missing для этапа 7
        ctx.missing_files = missing
        # Сохраняем mismatch_candidates для подэтапа 3.5
        self._pending_mismatches = mismatch_candidates

        return resulting_files

    @staticmethod
    def _choose_qualifier_names(
        candidates: list[tuple[int, Path, str]], interactor: UserInteractor
    ) -> list[tuple[int, Path, str]]:
        interactor.display('Разная пунктуация в уточнениях:')
        for _, path, name in candidates:
            interactor.display(f'  {path.name} → {name}')
        choice = ask_cleanup(
            interactor,
            'Enter или t — написание из тегов для всей показанной группы, '
            'n — оставить все имена, i — выбирать по файлам: ',
            default='t',
            kind='qualifier_group',
            options=(
                ('t', 'Использовать написание из тегов'),
                ('n', 'Оставить имена'),
                ('i', 'Выбрать по файлам'),
            ),
            paths=tuple(path for _, path, _ in candidates),
        )
        actions = {
            't': 'написание из тегов',
            'n': 'оставить все имена',
            'i': 'по файлам',
        }
        interactor.display(
            f'Решение для группы: {actions.get(choice, "неверный ввод, сохранить имена")}'
        )
        selected = []
        for candidate in candidates:
            _, path, name = candidate
            apply = choice == 't'
            if choice == 'i':
                apply = (
                    ask_cleanup(
                        interactor,
                        f'{path.name} → {name}: t — из тегов, Enter — оставить имя: ',
                        default='n',
                        kind='qualifier_name',
                        options=(('t', name), ('n', path.name)),
                        paths=(path,),
                    )
                    == 't'
                )
            if apply:
                selected.append(candidate)
            interactor.display(
                f'{path.name}: '
                + (f'выбрано имя {name}' if apply else 'оставлено исходное имя')
            )
        return selected

    # === Подэтап 3.4: обработка расхождений ===

    def _handle_mismatches(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        mismatch_candidates: list[tuple[Path, str, str]] = getattr(
            self, '_pending_mismatches', []
        )
        if not mismatch_candidates:
            return files

        # Фильтруем несуществующие и уже корректные
        active_mismatch: list[tuple[Path, str, str]] = []
        for f, file_title, _old_new_name in mismatch_candidates:
            current = ctx.present_path(ctx.registry.track(f).id)
            if current is None:
                continue
            f = current
            tags = self._tags(f, repo)
            if not tags:
                continue

            artist = remove_junk(str(tags.artist))
            title = remove_junk(str(tags.title))
            current_new_name = build_safe_filename(
                artist, title, f.suffix, source_stem=f.stem
            )

            if current_new_name == f.name:
                ctx.log_debug(f'Файл {f.name} уже имеет корректное имя, пропускаю')
                continue

            file_title = extract_title_from_filename(f.stem)
            if (
                f not in self._protected_mismatches
                and self._titles_match(file_title, title)
                and not self._deep_artist_mismatch(f, current_new_name, tags, ctx)
            ):
                ctx.log_debug(f'Файл {f.name} теперь совпадает с тегами, пропускаю')
                continue

            active_mismatch.append((f, file_title, current_new_name))

        if not active_mismatch:
            return files

        renamed_paths: dict[Path, Path] = {}

        def rename_by_tags(path: Path, new_name: str) -> None:
            result = self._rename(path, path.with_name(new_name), ctx, repo, interactor)
            if result.is_confirmed_change or result.is_model_change:
                ctx.increment_stat('renamed_by_tags')
            if (
                result.is_confirmed_change or result.is_model_change
            ) and result.path is not None:
                renamed_paths[path] = result.path

        interactor.display(
            f'\n  Найдено {len(active_mismatch)} файлов с расхождением названий (файл vs теги):'
        )

        categorized: dict[str, list[tuple[Path, str, str, str, str]]] = {
            'A': [],
            'B': [],
            'C': [],
            'D': [],
            'E': [],
        }

        expected_by_path = {}
        for f, file_title, new_name in active_mismatch:
            pending = self._pending_v23.get(f)
            metadata = pending[0] if pending else repo.get_tags(f)
            tags = pending[1] if pending else metadata.complete_tags
            if not tags:
                continue
            expected_by_path[f] = metadata
            tag_artist, tag_title = tags.artist, tags.title
            category = (
                'E'
                if f in self._protected_mismatches
                else categorize_mismatch(f, file_title, tag_title, tag_artist)
            )
            categorized[category].append(
                (f, file_title, new_name, tag_artist, tag_title)
            )

        category_names: dict[str, str] = {
            'A': 'Файлы с номерами треков',
            'B': 'Файлы без тире',
            'C': 'Файлы с feat в имени',
            'D': 'Проблемы с кодировкой',
            'E': 'Спорные случаи',
        }
        category_hints: dict[str, str] = {
            'A': '💡 В имени нет исполнителя',
            'B': '💡 Имя не в формате Artist - Title',
            'C': '💡 В имени есть "feat" вне скобок',
            'D': '💡 Теги содержат кракозябры',
            'E': '💡 Имя и теги различаются',
        }
        category_recommendations: dict[str, str] = {
            'A': 'Переименовать по тегам',
            'B': 'Переименовать по тегам',
            'C': 'Переименовать по тегам',
            'D': 'Обновить теги из имён',
            'E': 'Ручное решение',
        }
        category_defaults: dict[str, str | None] = {
            'A': 't',
            'B': 't',
            'C': 't',
            'D': 'f',
            'E': None,
        }

        for cat_key in ['A', 'B', 'C', 'D', 'E']:
            if not categorized[cat_key]:
                continue
            if cat_key == 'E' and ctx.deep:
                rows: list[ReviewRow] = []
                tags_from_names: dict[Path, tuple[str, str]] = {}
                targets: dict[Path, str] = {}
                for f, _, new_name, artist, title in categorized[cat_key]:
                    expected = expected_by_path[f]
                    original = expected.complete_tags
                    assert original is not None
                    description = f'{original.artist} - {original.title}'
                    refusal = self._protected_mismatches.get(f) or ctx.get_block_reason(
                        f
                    )
                    if refusal:
                        rows.append(ReviewRow(f, f'{description}\n{refusal}', ()))
                        continue
                    label = f'Имя: {f.name} → {new_name}'
                    if (artist, title) != (original.artist, original.title):
                        label += f'; теги: {description} → {artist} - {title}'
                    actions = [('t', label)]
                    targets[f] = new_name
                    parsed = tags_from_filename(
                        f.stem, artist, title, repair_brackets=False
                    )
                    if parsed and parsed != (original.artist, original.title):
                        tags_from_names[f] = parsed
                        actions.append(
                            ('f', f'Теги: {description} → {" - ".join(parsed)}')
                        )
                    rows.append(ReviewRow(f, description, tuple(actions)))

                selected = review_cleanup(interactor, tuple(rows))
                if not selected:
                    continue
                summary = '\n'.join(
                    f'{index + 1}. {row.path.name} | {dict(row.actions)[selected[index]]}'
                    for index, row in enumerate(rows)
                    if index in selected
                )
                if (
                    ask_cleanup(
                        interactor,
                        f'{summary}\nПрименить выбранные правки? (y/n) [n]: ',
                        description='Применить выбранные правки?\n' + summary,
                        kind='mismatch_review_confirm',
                        default='n',
                        options=(('y', 'Применить'), ('n', 'Пропустить все')),
                    )
                    != 'y'
                ):
                    continue

                for index, row in enumerate(rows):
                    if index not in selected:
                        continue
                    f = row.path
                    expected = expected_by_path[f]
                    latest = repo.get_tags(f)
                    if latest != expected or latest.stamp != expected.stamp:
                        interactor.display(
                            f'{f.name}: файл изменился, правка пропущена'
                        )
                    elif selected[index] == 't':
                        rename_by_tags(f, targets[f])
                    else:
                        self._use_filename_tags(
                            f, *tags_from_names[f], ctx, repo, interactor, expected
                        )
                continue

            interactor.display(f'\n{"=" * 60}')
            interactor.display(
                f'Группа {cat_key}: {category_names[cat_key]} - {len(categorized[cat_key])} файлов'
            )
            interactor.display(f'{"=" * 60}')
            interactor.display(category_hints[cat_key])
            interactor.display(f'→ Рекомендация: {category_recommendations[cat_key]}')
            interactor.display('')

            for i, (f, file_title, new_name, tag_artist, tag_title) in enumerate(
                categorized[cat_key], 1
            ):
                tag_str = f'{tag_artist} - {tag_title}'
                interactor.display(f'  {i}. {f.name}')

                if cat_key == 'D':
                    proposed = tags_from_filename(f.stem, tag_artist, tag_title)
                    if proposed:
                        interactor.display('      Файл останется без изменений')
                        interactor.display(f'      Теги: {tag_str}')
                        interactor.display(f'         → {proposed[0]} - {proposed[1]}')
                elif cat_key == 'E':
                    interactor.display(f'      Файл: {file_title or "(нет)"}')
                    interactor.display(f'      Теги: {tag_str}')
                    interactor.display(f'      → {new_name}')
                else:
                    interactor.display(f'      → {new_name}')

            if cat_key != 'E':
                default = category_defaults[cat_key]
                action_name = (
                    'переименовать по тегам'
                    if default == 't'
                    else 'обновить теги из имён'
                )

                choice = ask_cleanup(
                    interactor,
                    f"\nПрименить '{action_name}' ко всей группе? (y/n) [y]: ",
                    default='y',
                    kind='mismatch_group',
                    options=(('y', action_name), ('n', 'Пропустить группу')),
                    paths=tuple(path for path, *_ in categorized[cat_key]),
                )

                if choice in ('', 'y', 'yes', 'д', 'да'):
                    for (
                        f,
                        _file_title,
                        new_name,
                        tag_artist,
                        tag_title,
                    ) in categorized[cat_key]:
                        if default == 't':
                            rename_by_tags(f, new_name)
                        else:
                            proposed = tags_from_filename(f.stem, tag_artist, tag_title)
                            if (
                                proposed
                                and proposed != (tag_artist, tag_title)
                                and self._use_filename_tags(
                                    f,
                                    *proposed,
                                    ctx,
                                    repo,
                                    interactor,
                                    expected_by_path[f],
                                )
                            ):
                                ctx.log_debug(f'Теги обновлены из имени: {f.name}')
                else:
                    interactor.display(f'  Группа {cat_key} пропущена.')

            else:
                interactor.display('\nДля каждого файла выберите действие:')
                interactor.display(
                    '  t - использовать данные из тега (переименовать файл)'
                )
                interactor.display('  f - использовать данные из файла (обновить тег)')
                interactor.display('  n - пропустить')

                last_action = 'n'

                for (
                    f,
                    file_title,
                    current_new_name,
                    tag_artist,
                    tag_title,
                ) in categorized[cat_key]:
                    interactor.display(f'\n  {f.name}')
                    interactor.display(f'      Файл: {file_title or "(нет)"}')
                    interactor.display(f'      Теги: {tag_artist} - {tag_title}')

                    parsed = tags_from_filename(
                        f.stem, tag_artist, tag_title, repair_brackets=False
                    )

                    if last_action == 't':
                        interactor.display(f'      → Новое имя (t): {current_new_name}')
                    elif last_action == 'f':
                        if parsed:
                            interactor.display(
                                f'      → Новые теги (f): {parsed[0]} - {parsed[1]}'
                            )
                        else:
                            interactor.display(
                                f'      → Новые теги (f): {file_title or f.stem}'
                            )
                    else:
                        interactor.display(f'      → Если t: {current_new_name}')
                        if parsed:
                            interactor.display(
                                f'      → Если f: {parsed[0]} - {parsed[1]}'
                            )

                    choice = ask_cleanup(
                        interactor,
                        f'      Действие [t/f/n] ({last_action}): ',
                        default=last_action,
                        kind='name_tag_mismatch',
                        options=(
                            ('t', f'Имя из тегов: {current_new_name}'),
                            (
                                'f',
                                f'Теги из имени: {" - ".join(parsed)}'
                                if parsed
                                else 'Теги из имени',
                            ),
                            ('n', 'Пропустить'),
                        ),
                        paths=(f,),
                    )

                    if choice == last_action and not choice:
                        interactor.display(
                            f'      [Использовано предыдущее действие: {choice}]'
                        )
                    else:
                        last_action = choice

                    if choice == 't':
                        rename_by_tags(f, current_new_name)
                    elif choice == 'f':
                        if (
                            parsed
                            and parsed != (tag_artist, tag_title)
                            and self._use_filename_tags(
                                f,
                                parsed[0],
                                parsed[1],
                                ctx,
                                repo,
                                interactor,
                                expected_by_path[f],
                            )
                        ):
                            ctx.log_debug(f'Теги обновлены из имени: {f.name}')
                    else:
                        interactor.display(f'      Пропущен: {f.name}')

        return [renamed_paths.get(path, path) for path in files]

    # === Обработка дубликатов при переименовании ===

    def _handle_rename_duplicates(
        self,
        duplicates_found: list[tuple[Path, Path]],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> None:
        interactor.display(f'\n  Конфликтов целевого имени: {len(duplicates_found)}')
        for old_path, new_path in duplicates_found:
            interactor.display(f'    {old_path.name} → {new_path.name}')
        interactor.display('  Объединение отключено; оба файла сохранены.')

    # === Приватные вспомогательные методы (чистая логика) ===

    def _collect_invalid_filename_files(
        self, files: list[Path], repo: TagRepository
    ) -> dict[str, list[tuple[Path, str, str]]]:
        """Собирает файлы с недопустимыми символами и группирует их."""
        problems: dict[str, list[tuple[Path, str, str]]] = {}

        for f in files:
            tags = self._tags(f, repo)
            if not tags:
                continue

            artist = remove_junk(str(tags.artist))
            title = remove_junk(str(tags.title))
            raw_name = f'{filename_artist(artist)} - {title}'
            raw_name = normalize_title_spacing(raw_name)

            invalid_chars = set(INVALID_FILENAME_CHARS.findall(raw_name))
            if not invalid_chars and '/' not in artist:
                continue

            problem_key = invalid_name_group(artist, title, invalid_chars)
            if already_sanitized(raw_name, f.stem, problem_key):
                continue

            if problem_key not in problems:
                problems[problem_key] = []

            problems[problem_key].append((f, f.name, raw_name))

        return problems

    def _titles_match(self, file_title: str, tag_title: str) -> bool:
        """Проверяет, совпадают ли названия (с допуском на различия)."""
        f = file_title.lower().strip()
        t = preserve_name_qualifiers(tag_title, file_title).lower().strip()
        if f == t:
            return True
        return f in t or t in f

    @staticmethod
    def _deep_artist_mismatch(
        path: Path, new_name: str, tags: AudioTags, ctx: SessionContext
    ) -> bool:
        if (
            not ctx.deep
            or categorize_mismatch(path, '', tags.title, tags.artist) != 'E'
        ):
            return False
        before = parse_artist_title(path.stem)
        after = parse_artist_title(Path(new_name).stem)
        if before is None or after is None:
            return False
        old, new = (
            ''.join(char for char in artist.casefold() if char.isalnum())
            for artist in (before[0], after[0])
        )
        return old != new

from collections.abc import Callable
from pathlib import Path, PureWindowsPath

from catalog_lookup import LookupBatch, LookupFile, SearchTerm
from cleanup_interaction import ReviewRow, ask_cleanup, review_cleanup
from context import SessionContext
from file_operations import FileExecutor
from interactor import UserInteractor
from naming import build_safe_filename
from parsing import (
    extract_title_from_filename,
    filename_tag_defaults,
    parse_artist_title,
    tags_from_filename,
)
from tag_repository import AudioTags, MetadataRead, ReadStatus, TagRepository

_file_executor = FileExecutor()


def review_deep(
    disputes: list[tuple[Path, str, str, str, str]],
    files: list[Path],
    expected_by_path: dict[Path, MetadataRead],
    ctx: SessionContext,
    repo: TagRepository,
    interactor: UserInteractor,
    protected: dict[Path, str],
    rename_by_tags: Callable[[Path, str], None],
    write_filename_tags: Callable[[Path, tuple[str, str], MetadataRead], bool],
) -> None:
    rows: list[ReviewRow] = []
    tags_from_names: dict[Path, tuple[str, str]] = {}
    targets: dict[Path, str] = {}
    for f, _, new_name, artist, title in disputes:
        expected = expected_by_path[f]
        original = expected.complete_tags
        assert original is not None
        description = f'{original.artist} - {original.title}'
        refusal = protected.get(f) or ctx.get_block_reason(f)
        if refusal:
            rows.append(ReviewRow(f, f'{description}\n{refusal}', ()))
            continue
        label = f'Имя: {f.name} → {new_name}'
        if (artist, title) != (original.artist, original.title):
            label += f'; теги: {description} → {artist} - {title}'
        actions = [('t', label)]
        targets[f] = new_name
        parsed = tags_from_filename(f.stem, artist, title, repair_brackets=False)
        if parsed and parsed != (original.artist, original.title):
            tags_from_names[f] = parsed
            actions.append(('f', f'Теги: {description} → {" - ".join(parsed)}'))
        rows.append(ReviewRow(f, description, tuple(actions)))

    for path in files:
        if path in expected_by_path:
            continue
        metadata = repo.get_tags(path)
        if metadata.status not in (ReadStatus.PARTIAL, ReadStatus.EMPTY):
            continue
        tags = metadata.tags
        assert tags is not None
        if _resolved_by_filename(path, tags):
            continue
        expected_by_path[path] = metadata
        reason = ctx.get_block_reason(path)
        description = (
            f'{tags.artist or "(нет исполнителя)"} — {tags.title or "(нет названия)"}'
        )
        rows.append(
            ReviewRow(path, description + (f'\n{reason}' if reason else ''), ())
        )
    if not rows:
        return

    lookup_files = {}
    for index, row in enumerate(rows):
        metadata = expected_by_path[row.path]
        tags = metadata.tags
        assert tags is not None
        term = _lookup_term(row.path, tags)
        if isinstance(term, str):
            rows[index] = ReviewRow(
                row.path,
                f'{row.description}\nПоиск iTunes пропущен: {term}.',
                row.actions,
            )
            continue
        record = ctx.registry.track(row.path)
        duration = metadata.info.duration if metadata.info else None
        lookup_files[index] = LookupFile(
            term,
            ctx.registry.physical_path(record),
            tags.artist,
            tags.title,
            metadata.status in (ReadStatus.PARTIAL, ReadStatus.EMPTY)
            and not ctx.is_path_blocked(row.path),
            round(duration * 1000) if duration else None,
        )
    lookup = LookupBatch(lookup_files) if lookup_files else None
    try:
        selected = review_cleanup(interactor, tuple(rows), lookup)
    finally:
        if lookup:
            lookup.stop()
    if not selected:
        return
    summary = '\n'.join(
        f'{index + 1}. {row.path.name} | '
        f'{dict(row.with_lookup(lookup, index).actions)[selected[index]]}'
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
        return

    for index, action in selected.items():
        path = rows[index].path
        expected = expected_by_path[path]
        latest = repo.get_tags(path)
        if latest != expected or latest.stamp != expected.stamp:
            interactor.display(f'{path.name}: файл изменился, правка пропущена')
        elif action == 't':
            rename_by_tags(path, targets[path])
        elif action == 'f':
            write_filename_tags(path, tags_from_names[path], expected)
        elif lookup:
            values = lookup.results[index].values
            artist, title = values[int(action[1:]) - 1]
            _file_executor.write_tags(
                path, artist, title, ctx, repo, interactor, expected=expected
            )


def _resolved_by_filename(path: Path, tags: AudioTags) -> bool:
    parsed = parse_artist_title(path.stem)
    if parsed is None:
        return False
    artist, title = filename_tag_defaults(parsed, tags.title)
    if not artist or not title:
        return False
    from_name = build_safe_filename(artist, title, path.suffix)
    with_tags = build_safe_filename(
        tags.artist or artist, tags.title or title, path.suffix
    )
    return from_name.casefold() == with_tags.casefold()


def review_missing_tags(
    path: Path,
    metadata: MetadataRead,
    ctx: SessionContext,
    interactor: UserInteractor,
) -> AudioTags | None:
    """Return original tags for manual input, confirmed catalog tags, or skip."""
    tags = metadata.tags
    assert tags is not None
    term = _lookup_term(path, tags)
    if isinstance(term, str):
        return tags

    choice = ask_cleanup(
        interactor,
        '  Ввод вручную [m], сверка с каталогом [s], пропустить [n]: ',
        kind='manual_catalog_mode',
        default='m',
        options=(
            ('m', 'Ввести вручную'),
            ('s', 'Сверить с каталогом'),
            ('n', 'Пропустить'),
        ),
        paths=(path,),
    )
    if choice != 's':
        return tags if choice in ('', 'm') else None

    duration = metadata.info.duration if metadata.info else None
    lookup = LookupBatch(
        {
            0: LookupFile(
                term,
                ctx.registry.physical_path(ctx.registry.track(path)),
                tags.artist,
                tags.title,
                True,
                round(duration * 1000) if duration else None,
            )
        }
    )
    row = ReviewRow(
        path, f'Предположение: {term.artist or "(нет исполнителя)"} — {term.title}', ()
    )
    try:
        selected = review_cleanup(
            interactor,
            (row,),
            lookup,
            kind='manual_catalog_review',
            title='Сверка с каталогом. Без выбора кандидата откроется ручной ввод.',
        )
    finally:
        lookup.stop()
    if 0 not in selected:
        return tags

    artist, title = lookup.results[0].values[int(selected[0][1:]) - 1]
    summary = f'  Исполнитель: {artist}\n  Название: {title}'
    confirm = ask_cleanup(
        interactor,
        f'{summary}\nЗаписать пустые теги? (y/n) [n]: ',
        kind='manual_catalog_confirm',
        default='n',
        options=(('y', 'Записать'), ('n', 'Пропустить')),
        paths=(path,),
    )
    return AudioTags(artist, title) if confirm == 'y' else None


def _lookup_term(path: Path, tags: AudioTags) -> SearchTerm | str:
    parsed = parse_artist_title(path.stem)
    artist, title = parsed or ('', '')
    if not title:
        extracted = extract_title_from_filename(path.stem)
        if extracted != path.stem:
            title = extracted
    title = _query_value(tags.title, title)
    artist = _query_value(tags.artist, artist)
    if not title:
        return 'нет пригодного названия'
    if any(
        value.startswith(('/', '\\')) or PureWindowsPath(value).drive or '://' in value
        for value in (title, artist)
    ):
        return 'данные похожи на путь'
    return SearchTerm(title, artist)


def _query_value(tag: str, filename_value: str) -> str:
    tagged = ' '.join(tag.split())
    named = ' '.join(filename_value.split())
    if not tagged or named.casefold().startswith(tagged.casefold()):
        return named
    return tagged

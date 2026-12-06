"""Группировка проблем в именах файлов и выбор варианта исправления."""

import re
from pathlib import Path

from cleanup_interaction import ask_cleanup, numbered_options
from config import INVALID_FILENAME_CHARS
from interactor import UserInteractor
from naming import qualifier_name_candidate, title_separator
from strategies import StrategyFactory


def choose_strategy_for_group(
    problem_key: str,
    examples: list[tuple[Path, str, str]],
    interactor: UserInteractor,
) -> tuple[str, dict]:
    """Запрашивает у пользователя стратегию обработки для группы файлов."""
    if problem_key == 'qualifier_slash':
        interactor.display("  Слэш внутри уточнения: заменить '/' на '_' в имени?")
        for path, _, raw_name in examples:
            proposed, _ = qualifier_name_candidate(
                raw_name.replace('/', '_'), path.stem, raw_name
            )
            interactor.display(f'  {path.name} → {proposed}{path.suffix}')
        choice = ask_cleanup(
            interactor,
            '  1 — заменить, n — пропустить [1]: ',
            kind='qualifier_slash',
            default='1',
            options=(('1', 'Заменить слэш на _'), ('n', 'Пропустить')),
            paths=tuple(path for path, _, _ in examples),
        )
        return ('replace', {'char': '_'}) if choice == '1' else ('skip', {})

    if problem_key == 'bilingual_title':
        default_strategy = 'first_title'
    elif problem_key == 'artist_name':
        default_strategy = 'remove'
    else:
        default_strategy = 'remove'

    chars_str = problem_key[6:] if problem_key.startswith('other:') else '/'

    interactor.display(
        '\n  Будет применено по умолчанию: ',
    )

    if problem_key == 'bilingual_title':
        interactor.display('оставить первое название')
    elif problem_key == 'artist_name':
        interactor.display('сохранить границы исполнителей в имени файла')
    else:
        interactor.display(f"удалить '{chars_str}'")

    interactor.display('')
    for i, (f, current_name, proposed_name) in enumerate(examples, 1):
        strategy_obj = StrategyFactory.create(default_strategy, {}, interactor, f.name)
        preview_result = strategy_obj.apply(
            proposed_name, set(INVALID_FILENAME_CHARS.findall(proposed_name))
        )
        interactor.display(f'  {i}. {current_name}')
        interactor.display(f'     {proposed_name}')
        if preview_result:
            interactor.display(
                f'     → {qualifier_name_candidate(preview_result, f.stem, proposed_name)[0]}'
            )
        else:
            interactor.display(f'     → {proposed_name}')

    interactor.display(f'\n  Как обработать все {len(examples)} файлов?')

    if problem_key == 'bilingual_title':
        interactor.display("  1. Оставить первое название (до '/') [по умолчанию]")
        interactor.display("  2. Оставить второе название (после '/')")
        interactor.display('  3. Ввести имя вручную для каждого файла')
        interactor.display('  4. Пропустить все файлы')

        choice = ask_cleanup(
            interactor,
            '  Выберите вариант [1]: ',
            kind='bilingual_title',
            default='1',
            options=numbered_options(
                (
                    'Оставить первое название',
                    'Оставить второе название',
                    'Ввести имена вручную',
                    'Пропустить все файлы',
                )
            ),
            paths=tuple(path for path, _, _ in examples),
        )

        try:
            idx = int(choice or '1')
        except ValueError:
            interactor.display_error('Некорректный вариант. Группа пропущена.')
            return ('skip', {})

        if idx == 1:
            return ('first_title', {})
        if idx == 2:
            return ('second_title', {})
        if idx == 3:
            return ('manual', {})
        return ('skip', {})

    if problem_key == 'artist_name':
        interactor.display('  1. Использовать предложенное имя [по умолчанию]')
        interactor.display('  2. Ввести имя вручную для каждого файла')
        interactor.display('  3. Пропустить все файлы')

        choice = ask_cleanup(
            interactor,
            '  Выберите вариант [1]: ',
            kind='artist_filename',
            default='1',
            options=numbered_options(
                (
                    'Использовать предложенное имя',
                    'Ввести имена вручную',
                    'Пропустить все файлы',
                )
            ),
            paths=tuple(path for path, _, _ in examples),
        )

        try:
            idx = int(choice or '1')
        except ValueError:
            interactor.display_error('Некорректный вариант. Группа пропущена.')
            return ('skip', {})

        if idx == 1:
            return ('remove', {})
        if idx == 2:
            return ('manual', {})
        return ('skip', {})

    interactor.display(f"  1. Удалить символы '{chars_str}' [по умолчанию]")
    interactor.display(f"  2. Заменить '{chars_str}' на '-'")
    interactor.display('  3. Ввести имя вручную для каждого файла')
    interactor.display('  4. Пропустить все файлы')

    choice = ask_cleanup(
        interactor,
        '  Выберите вариант [1]: ',
        kind='invalid_filename_group',
        default='1',
        options=numbered_options(
            (
                f"Удалить '{chars_str}'",
                f"Заменить '{chars_str}' на '-'",
                'Ввести имена вручную',
                'Пропустить все файлы',
            )
        ),
        paths=tuple(path for path, _, _ in examples),
    )

    try:
        idx = int(choice or '1')
    except ValueError:
        interactor.display_error('Некорректный вариант. Группа пропущена.')
        return ('skip', {})

    if idx == 1:
        return ('remove', {})
    if idx == 2:
        return ('replace', {'char': '-'})
    if idx == 3:
        return ('manual', {})
    return ('skip', {})


def already_sanitized(raw_name: str, source_stem: str, problem_key: str) -> bool:
    cleaned = (
        raw_name.replace('/', '_')
        if problem_key == 'qualifier_slash'
        else INVALID_FILENAME_CHARS.sub('', raw_name)
    )
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return qualifier_name_candidate(cleaned, source_stem, raw_name)[0] == source_stem


def invalid_name_group(artist: str, title: str, invalid_chars: set[str]) -> str:
    if '/' in artist:
        return 'artist_name'
    if '/' in invalid_chars:
        if title_separator(title) is not None:
            return 'bilingual_title'
        if invalid_chars == {'/'}:
            return 'qualifier_slash'
    return 'other:' + ''.join(sorted(invalid_chars))

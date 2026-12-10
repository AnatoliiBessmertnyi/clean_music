"""Structured interaction and cooperative cancellation for cleanup."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Literal

from catalog_lookup import LookupBatch
from interactor import UserInteractor
from report_events import Operation, log_operation


class CleanupCancelledError(Exception):
    """Raised at a safe stopping point."""


@dataclass(frozen=True)
class ReviewRow:
    path: Path
    description: str
    actions: tuple[tuple[str, str], ...]

    def with_lookup(self, lookup: LookupBatch | None, index: int) -> 'ReviewRow':
        result = lookup.results.get(index) if lookup else None
        if result is None:
            return self
        actions = tuple(
            (f'c{number}', f'Заполнить пустые теги: {artist} — {title}')
            for number, (artist, title) in enumerate(result.values, 1)
        )
        return ReviewRow(
            self.path, self.description + '\n' + result.message, self.actions + actions
        )


@dataclass(frozen=True)
class Question:
    """Options carry (ID, label) pairs; batch answers list excluded IDs."""

    kind: str
    message: str
    default: str
    options: tuple[tuple[str, str], ...]
    paths: tuple[Path, ...]
    input_kind: Literal['choice', 'exclude', 'text', 'review']
    rows: tuple[ReviewRow, ...] = ()
    lookup: LookupBatch | None = None


@dataclass(frozen=True)
class Answer:
    """Option ID, entered text, or the IDs to exclude from a batch."""

    value: str | tuple[str, ...]


@dataclass(frozen=True)
class StageEvent:
    phase: str
    state: Literal['started', 'completed', 'failed', 'cancelled']
    name: str
    index: int | None = None
    total: int | None = None


type QuestionHandler = Callable[[Question, Event], Answer | None]
type EventHandler = Callable[[StageEvent | Operation], None]


def numbered_options(labels: Iterable[str]) -> tuple[tuple[str, str], ...]:
    return tuple((str(index), label) for index, label in enumerate(labels, 1))


class CleanupInteractor:
    def __init__(
        self, ui: UserInteractor, cancellation: Event, ask: QuestionHandler | None
    ) -> None:
        self.ui = ui
        self.cancellation = cancellation
        self.ask = ask

    def check_cancelled(self) -> None:
        if self.cancellation.is_set():
            raise CleanupCancelledError

    def prompt(self, message: str, default: str = '') -> str:
        return self.ui.prompt(message, default=default)

    def display(self, message: str) -> None:
        self.ui.display(message)

    def display_error(self, message: str) -> None:
        self.ui.display_error(message)


def has_question_handler(interactor: UserInteractor) -> bool:
    return isinstance(interactor, CleanupInteractor) and interactor.ask is not None


def ask_cleanup(
    interactor: UserInteractor,
    message: str,
    *,
    kind: str,
    default: str = '',
    options: tuple[tuple[str, str], ...] = (),
    paths: tuple[Path, ...] = (),
    input_kind: Literal['choice', 'exclude', 'text'] = 'choice',
    cli_default: str | None = None,
    description: str | None = None,
) -> str:
    answer_text: str
    if isinstance(interactor, CleanupInteractor):
        interactor.check_cancelled()
    if isinstance(interactor, CleanupInteractor) and interactor.ask is not None:
        question = Question(
            kind, description or message, default, options, paths, input_kind
        )
        answer = interactor.ask(question, interactor.cancellation)
        if answer is None:
            interactor.cancellation.set()
            raise CleanupCancelledError
        interactor.check_cancelled()
        value = answer.value
        if isinstance(value, tuple):
            if input_kind != 'exclude':
                raise ValueError('Multiple answers require a batch question')
            if len(paths) == len(options):
                for path, (identifier, _) in zip(paths, options, strict=True):
                    if identifier in value:
                        log_operation(
                            'selection', path, 'пропуск', 'исключён в диалоге'
                        )
            value = ' '.join(value)
        answer_text = value.strip() or default
    else:
        answer_text = interactor.prompt(
            message, default=default if cli_default is None else cli_default
        )
        if isinstance(interactor, CleanupInteractor):
            interactor.check_cancelled()
    answer_text = answer_text.strip()
    return answer_text if input_kind == 'text' else answer_text.lower()


def review_cleanup(
    interactor: UserInteractor,
    rows: tuple[ReviewRow, ...],
    lookup: LookupBatch | None = None,
    *,
    kind: str = 'mismatch_review',
    title: str | None = None,
) -> dict[int, str]:
    """Return accepted actions from a structured review or choices from the CLI."""
    selected: dict[int, str] = {}
    if isinstance(interactor, CleanupInteractor) and interactor.ask is not None:
        interactor.check_cancelled()
        answer = interactor.ask(
            Question(
                kind, title or 'Спорные случаи', '', (), (), 'review', rows, lookup
            ),
            interactor.cancellation,
        )
        if answer is None:
            interactor.cancellation.set()
            raise CleanupCancelledError
        interactor.check_cancelled()
        if isinstance(answer.value, tuple) and len(answer.value) == len(rows):
            return {
                index: action
                for index, (row, action) in enumerate(
                    zip(rows, answer.value, strict=True)
                )
                if action in dict(row.with_lookup(lookup, index).actions)
            }
        return selected

    if title:
        interactor.display(title)
    for index, row in enumerate(rows, 1):
        interactor.display(f'{index}. {row.path.name} | {row.description}')
        for action, label in row.actions:
            interactor.display(f'   {action}: {label}')
    if lookup:
        indices = ', '.join(str(index + 1) for index in lookup.files)
        interactor.display(f'iTunes: поиск доступен для строк {indices}.')
        interactor.display(
            's 1 4 — искать выбранные строки, s all — все доступные, r — результаты, x — остановить поиск.'
        )
    while True:
        if lookup:
            _display_lookup(interactor, rows, lookup)
        command = ask_cleanup(
            interactor,
            'Номер и действие (например 2 t), n — снять выбор строки, '
            'Enter — к подтверждению, q — пропустить все: ',
            kind=kind,
        )
        if not command:
            return selected
        if command == 'q':
            return {}
        if lookup and (command == 'r' or command == 'x' or command.startswith('s ')):
            if command == 'x':
                lookup.stop()
            elif command.startswith('s '):
                requested = command.split()[1:]
                indices_to_search = (
                    tuple(lookup.files)
                    if requested == ['all']
                    else tuple(
                        int(number) - 1
                        for number in requested
                        if number.isascii()
                        and number.isdecimal()
                        and len(number) <= len(str(len(rows)))
                    )
                )
                count = lookup.planned_requests(indices_to_search)
                if lookup.start(indices_to_search):
                    interactor.display(f'iTunes: внешних запросов в очереди — {count}.')
                else:
                    interactor.display(
                        'Поиск уже выполняется или нет новых строк для поиска.'
                    )
            continue
        number, _, action = command.partition(' ')
        if (
            number.isascii()
            and number.isdecimal()
            and len(number) <= len(str(len(rows)))
        ):
            index = int(number) - 1
            if 0 <= index < len(rows):
                action = action.strip()
                if action == 'n':
                    selected.pop(index, None)
                    interactor.display(f'{number}. Пропуск')
                    continue
                actions = dict(rows[index].with_lookup(lookup, index).actions)
                if action in actions:
                    selected[index] = action
                    interactor.display(f'{number}. {actions[action]}')
                    continue
        interactor.display_error('Выберите номер строки и доступное действие.')


def _display_lookup(
    interactor: UserInteractor, rows: tuple[ReviewRow, ...], lookup: LookupBatch
) -> None:
    for index in lookup.poll():
        if index not in lookup.results:
            continue
        row = rows[index].with_lookup(lookup, index)
        interactor.display(
            f'{index + 1}. {row.path.name} | {lookup.results[index].message}'
        )
        for action, label in row.actions:
            if action.startswith('c'):
                interactor.display(f'   {action}: {label}')

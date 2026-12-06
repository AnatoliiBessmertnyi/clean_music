"""Structured interaction and cooperative cancellation for cleanup."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Literal

from interactor import UserInteractor
from report_events import Operation, log_operation


class CleanupCancelledError(Exception):
    """Raised at a safe stopping point."""


@dataclass(frozen=True)
class ReviewRow:
    path: Path
    description: str
    actions: tuple[tuple[str, str], ...]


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
    interactor: UserInteractor, rows: tuple[ReviewRow, ...]
) -> dict[int, str]:
    selected: dict[int, str] = {}
    if isinstance(interactor, CleanupInteractor) and interactor.ask is not None:
        interactor.check_cancelled()
        answer = interactor.ask(
            Question('mismatch_review', 'Спорные случаи', '', (), (), 'review', rows),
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
                if action in dict(row.actions)
            }
        return selected

    for index, row in enumerate(rows, 1):
        interactor.display(f'{index}. {row.path.name} | {row.description}')
        for action, label in row.actions:
            interactor.display(f'   {action}: {label}')
    while True:
        command = ask_cleanup(
            interactor,
            'Номер и действие (например 2 t), n — снять выбор строки, '
            'Enter — к подтверждению, q — пропустить все: ',
            kind='mismatch_review',
        )
        if not command:
            return selected
        if command == 'q':
            return {}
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
                if action in dict(rows[index].actions):
                    selected[index] = action
                    interactor.display(f'{number}. {dict(rows[index].actions)[action]}')
                    continue
        interactor.display_error('Выберите номер строки и доступное действие.')

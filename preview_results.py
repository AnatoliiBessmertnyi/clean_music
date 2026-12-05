"""Per-file results of a cleanup preview."""

import os
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from report_events import Operation
from run_report import FileChange


@dataclass(frozen=True)
class PreviewRow:
    path: Path
    name: str
    artist_before: str | None
    title_before: str | None
    artist: str | None
    title: str | None
    proposed: bool
    conflict: bool
    skipped: bool
    notes: tuple[str, ...]

    @property
    def status(self) -> str:
        labels = []
        if self.proposed:
            labels.append('Предложено')
        if self.conflict:
            labels.append('Конфликт')
        if self.skipped:
            labels.append('Пропуск')
        return ' · '.join(labels) or 'Без изменений'


def preview_rows(
    changes: Iterable[FileChange], operations: Iterable[Operation]
) -> list[PreviewRow]:
    by_path: dict[str, list[Operation]] = defaultdict(list)
    for operation in operations:
        for original in operation.originals or (operation.path,):
            by_path[os.path.normcase(original)].append(operation)

    rows = []
    for change in changes:
        path = Path(change.path)
        before = change.before
        tags = before.tags if before else None
        artist_before, title_before = (
            (tags.artist, tags.title) if tags else (None, None)
        )
        artist, title, name = artist_before, title_before, path.name
        notes = list(before.errors) if before else []
        if change.after is not None:
            notes.extend(change.after.errors)
        proposed = conflict = False
        skipped = bool(notes) or before is None
        if change.status not in ('не изменён', 'ошибка проверки'):
            skipped = True
            notes.append(f'Сверка: {change.status}')
        for operation in by_path[os.path.normcase(change.path)]:
            if operation.result == 'ПРЕДЛОЖЕНИЕ':
                proposed = True
                if operation.kind == 'rename' and operation.target:
                    name = Path(operation.target).name
                elif operation.kind == 'tags':
                    artist, title = operation.artist, operation.title
                elif operation.kind == 'duplicate_delete':
                    name = 'Предложено удаление точной копии'
            elif operation.result == 'конфликт':
                conflict = True
            elif operation.result in (
                'отказ',
                'блокировка',
                'пропуск',
                'неопределённость',
            ):
                skipped = True
            else:
                continue
            notes.append(
                f'{operation.stage}: {operation.reason}'
                if operation.stage
                else operation.reason
            )
        rows.append(
            PreviewRow(
                path,
                name,
                artist_before,
                title_before,
                artist,
                title,
                proposed,
                conflict,
                skipped and not conflict,
                tuple(dict.fromkeys(notes)),
            )
        )
    return rows

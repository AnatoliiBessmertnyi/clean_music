"""Regression coverage for grouping preview operations by the original file."""

from pathlib import Path

from preview_results import preview_rows
from report_events import Operation
from run_report import FileChange, FileSnapshot
from tag_repository import AudioTags


def test_preview_keeps_one_row_for_multiple_proposals(tmp_path: Path) -> None:
    original = str(tmp_path / 'Artist – Long track name.mp3')
    proposed = str(tmp_path / 'Artist - Long track name.mp3')
    excluded = str(tmp_path / 'Excluded.mp3')
    unchanged = str(tmp_path / 'Unchanged.mp3')

    first, second, third = preview_rows(
        [
            FileChange(
                'не изменён', FileSnapshot(original, tags=AudioTags('artist', 'Track'))
            ),
            FileChange('не изменён', FileSnapshot(excluded)),
            FileChange('не изменён', FileSnapshot(unchanged)),
        ],
        [
            Operation('rename', original, 'ПРЕДЛОЖЕНИЕ', 'план', True, target=proposed),
            Operation(
                'tags',
                proposed,
                'ПРЕДЛОЖЕНИЕ',
                'план',
                True,
                artist='Artist',
                title='Track',
                originals=(original,),
            ),
            Operation(
                'rename',
                proposed,
                'конфликт',
                'цель занята',
                True,
                originals=(original,),
            ),
            Operation('selection', excluded, 'пропуск', 'исключён в диалоге'),
        ],
    )

    assert sum(row.proposed for row in (first, second, third)) == 1
    assert first.path.name == Path(original).name
    assert first.name == Path(proposed).name
    assert (first.artist_before, first.artist) == ('artist', 'Artist')
    assert first.conflict and 'цель занята' in first.notes
    assert second.skipped and second.notes == ('исключён в диалоге',)
    assert third.status == 'Без изменений'

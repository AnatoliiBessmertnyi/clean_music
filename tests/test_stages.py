"""Проверки сохранности файлов и тегов в этапах конвейера."""

import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock

import pytest

import stages
from catalog_lookup import SearchCandidate
from cleanup_interaction import Answer, CleanupInteractor, Question
from context import SessionContext
from file_operations import FileExecutor
from file_state import FileRecord, OperationStatus
from interactor import ConsoleInteractor, UserInteractor
from pipeline import AudioProcessingPipeline
from pipeline_utils import simulate_rename
from recovery_store import RecoveryStore
from tag_repository import AudioTags, MetadataRead, ReadStatus, TagRepository
from tests.test_pipeline_utils import Interactor, MemoryRepository, admit, windows
from tests.test_tag_publication import synthetic_audio
from tests.test_tag_repository import write_mp3


@pytest.fixture(autouse=True)
def memory_tag_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    original = FileExecutor._publish_tag_change

    def publish(
        path: Path,
        record: FileRecord,
        artist: str | None,
        title: str | None,
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
        expected: MetadataRead,
    ) -> tuple[OperationStatus, str]:
        if isinstance(repo, MemoryRepository):
            return repo._write_to_disk(path, artist, title)
        return original(path, record, artist, title, ctx, repo, interactor, expected)

    monkeypatch.setattr(FileExecutor, '_publish_tag_change', staticmethod(publish))


@pytest.fixture
def model_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменяет проверку NTFS в WSL для тестов с dry-run и кэшем в памяти."""
    if os.name != 'nt':
        guard = Mock(return_value=True)
        monkeypatch.setattr('file_operations.modification_allowed', guard)
        monkeypatch.setattr('pipeline_utils.modification_allowed', guard)


@windows
@pytest.mark.parametrize('deep', [False, True])
def test_junk_tag_choice_is_bound_to_the_values_shown(
    tmp_path: Path, deep: bool
) -> None:
    source = write_mp3(tmp_path / 'Track.mp3', artist='Artist', title='Song (vksaver)')

    class ExternalEdit(Interactor):
        edited: bytes

        def prompt(self, message: str, default: str = '') -> str:
            write_mp3(source, artist='Artist', title='External title')
            self.edited = source.read_bytes()
            return ''

    ui, repo = ExternalEdit(), TagRepository()
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store, deep=deep)
    admit(ctx, source)
    with store.session():
        stages.JunkCleaningStage().execute([source], ctx, repo, ui)
        assert not store.records()
    assert source.read_bytes() == ui.edited
    assert ctx.get_stat('tags_written') == 0
    assert any('изменились после выбора' in message for message in ui.messages)


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize(
    ('source_title', 'title'),
    [
        ('Песня (Live)', 'Песня (Live)'),
        ('Песня (Ирина Remix)', 'Песня (Ирина Remix)'),
        ('Песня (Acoustic)', 'Песня (Acoustic)'),
        ('Песня (Instrumental)', 'Песня (Instrumental)'),
        ('Песня [2024 Remaster]', 'Песня [2024 Remaster]'),
        ('Песня (Radio Edit)', 'Песня (Radio Edit)'),
        ('Песня (Album Version)', 'Песня (Album Version)'),
        ('Песня (Архивная запись)', 'Песня (Архивная запись)'),
        ('Песня (Live) [Ирина Remix]', 'Песня (Live) [Ирина Remix]'),
        ('Песня (Live) (vksaver)', 'Песня (Live)'),
        ('Песня (Live [vksaver])', 'Песня (Live)'),
        ('Песня (Live) (ft. Ирина)', 'Песня (Live) (feat. Ирина)'),
        ('Песня feat. Ирина (Live)', 'Песня feat. Ирина (Live)'),
        ('Песня (Концерт feat. Ирина)', 'Песня (Концерт feat. Ирина)'),
    ],
)
def test_tag_writing_preserves_annotations(
    tmp_path: Path, source_title: str, title: str
) -> None:
    source = tmp_path / f'Исполнитель - {source_title}.mp3'
    source.touch()
    ctx, repo, ui = SessionContext(True, False), MemoryRepository(), Interactor('y')
    admit(ctx, source)
    [current] = stages.TagWritingStage().execute([source], ctx, repo, ui)
    assert repo.get_tags(current).complete_tags == AudioTags('Исполнитель', title)


@pytest.mark.parametrize('denied', [False, True])
def test_tag_writing_skips_unreadable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    source = tmp_path / 'Filename Artist - Filename Title.mp3'
    source.write_bytes(b'corrupt')
    if denied:
        monkeypatch.setattr(
            'tag_repository.MP3', Mock(side_effect=PermissionError('denied'))
        )
    repo = TagRepository()
    write = Mock()
    monkeypatch.setattr(repo, 'apply_tags', write)
    ui = Interactor()
    ctx = SessionContext(False, False)
    assert stages.TagWritingStage().execute([source], ctx, repo, ui) == [source]
    assert not write.called and not ui.prompts
    assert source.read_bytes() == b'corrupt'


@pytest.mark.parametrize('dry_run', [False, True])
@pytest.mark.parametrize(
    'tagged_title', ['Song', 'Song (feat. Other)', 'So (feat. Guest)']
)
def test_deep_tag_writing_skips_tags_when_rename_would_truncate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool, tagged_title: str
) -> None:
    source = write_mp3(tmp_path / 'Artist feat. Guest - Song.mp3', title=tagged_title)
    before = source.read_bytes()
    repo = TagRepository()
    write_tags = Mock()
    monkeypatch.setattr(stages._file_executor, 'write_tags', write_tags)

    for _ in range(2):
        ctx, ui = SessionContext(dry_run, False, deep=True), Interactor()
        admit(ctx, source)
        assert stages.TagWritingStage().execute([source], ctx, repo, ui) == [source]
        assert ctx.get_stat('tags_written') == 0
        assert any('потеря окончания исполнителя' in msg for msg in ui.messages)

    write_tags.assert_not_called()
    assert tuple(tmp_path.iterdir()) == (source,)
    assert source.read_bytes() == before
    assert repo.read_tags_uncached(source).tags == AudioTags('', tagged_title)


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize('dry_run', [True, pytest.param(False, marks=windows)])
def test_deep_tag_writing_moves_feat_to_title(tmp_path: Path, dry_run: bool) -> None:
    source = tmp_path / 'Artist feat. Guest - Song.mp3'
    if dry_run:
        write_mp3(source)
    else:
        synthetic_audio(source, artist='', title='')
    before = source.read_bytes()
    repo = TagRepository()
    stage = stages.TagWritingStage()
    ctx = SessionContext(dry_run, False, deep=True)
    admit(ctx, source)
    with ExitStack() as stack:
        if not dry_run:
            ctx.recovery = RecoveryStore(tmp_path)
            stack.enter_context(ctx.recovery.session())
        assert stage.execute([source], ctx, repo, Interactor('n')) == [source]
        assert source.read_bytes() == before
        ui = Interactor()
        [result] = stage.execute([source], ctx, repo, ui)

    assert result.name == 'Artist - Song (feat. Guest).mp3'
    assert any('Записать теги?' in message for message in ui.messages)
    expected = AudioTags('Artist', 'Song (feat. Guest)')
    assert repo.get_tags(result).tags == expected
    if dry_run:
        assert not result.exists()
        assert source.read_bytes() == before
        assert repo.read_tags_uncached(source).tags == AudioTags('', '')
    else:
        assert not source.exists()
        assert repo.read_tags_uncached(result).tags == expected


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize('dry_run', [True, pytest.param(False, marks=windows)])
@pytest.mark.parametrize(
    ('artist', 'title', 'expected'),
    [
        ('AC/DC', '', AudioTags('AC/DC', 'Filename Title')),
        ('', 'Original / Title', AudioTags('Filename Artist', 'Original / Title')),
    ],
)
def test_tag_writing_fills_only_missing_field(
    tmp_path: Path, dry_run: bool, artist: str, title: str, expected: AudioTags
) -> None:
    source = tmp_path / 'Filename Artist - Filename Title.mp3'
    if dry_run:
        write_mp3(source, artist=artist, title=title)
    else:
        synthetic_audio(source, artist=artist, title=title)
    repo = TagRepository()
    before = source.read_bytes()
    ctx = SessionContext(dry_run, False)
    admit(ctx, source)
    with ExitStack() as stack:
        if not dry_run:
            ctx.recovery = RecoveryStore(tmp_path)
            stack.enter_context(ctx.recovery.session())
        [result] = stages.TagWritingStage().execute([source], ctx, repo, Interactor())
    assert repo.get_tags(result).tags == expected
    if dry_run:
        assert not result.exists() and source.read_bytes() == before
        assert repo.read_tags_uncached(source).tags == AudioTags(artist, title)
    else:
        assert repo.read_tags_uncached(result).tags == expected


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize('dry_run', [True, pytest.param(False, marks=windows)])
@pytest.mark.parametrize(
    ('artist', 'file_artist'),
    [('AC/DC', 'ACDC'), ('Исполнитель/Группа', 'Исполнитель, Группа')],
)
def test_tag_renaming_preserves_metadata_on_second_pass(
    tmp_path: Path, dry_run: bool, artist: str, file_artist: str
) -> None:
    source = tmp_path / 'Песня.mp3'
    source.touch()
    ctx, repo, ui = SessionContext(dry_run, False), MemoryRepository(), Interactor()
    assert repo.update_tags(
        source, f'{artist} featuring Ирина', 'Песня (Live) [A/B Remix]'
    )
    repo.writes.clear()
    expected = AudioTags(artist, 'Песня (Live) [A/B Remix] (feat. Ирина)')
    target = tmp_path / f'{file_artist} - Песня (Live) [AB Remix] (feat. Ирина).mp3'
    admit(ctx, source)
    stage = stages.TagRenamingStage()

    assert stage.execute([source], ctx, repo, ui) == [target]
    assert repo.get_tags(target).complete_tags == expected
    assert stage.execute([target], ctx, repo, ui) == [target]
    assert repo.get_tags(target).complete_tags == expected
    assert source.exists() == dry_run
    assert target.exists() != dry_run
    assert len(repo.writes) == int(not dry_run)


@pytest.mark.usefixtures('model_platform_guard')
def test_manual_artist_keeps_case_through_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / 'Song.mp3'
    source.touch()
    ctx, repo = SessionContext(True, False), MemoryRepository()
    admit(ctx, source)
    ctx.missing_files = [source]
    monkeypatch.setattr(stages, 'modification_allowed', Mock(return_value=True))
    monkeypatch.setattr('builtins.input', Mock(side_effect=['Y', 'McCartney', 'Song']))

    [current] = stages.ManualInputStage().execute(
        [source], ctx, repo, ConsoleInteractor()
    )

    assert current.name == 'McCartney - Song.mp3'
    assert repo.get_tags(current).tags == AudioTags('McCartney', 'Song')


@windows
@pytest.mark.parametrize(
    ('stem', 'existing', 'answers', 'expected'),
    [
        (
            'Artist feat. Guest - Track',
            AudioTags('', ''),
            ['n', '', 'm', 'Artist'],
            AudioTags('Artist', 'Track (feat. Guest)'),
        ),
        (
            'Unstructured filename',
            AudioTags('', ''),
            ['', 'Artist', 'Manual Title'],
            AudioTags('Artist', 'Manual Title'),
        ),
        ('Unstructured filename', AudioTags('', ''), ['', 'Artist', ' '], None),
        (
            'Unstructured filename',
            AudioTags('Tagged Artist', ''),
            ['', 'Manual Title'],
            AudioTags('Tagged Artist', 'Manual Title'),
        ),
        (
            'Unstructured filename',
            AudioTags('', 'Tagged Title'),
            ['', 'm', 'Artist'],
            AudioTags('Artist', 'Tagged Title'),
        ),
    ],
)
def test_deep_manual_input_writes_only_missing_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stem: str,
    existing: AudioTags,
    answers: list[str],
    expected: AudioTags | None,
) -> None:
    lookup = Mock()
    monkeypatch.setattr('deep_review.LookupBatch', lookup)
    source = tmp_path / f'{stem}.mp3'
    synthetic_audio(source, artist=existing.artist, title=existing.title)
    original = source.read_bytes()
    repo, ui = TagRepository(), Interactor()
    prompt = Mock(side_effect=answers)
    monkeypatch.setattr(ui, 'prompt', prompt)
    store = RecoveryStore(tmp_path)
    ctx = SessionContext(False, False, target_dir=tmp_path, recovery=store, deep=True)
    admit(ctx, source)
    pipeline = AudioProcessingPipeline(
        [stages.TagWritingStage(), stages.ManualInputStage()]
    )

    with store.session():
        [current] = pipeline.run([source], ctx, repo, ui)

    assert prompt.call_count == len(answers)
    lookup.assert_not_called()
    if stem == 'Artist feat. Guest - Track':
        assert any('Записать теги?' in message for message in ui.messages)
        assert '  Название из имени: Track (feat. Guest)' in ui.messages
    assert repo.read_tags_uncached(current).tags == (expected or existing)
    assert ctx.get_stat('manual_input') == int(expected is not None)
    if expected is None:
        assert current == source
        assert source.read_bytes() == original


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize(
    ('scenario', 'dry_run'),
    [
        ('single', True),
        pytest.param('single', False, marks=windows),
        ('multiple', True),
        ('decline', True),
        pytest.param('decline', False, marks=windows),
        ('empty', True),
        ('offline', True),
    ],
)
def test_final_deep_catalog_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, dry_run: bool
) -> None:
    from time import monotonic, sleep

    import deep_review
    from catalog_lookup import LookupBatch, SearchTerm

    if os.name != 'nt':
        monkeypatch.setattr(stages, 'modification_allowed', Mock(return_value=True))
    path = tmp_path / 'Artist - Typpo.mp3'
    existing = AudioTags('Artist', '') if scenario == 'multiple' else AudioTags('', '')
    if dry_run:
        write_mp3(path, artist=existing.artist)
    else:
        synthetic_audio(path, artist=existing.artist, title='')
    before = path.read_bytes()
    ctx = SessionContext(dry_run, False, deep=True, target_dir=tmp_path)
    repo, ui = TagRepository(), Interactor()
    admit(ctx, path)
    candidates: tuple[SearchCandidate, ...] = (
        SearchCandidate('Artist', 'Correct Title', 'Album', None, ''),
    )
    if scenario == 'multiple':
        candidates += (
            SearchCandidate('ARTIST', 'Alternate Title', 'Other album', None, ''),
            SearchCandidate('Other Artist', 'Another Title', 'Album', None, ''),
        )
    fetch = Mock(
        return_value=() if scenario == 'empty' else candidates,
        side_effect=OSError('offline') if scenario == 'offline' else None,
    )
    monkeypatch.setattr(
        deep_review, 'LookupBatch', lambda files: LookupBatch(files, fetch=fetch)
    )

    def ask(question: Question, _stop: Event) -> Answer:
        assert repo.read_tags_uncached(path).tags == existing
        if question.kind == 'batch_selection':
            return Answer('')
        if question.kind == 'manual_catalog_mode':
            fetch.assert_not_called()
            return Answer('s')
        if question.kind == 'manual_catalog_review':
            fetch.assert_not_called()
            assert question.rows[0].description == 'Предположение: Artist — Typpo'
            lookup = question.lookup
            assert lookup is not None
            assert lookup.start((0,))
            deadline = monotonic() + 2
            while lookup.pending and monotonic() < deadline:
                lookup.poll()
                sleep(0.005)
            result = lookup.results[0]
            if scenario in ('empty', 'offline'):
                assert result.message == (
                    'Совпадений нет'
                    if scenario == 'empty'
                    else 'Каталог недоступен или вернул ошибку'
                )
                assert not result.values
                return Answer(('n',))
            if scenario == 'multiple':
                assert 'Other Artist — Another Title' in result.message
                assert result.values == (
                    ('Artist', 'Correct Title'),
                    ('Artist', 'Alternate Title'),
                )
                return Answer(('c2',))
            assert result.values == (('Artist', 'Correct Title'),)
            return Answer(('c1',))
        if question.kind == 'artist':
            assert scenario in ('empty', 'offline')
            return Answer('Manual Artist')
        assert question.kind == 'manual_catalog_confirm'
        assert ('Alternate Title' if scenario == 'multiple' else 'Correct Title') in (
            question.message
        )
        return Answer('' if scenario == 'decline' else 'y')

    with ExitStack() as stack:
        if not dry_run:
            ctx.recovery = RecoveryStore(tmp_path)
            stack.enter_context(ctx.recovery.session())
        [current] = stages.ManualInputStage().execute(
            [path], ctx, repo, CleanupInteractor(ui, Event(), ask)
        )

    fetch.assert_called_once()
    assert fetch.call_args.args[0] == SearchTerm('Typpo', 'Artist')
    expected = {
        'single': AudioTags('Artist', 'Correct Title'),
        'multiple': AudioTags('Artist', 'Alternate Title'),
        'decline': existing,
        'empty': AudioTags('Manual Artist', 'Typpo'),
        'offline': AudioTags('Manual Artist', 'Typpo'),
    }[scenario]
    assert repo.get_tags(current).tags == expected
    if dry_run or scenario == 'decline':
        assert path.read_bytes() == before
    else:
        assert not path.exists()
        assert repo.read_tags_uncached(current).tags == expected


def test_manual_input_skips_metadata_read_error(tmp_path: Path) -> None:
    source = tmp_path / 'Unreadable.mp3'
    source.write_bytes(b'corrupt')
    ui = Interactor()
    ctx = SessionContext(False, False)
    assert stages.ManualInputStage().execute([source], ctx, TagRepository(), ui) == [
        source
    ]
    assert not ui.prompts
    assert not ctx.missing_files
    assert any('обработка тегов пропущена' in message for message in ui.messages)


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize('existing_artist', ['', 'In Flame'])
def test_partial_tags_keep_complete_artist_in_modeled_name(
    tmp_path: Path, existing_artist: str
) -> None:
    path = write_mp3(tmp_path / 'In Flames - Drained.mp3', artist=existing_artist)
    ctx, repo, ui = SessionContext(True, False), TagRepository(), Interactor('y')
    admit(ctx, path)
    assert stages.TagWritingStage().execute([path], ctx, repo, ui) == [path]
    assert repo.get_tags(path).tags == AudioTags(
        existing_artist or 'In Flames', 'Drained'
    )
    assert any('потеря окончания' in msg for msg in ui.messages) == bool(
        existing_artist
    )


@pytest.mark.parametrize('answer', ['N', 'ошибка'])
def test_invalid_filename_group_skip_never_calls_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    files = [tmp_path / 'First.mp3', tmp_path / 'Second.mp3']
    ctx, repo, ui = SessionContext(False, False), MemoryRepository(), Interactor(answer)
    for source in files:
        source.touch()
        repo.simulate_update_tags(source, 'AC/DC', source.stem)
    rename = Mock()
    monkeypatch.setattr(stages._file_executor, 'rename', rename)

    assert stages.TagRenamingStage().execute(files, ctx, repo, ui) == files
    assert len(ui.prompts) == 1
    rename.assert_not_called()


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize('dry_run', [True, pytest.param(False, marks=windows)])
def test_mismatch_write_retains_artist_sanitized_in_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    source = tmp_path / 'ACDC - Correct title.mp3'
    source.touch()
    ctx, repo, ui = SessionContext(dry_run, False), MemoryRepository(), Interactor()
    repo.simulate_update_tags(source, 'AC/DC', 'Old title')
    monkeypatch.setattr(ui, 'prompt', Mock(side_effect=['1', 'f']))

    admit(ctx, source)
    stage = stages.TagRenamingStage()
    assert stage.execute([source], ctx, repo, ui) == [source]
    assert repo.get_tags(source).complete_tags == AudioTags('AC/DC', 'Correct title')


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize('confirm', [False, True])
def test_deep_reviews_disagreements_before_applying(
    tmp_path: Path, confirm: bool
) -> None:
    ctx = SessionContext(dry_run=True, debug=False, deep=True)
    repo, ui = MemoryRepository(), Interactor()
    files = [
        tmp_path / 'Actual - Song.mp3',
        tmp_path / 'Example - Full title.mp3',
        tmp_path / 'Credits - Other song.mp3',
    ]
    for path, tag in zip(
        files,
        [('Different', 'Song'), ('Example', 'Full'), ('Credits', 'New title')],
        strict=True,
    ):
        path.write_bytes(b'synthetic')
        repo.simulate_update_tags(path, *tag)
        admit(ctx, path)

    questions = []

    def ask(question: Question, _stop: Event) -> Answer:
        questions.append(question.kind)
        assert ctx.present_paths(ctx.file_ids(files)) == files
        assert question.kind == 'mismatch_review'
        assert [row.path for row in question.rows] == files
        assert [action for action, _ in question.rows[1].actions] == ['e']
        assert 'потеря окончания' in question.rows[1].description
        assert (
            'Actual - Song.mp3 → Different - Song.mp3'
            in dict(question.rows[0].actions)['t']
        )
        if confirm:
            files[2].write_bytes(b'external change')
        return Answer(('t', 't', 't') if confirm else ('n', 'n', 'n'))

    result = stages.TagRenamingStage().execute(
        files, ctx, repo, CleanupInteractor(ui, Event(), ask)
    )
    assert questions == ['mismatch_review']
    expected = [tmp_path / 'Different - Song.mp3', *files[1:]] if confirm else files
    assert result == expected
    assert all(path.exists() for path in files)


@pytest.mark.usefixtures('model_platform_guard')
def test_deep_cli_still_confirms_rename_and_truncated_tag_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    renamed = write_mp3(
        tmp_path / 'Actual - Song.mp3', artist='Different', title='Song'
    )
    repaired = write_mp3(
        tmp_path / 'Example - Full title.mp3', artist='Example', title='Full'
    )
    files = [renamed, repaired]
    ctx = SessionContext(True, False, deep=True, target_dir=tmp_path)
    repo, ui = TagRepository(), Interactor()
    for path in files:
        admit(ctx, path)
    answers = Mock(side_effect=['1 t', '2 e', '', 'n', 'y'])
    monkeypatch.setattr(ui, 'prompt', answers)

    assert stages.TagRenamingStage().execute(files, ctx, repo, ui) == files
    assert answers.call_count == 5
    summary, repair = (call.args[0] for call in answers.call_args_list[-2:])
    assert 'Применить выбранные правки?' in summary and renamed.name in summary
    assert repaired.name in repair and "title: 'Full' → 'Full title'" in repair
    assert repo.get_tags(repaired).tags == AudioTags('Example', 'Full title')


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize(
    ('scenario', 'dry_run'),
    [
        ('artist', True),
        ('title', True),
        ('both', True),
        ('decline', True),
        ('external', True),
        pytest.param('title', False, marks=windows),
        pytest.param('ambiguous_id3', False, marks=windows),
    ],
)
def test_deep_repairs_only_confirmed_truncated_field(
    tmp_path: Path, scenario: str, dry_run: bool
) -> None:
    from mutagen.id3 import ID3, TALB, TIT2, TPE1

    path = tmp_path / 'In Flames - Full Song.mp3'
    original = AudioTags(
        'In Flame' if scenario in ('artist', 'both') else 'In Flames',
        'Full Song' if scenario == 'artist' else 'Full',
    )
    if dry_run:
        write_mp3(path, artist=original.artist, title=original.title)
    else:
        synthetic_audio(path, artist=original.artist, title=original.title)
        tags = ID3(path)
        if scenario == 'title':
            tags.add(TPE1(encoding=3, text=[original.artist, 'Additional artist']))
        tags.add(TALB(encoding=3, text=['Fixture album']))
        if scenario == 'ambiguous_id3':
            tags.add(TIT2(encoding=3, text=[original.title, 'Additional title']))
        tags.save(path)
    before = path.read_bytes()
    ctx = SessionContext(dry_run, False, deep=True, target_dir=tmp_path)
    repo, ui = TagRepository(), Interactor()
    admit(ctx, path)
    physical_tags = repo.read_tags_uncached(path).tags
    assert physical_tags is not None
    questions = []

    def ask(question: Question, _stop: Event) -> Answer:
        questions.append(question.kind)
        assert path.read_bytes() == before
        if question.kind == 'mismatch_review':
            [row] = question.rows
            assert row.path == path
            if scenario == 'ambiguous_id3':
                assert all(action != 'e' for action, _ in row.actions)
                return Answer(('n',))
            assert 'потеря окончания' in row.description
            if scenario == 'both':
                assert not row.actions
                return Answer(('n',))
            [(action, label)] = row.actions
            assert action == 'e'
            field = (
                "artist: 'In Flame' → 'In Flames'"
                if scenario == 'artist'
                else ("title: 'Full' → 'Full Song'")
            )
            assert field in label
            if scenario == 'external':
                write_mp3(path, artist=original.artist, title='External edit')
            return Answer(('n' if scenario == 'decline' else action,))
        pytest.fail(f'Неожиданный вопрос: {question.kind}')

    stage = stages.TagRenamingStage()
    with ExitStack() as stack:
        if not dry_run:
            ctx.recovery = RecoveryStore(tmp_path)
            stack.enter_context(ctx.recovery.session())
        assert stage.execute(
            [path], ctx, repo, CleanupInteractor(ui, Event(), ask)
        ) == [path]
        assert questions == ['mismatch_review']
        if scenario in ('artist', 'title'):
            expected_artist = (
                'In Flames' if scenario == 'artist' else physical_tags.artist
            )
            assert repo.get_tags(path).tags == AudioTags(expected_artist, 'Full Song')
            after = path.read_bytes()

            def skip(question: Question, _stop: Event) -> Answer:
                assert question.kind == 'mismatch_review'
                assert all(
                    action != 'e' for row in question.rows for action, _ in row.actions
                )
                return Answer(('n',))

            assert stage.execute(
                [path], ctx, repo, CleanupInteractor(ui, Event(), skip)
            ) == [path]
            assert path.read_bytes() == after
        elif scenario == 'external':
            assert repo.read_tags_uncached(path).tags == AudioTags(
                original.artist, 'External edit'
            )
        else:
            assert repo.get_tags(path).tags == physical_tags

    assert list(tmp_path.glob('*.mp3')) == [path]
    if scenario != 'external' and (dry_run or scenario == 'ambiguous_id3'):
        assert path.read_bytes() == before
    elif scenario == 'title':
        tags = ID3(path)
        assert tags['TPE1'].text == ['In Flames', 'Additional artist']
        assert tags['TIT2'].text == ['Full Song']
        assert tags['TALB'].text == ['Fixture album']


@pytest.mark.usefixtures('model_platform_guard')
@pytest.mark.parametrize(
    ('dry_run', 'confirm'),
    [(True, False), (True, True), pytest.param(False, True, marks=windows)],
)
def test_deep_catalog_fill_requires_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool, confirm: bool
) -> None:
    from time import monotonic, sleep

    import deep_review
    from audio_verification import audio_signature, find_ffprobe
    from catalog_lookup import LookupBatch, SearchTerm

    path = tmp_path / '01 - Fixture Song.mp3'
    ctx = SessionContext(dry_run=dry_run, debug=False, deep=True, target_dir=tmp_path)
    if dry_run:
        path.write_bytes(b'synthetic')
        repo: TagRepository = MemoryRepository()
        repo.simulate_update_tags(path, 'Artist', '')
    else:
        synthetic_audio(path, artist='Artist', title='')
        repo = TagRepository()
    before_bytes = path.read_bytes()
    signature = None if dry_run else audio_signature(find_ffprobe(), path)
    ui = Interactor()
    admit(ctx, path)
    fetch = Mock(
        return_value=(
            SearchCandidate('Artist', 'Fixture Song', 'Fixture album', None, ''),
        )
    )
    monkeypatch.setattr(
        deep_review, 'LookupBatch', lambda files: LookupBatch(files, fetch=fetch)
    )

    def ask(question: Question, _stop: Event) -> Answer:
        assert repo.get_tags(path).tags == AudioTags('Artist', '')
        if question.kind == 'mismatch_review':
            fetch.assert_not_called()
            assert question.lookup is not None
            assert question.lookup.start((0,))
            deadline = monotonic() + 2
            while question.lookup.pending and monotonic() < deadline:
                question.lookup.poll()
                sleep(0.005)
            assert question.lookup.results[0].values == (('Artist', 'Fixture Song'),)
            return Answer(('c1' if confirm else 'n',))
        pytest.fail(f'Неожиданный вопрос: {question.kind}')

    stage = stages.TagRenamingStage()
    with ExitStack() as stack:
        if not dry_run:
            ctx.recovery = RecoveryStore(tmp_path)
            stack.enter_context(ctx.recovery.session())
        assert stage.execute(
            [path], ctx, repo, CleanupInteractor(ui, Event(), ask)
        ) == [path]
    assert fetch.call_args.args[0] == SearchTerm('Fixture Song', 'Artist')
    assert repo.get_tags(path).tags == AudioTags(
        'Artist', 'Fixture Song' if confirm else ''
    )
    if dry_run:
        assert path.read_bytes() == before_bytes
    else:
        assert path.read_bytes() != before_bytes
        assert audio_signature(find_ffprobe(), path) == signature


@pytest.mark.usefixtures('model_platform_guard')
def test_encoding_repair_preserves_title_annotations(tmp_path: Path) -> None:
    source = tmp_path / 'Исполнитель - Песня.mp3'
    source.touch()
    ctx, repo, ui = SessionContext(True, False), MemoryRepository(), Interactor('y')
    admit(ctx, source)
    repo.simulate_update_tags(source, 'ÐÐ', 'Песня (Live)')

    assert stages.TagRenamingStage().execute([source], ctx, repo, ui) == [source]
    assert repo.get_tags(source).complete_tags == AudioTags(
        'Исполнитель', 'Песня (Live)'
    )


@windows
@pytest.mark.parametrize('conflict', [False, True])
def test_junk_rename_failure_blocks_tag_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    path = tmp_path / 'Artist - Title (vksaver).mp3'
    target = tmp_path / 'Artist - Title.mp3'
    path.write_bytes(b'original')
    repo, ctx, ui = MemoryRepository(), SessionContext(False, False), Interactor()
    admit(ctx, path)
    repo.simulate_update_tags(path, 'Artist', 'Title (vksaver)')
    files = [path]
    if conflict:
        target.write_bytes(b'occupied')
        files.append(target)
    else:
        monkeypatch.setattr(Path, 'rename', Mock(side_effect=PermissionError('locked')))
    assert stages.JunkCleaningStage().execute(files, ctx, repo, ui) == files
    assert ctx.get_block_reason(path) == (
        'конфликт целевого имени; оба файла сохранены' if conflict else 'locked'
    )
    if conflict:
        assert target.read_bytes() == b'occupied'
    assert not repo.writes and not ctx.get_stat('junk_removed')
    assert path.read_bytes() == b'original'


@windows
@pytest.mark.parametrize('dry_run', [False, True])
def test_junk_then_normalization_preserves_file_id(
    tmp_path: Path, dry_run: bool
) -> None:
    old = tmp_path / 'Artist \u2013 Title (vksaver).mp3'
    middle = tmp_path / 'Artist \u2013 Title.mp3'
    final = tmp_path / 'Artist - Title.mp3'
    neighbor = tmp_path / 'Neighbor.mp3'
    old.write_bytes(b'original')
    neighbor.write_bytes(b'neighbor')
    ctx, repo, ui = SessionContext(dry_run, False), MemoryRepository(), Interactor()
    file_id = admit(ctx, old, neighbor).id
    pipeline = AudioProcessingPipeline(
        [stages.JunkCleaningStage(), stages.NormalizationStage()]
    )

    assert pipeline.run([neighbor, old], ctx, repo, ui) == [neighbor, final]
    assert ctx.registry.path_of(file_id) == final
    assert ctx.registry.id_for(final) == file_id
    assert ctx.registry.id_for(old) is None and ctx.registry.id_for(middle) is None
    assert not middle.exists()
    assert old.exists() == dry_run
    assert final.exists() == (not dry_run)
    assert (old if dry_run else final).read_bytes() == b'original'
    assert neighbor.read_bytes() == b'neighbor'
    assert ctx.get_stat('junk_removed') == int(not dry_run)
    assert ctx.get_stat('dash_normalized') == int(not dry_run)


@windows
@pytest.mark.parametrize('outcome', ['success', 'simulated', 'denied'])
def test_tag_rename_passes_current_paths_to_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    old = tmp_path / 'Title.mp3'
    new = tmp_path / 'Artist - Title.mp3'
    neighbor = tmp_path / 'Neighbor.mp3'
    untagged = tmp_path / 'Untagged.mp3'
    old.write_bytes(b'original')
    neighbor.write_bytes(b'neighbor')
    untagged.touch()
    ctx = SessionContext(outcome == 'simulated', False)
    repo, ui = MemoryRepository(), Interactor()
    repo.simulate_update_tags(old, 'Artist', 'Title')
    repo.simulate_update_tags(neighbor, 'Artist', 'Other')
    file_id = admit(ctx, old).id
    neighbor_id = ctx.registry.register(neighbor).id
    if outcome == 'denied':
        monkeypatch.setattr(Path, 'rename', Mock(side_effect=PermissionError('locked')))

    stage = stages.TagRenamingStage()
    handle_mismatches = Mock(side_effect=lambda files, *_: files)
    monkeypatch.setattr(stage, '_handle_mismatches', handle_mismatches)

    current = old if outcome == 'denied' else new
    expected = [neighbor, current, untagged]
    assert stage.execute([neighbor, old, untagged], ctx, repo, ui) == expected
    handle_mismatches.assert_called_once_with(expected, ctx, repo, ui)
    assert stage._pending_mismatches == [(neighbor, 'Neighbor', 'Artist - Other.mp3')]
    assert ctx.missing_files == [untagged]
    assert ctx.registry.path_of(file_id) == current
    assert ctx.registry.id_for(current) == file_id
    assert ctx.registry.path_of(neighbor_id) == neighbor
    assert ctx.registry.id_for(neighbor) == neighbor_id
    assert ctx.get_block_reason(old) == ('locked' if outcome == 'denied' else None)
    renamed = outcome == 'success'
    assert ctx.get_stat('renamed_by_tags') == int(renamed)
    assert old.exists() == (not renamed)
    assert new.exists() == renamed
    assert (new if renamed else old).read_bytes() == b'original'
    assert neighbor.read_bytes() == b'neighbor'


@windows
@pytest.mark.parametrize('dry_run', [False, True])
def test_tag_rename_applies_mismatches_in_input_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    individual = tmp_path / 'Artist - Original.mp3'
    safe = tmp_path / 'Matching.mp3'
    neighbor = tmp_path / 'Artist - Unchanged.mp3'
    group = tmp_path / 'Without separator.mp3'
    files = [individual, safe, neighbor, group]
    expected = [
        tmp_path / 'Artist - Corrected.mp3',
        tmp_path / 'Artist - Matching.mp3',
        neighbor,
        tmp_path / 'Artist - Grouped.mp3',
    ]
    ctx, repo, ui = SessionContext(dry_run, False), MemoryRepository(), Interactor()
    monkeypatch.setattr(ui, 'prompt', Mock(side_effect=['', 'y', 't']))
    titles = ['Corrected', 'Matching', 'Unchanged', 'Grouped']
    ids = []
    for source, title in zip(files, titles, strict=True):
        source.write_bytes(title.encode())
        repo.simulate_update_tags(source, 'Artist', title)
        ids.append(admit(ctx, source).id)

    assert stages.TagRenamingStage().execute(files, ctx, repo, ui) == expected
    assert [ctx.registry.id_for(path) for path in expected] == ids
    assert [ctx.registry.path_of(file_id) for file_id in ids] == expected
    assert ctx.get_stat('renamed_by_tags') == (0 if dry_run else 3)
    for source, target, title in zip(files, expected, titles, strict=True):
        assert (source if dry_run else target).read_bytes() == title.encode()
        if source != target:
            assert not (target if dry_run else source).exists()
            assert ctx.registry.id_for(source) is None


@windows
@pytest.mark.parametrize('outcome', ['conflict', 'denied', 'blocked'])
def test_tag_mismatch_keeps_original_path_on_rename_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    source = tmp_path / 'Without separator.mp3'
    target = tmp_path / 'Artist - Corrected.mp3'
    source.write_bytes(b'original')
    ctx, repo, ui = SessionContext(False, False), MemoryRepository(), Interactor('y')
    repo.simulate_update_tags(source, 'Artist', 'Corrected')
    file_id = admit(ctx, source).id
    files = [source]
    if outcome == 'conflict':
        target.write_bytes(b'occupied')
        files.append(target)
        target_id = ctx.registry.register(target).id
        reason = 'конфликт целевого имени; оба файла сохранены'
    elif outcome == 'denied':
        reason = 'locked'
        monkeypatch.setattr(Path, 'rename', Mock(side_effect=PermissionError(reason)))
    else:
        reason = 'ранее заблокирован'
        ctx.block_path(source, reason)

    assert stages.TagRenamingStage().execute(files, ctx, repo, ui) == files
    assert ctx.registry.path_of(file_id) == source
    assert ctx.registry.id_for(source) == file_id
    assert ctx.get_stat('renamed_by_tags') == 0
    assert ctx.get_block_reason(source) == reason
    assert source.read_bytes() == b'original'
    if outcome == 'conflict':
        assert target.read_bytes() == b'occupied'
        assert ctx.registry.id_for(target) == target_id
    else:
        assert not target.exists()
        assert ctx.get_block_reason(target) == (reason if outcome == 'denied' else None)


@windows
@pytest.mark.parametrize('answer', ['', 'y', 'yes'])
def test_tag_rename_conflict_keeps_both(tmp_path: Path, answer: str) -> None:
    old, new = tmp_path / 'Title.mp3', tmp_path / 'Artist - Title.mp3'
    old.write_bytes(b'old')
    new.write_bytes(b'new target')
    repo, ctx, ui = MemoryRepository(), SessionContext(False, False), Interactor(answer)
    admit(ctx, old, new)
    repo.simulate_update_tags(old, 'Artist', 'Title')
    repo.simulate_update_tags(new, 'Artist', 'Title')
    assert stages.TagRenamingStage()._rename_by_tags([old, new], ctx, repo, ui) == [
        old,
        new,
    ]
    assert old.read_bytes() == b'old' and new.read_bytes() == b'new target'
    assert ctx.is_path_blocked(old) and not ctx.get_stat('renamed_by_tags')
    assert 'Объединение отключено' in '\n'.join(ui.messages)
    assert not any('Объединить' in prompt for prompt in ui.prompts)


@pytest.mark.parametrize('dry_run', [False, True])
def test_duplicate_stage_preserves_files_and_cache(
    tmp_path: Path, dry_run: bool
) -> None:
    files = [tmp_path / 'one.mp3', tmp_path / 'two.mp3']
    repo, ctx, ui = (
        MemoryRepository(),
        SessionContext(dry_run, False),
        Interactor('yes'),
    )
    for path, content in zip(files, [b'A', b'BBBB'], strict=True):
        path.write_bytes(content)
        repo.simulate_update_tags(path, 'Artist', 'Title')
    assert stages.DuplicateResolutionStage().execute(files, ctx, repo, ui) == files
    assert [path.read_bytes() for path in files] == [b'A', b'BBBB']
    assert all(repo.get_tags(path).complete_tags is not None for path in files)
    assert not ctx.get_stat('duplicates_removed') and not ui.prompts
    output = '\n'.join(ui.messages)
    assert 'нормализованные исполнитель и название из тегов' in output
    assert 'Байты различаются. Совпадение музыкальной записи не установлено' in output
    assert 'Недостаточно данных: формат, кодек' in output
    assert 'полное совпадение байтов не подтверждено' in output


@pytest.mark.parametrize(
    ('suffix', 'explanation'),
    [
        (' (1)', 'Результат анализа: сохранить файл 1, файл 2 — лишняя копия'),
        (' (Live)', 'Выбор копии пропущен: имена или исходные теги'),
    ],
)
def test_duplicate_stage_explains_equal_bytes(
    tmp_path: Path, suffix: str, explanation: str
) -> None:
    original = write_mp3(tmp_path / 'Artist - Song.mp3', artist='Artist', title='Song')
    copy = tmp_path / f'Artist - Song{suffix}.mp3'
    content = original.read_bytes()
    copy.write_bytes(content)
    files = [original, copy]
    ctx, repo, ui = SessionContext(False, False), TagRepository(), Interactor()
    assert stages.DuplicateResolutionStage().execute(files, ctx, repo, ui) == files
    output = '\n'.join(ui.messages)
    assert 'Побайтовое совпадение подтверждено' in output
    assert explanation in output
    assert [path.read_bytes() for path in files] == [content, content]
    assert not ui.prompts


@pytest.mark.usefixtures('model_platform_guard')
def test_duplicate_stage_after_virtual_tag_write(tmp_path: Path) -> None:
    original = tmp_path / 'Artist - Song.mp3'
    copy = tmp_path / 'Artist - Song (1).mp3'
    files = [original, copy]
    for path in files:
        path.write_bytes(b'identical')
    ctx, repo, ui = SessionContext(True, False), MemoryRepository(), Interactor('y')
    admit(ctx, original, copy)
    # У файла с заполненными тегами виртуальная запись не требуется.
    repo.simulate_update_tags(copy, 'Artist', 'Song')
    assert stages.TagWritingStage().execute(files, ctx, repo, ui) == files
    assert ctx.registry.track(original).modeled_content
    assert stages.DuplicateResolutionStage().execute(files, ctx, repo, ui) == files
    output = '\n'.join(ui.messages)
    assert 'Будущие размер и байты неизвестны' in output
    assert 'полное совпадение байтов не подтверждено' in output
    assert 'Побайтовое совпадение подтверждено' not in output
    assert 'Результат анализа: сохранить' not in output
    assert [path.read_bytes() for path in files] == [b'identical', b'identical']


@windows
@pytest.mark.parametrize('write_succeeds', [False, True])
def test_tag_writing_before_failed_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_succeeds: bool
) -> None:
    path = tmp_path / 'Artist - Title (vksaver).mp3'
    path.write_bytes(b'original')
    repo, ctx, ui = MemoryRepository(), SessionContext(False, False), Interactor()
    admit(ctx, path)
    repo.succeed = write_succeeds
    rename = Mock(side_effect=PermissionError('locked'))
    monkeypatch.setattr(Path, 'rename', rename)
    assert stages.TagWritingStage().execute([path], ctx, repo, ui) == [path]
    assert len(repo.writes) == 1
    assert rename.call_count == int(write_succeeds)
    assert ctx.get_stat('tags_written') == int(write_succeeds)
    assert ctx.get_stat('renamed_by_tags') == 0 and ctx.is_path_blocked(path)
    assert repo.get_tags(path).complete_tags == (
        AudioTags('Artist', 'Title') if write_succeeds else None
    )
    assert not path.with_name('Artist - Title.mp3').exists()
    assert path.read_bytes() == b'original'


@windows
def test_late_stages_keep_input_order_and_identity_without_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / 'artist - Title (vksaver).mp3'
    intermediate = tmp_path / 'artist - Title.mp3'
    final = tmp_path / 'Artist - Title.mp3'
    neighbor = tmp_path / 'Artist - One.mp3'
    outsider = tmp_path / 'Untracked.mp3'
    synthetic_audio(source, artist='', title='')
    write_mp3(neighbor, artist='Artist', title='One')
    outsider.touch()
    repo = TagRepository()
    ctx, ui = SessionContext(False, False, target_dir=tmp_path), Interactor()
    admit(ctx, neighbor, source)
    variations = Mock(wraps=stages.find_artist_variations)
    monkeypatch.setattr(stages, 'find_artist_variations', variations)

    pipeline = AudioProcessingPipeline(
        [
            stages.TagWritingStage(),
            stages.ArtistNormalizationStage(),
            stages.ManualInputStage(),
        ]
    )
    store = RecoveryStore(tmp_path)
    with store.session():
        ctx.recovery = store
        assert pipeline.run([neighbor, source, source], ctx, repo, ui) == [
            neighbor,
            final,
        ], ui.messages
    assert list(variations.call_args.args[0]) == [neighbor, intermediate]
    file_id = ctx.registry.track(source).id
    assert ctx.registry.id_for(final) == file_id
    assert ctx.registry.id_for(outsider) is None
    assert ctx.registry.current_paths() == [neighbor, final]
    assert stages.TagWritingStage().execute([source, final, source], ctx, repo, ui) == [
        final
    ]
    assert ctx.registry.current_paths() == [neighbor, final]
    assert repo.read_tags_uncached(final).tags == AudioTags('Artist', 'Title')
    assert ctx.get_stat('tags_written') == 2
    assert ctx.get_stat('artists_normalized') == 1
    assert ctx.get_stat('renamed_by_tags') == 2


def test_missing_file_uses_model_path_and_disappeared_file_stays_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = tmp_path / 'Track  Name.mp3'
    current = tmp_path / 'Track Name.mp3'
    final = tmp_path / 'Artist - Track Name.mp3'
    gone = tmp_path / 'Gone.mp3'
    original.write_bytes(b'original')
    gone.touch()
    ctx, repo, ui = SessionContext(True, False), MemoryRepository(), Interactor()
    assert stages.TagRenamingStage().execute([original, gone], ctx, repo, ui) == [
        original,
        gone,
    ]
    original_id, gone_id = ctx.file_ids([original, gone])
    gone.unlink()
    assert ctx.present_path(gone_id) is None
    gone.touch()

    def model_rename(
        old: Path, new: Path, _: SessionContext, tags: TagRepository, ui: UserInteractor
    ) -> tuple[str, Path]:
        simulate_rename(old, new, tags, ui)
        return 'planned', new

    monkeypatch.setattr(stages, '_file_executor', FileExecutor(model_rename))
    monkeypatch.setattr('file_operations.modification_allowed', Mock(return_value=True))
    monkeypatch.setattr(stages, 'modification_allowed', Mock(return_value=True))
    assert stages.NormalizationStage().execute([original, gone], ctx, repo, ui) == [
        current
    ]
    assert ctx.missing_files == [current]
    monkeypatch.setattr(ui, 'prompt', Mock(side_effect=['', 'Artist', 'Track Name']))
    assert stages.ManualInputStage().execute(
        [original, current, gone], ctx, repo, ui
    ) == [final]
    assert not ctx.missing_files
    assert ctx.registry.id_for(final) == original_id
    assert not repo.writes and not ctx.get_stat('manual_input')
    assert (
        original.read_bytes() == b'original'
        and not current.exists()
        and not final.exists()
    )


def test_modeled_tag_write_after_rename_uses_current_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = tmp_path / 'Artist - Title (vksaver).mp3'
    current = tmp_path / 'Artist - Title.mp3'
    original.write_bytes(b'original')
    ctx, repo, ui = SessionContext(True, False), MemoryRepository(), Interactor()
    guard = Mock(return_value=True)
    monkeypatch.setattr('file_operations.modification_allowed', guard)

    def plan_rename(
        old: Path, new: Path, _: SessionContext, tags: TagRepository, ui: UserInteractor
    ) -> tuple[str, Path]:
        simulate_rename(old, new, tags, ui)
        return 'planned', new

    executor = FileExecutor(plan_rename)
    assert executor.rename(original, current, ctx, repo, ui).is_model_change
    assert executor.write_tags(
        original, 'Artist', 'Title', ctx, repo, ui
    ).is_model_change
    assert (
        executor.write_tags(current, 'Artist', 'Title', ctx, repo, ui).status
        is OperationStatus.NOOP
    )
    assert ctx.registry.current_paths() == [current]
    assert ctx.registry.track(original).id == ctx.registry.id_for(current)
    assert repo.get_tags(current).complete_tags == AudioTags('Artist', 'Title')
    assert all(call.args[0] == current for call in guard.call_args_list)
    assert (
        not repo.writes
        and original.read_bytes() == b'original'
        and not current.exists()
    )


@pytest.mark.parametrize('uncertain', [False, True])
def test_unconfirmed_tag_write_blocks_dependent_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uncertain: bool
) -> None:
    source = tmp_path / 'Artist - Title (vksaver).mp3'
    source.write_bytes(b'original')
    ctx, repo, ui = SessionContext(False, False), TagRepository(), Interactor()
    parser = Mock(return_value=Mock(tags={}, info=None))
    monkeypatch.setattr('tag_repository.MP3', parser)
    status = OperationStatus.UNCERTAIN if uncertain else OperationStatus.ERROR
    publish = Mock(return_value=(status, 'publication failed'))
    monkeypatch.setattr(FileExecutor, '_publish_tag_change', staticmethod(publish))
    monkeypatch.setattr('file_operations.modification_allowed', Mock(return_value=True))
    journal = Mock()
    monkeypatch.setattr('tag_repository.log_operation', journal)
    rename = Mock()
    executor = FileExecutor(rename)
    monkeypatch.setattr(stages, '_file_executor', executor)
    write_tags = Mock(wraps=executor.write_tags)
    monkeypatch.setattr(executor, 'write_tags', write_tags)

    assert stages.TagWritingStage().execute([source, source], ctx, repo, ui) == [source]
    assert write_tags.call_count == journal.call_count == 1
    # Та же ошибка на входе исполнителя возвращает типизированный исход.
    direct_ctx = SessionContext(False, False)
    outcome = executor.write_tags(source, 'Artist', 'Title', direct_ctx, repo, ui)
    assert outcome.status is (
        OperationStatus.UNCERTAIN if uncertain else OperationStatus.ERROR
    )
    assert publish.call_count == 2
    assert not rename.called and ctx.is_path_blocked(source)
    assert (
        repo.get_tags(source).status is ReadStatus.EMPTY
        and source.read_bytes() == b'original'
    )
    assert ctx.get_stat('tags_written') == ctx.get_stat('renamed_by_tags') == 0


@windows
@pytest.mark.parametrize('blocked_before', [False, True])
def test_artist_write_failure_blocks_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_before: bool
) -> None:
    canonical, variant = tmp_path / 'Artist - One.mp3', tmp_path / 'artist - Two.mp3'
    canonical.write_bytes(b'one')
    variant.write_bytes(b'two')
    repo = MemoryRepository()
    repo.simulate_update_tags(canonical, 'Artist', 'One')
    repo.simulate_update_tags(variant, 'artist', 'Two')
    repo.succeed = False
    ctx, ui = SessionContext(False, False, target_dir=tmp_path), Interactor()
    admit(ctx, canonical, variant)
    if blocked_before:
        ctx.block_path(variant, '')
    rename = Mock(side_effect=AssertionError('dependent rename'))
    monkeypatch.setattr(Path, 'rename', rename)
    stages.ArtistNormalizationStage().execute([canonical, variant], ctx, repo, ui)
    assert len(repo.writes) == (0 if blocked_before else 1)
    assert not rename.called and ctx.is_path_blocked(variant)
    assert canonical.read_bytes() == b'one' and variant.read_bytes() == b'two'


def test_manual_stage_keeps_blocked_missing_file(tmp_path: Path) -> None:
    path = tmp_path / 'Track.mp3'
    path.write_bytes(b'original')
    ctx = SessionContext(False, False, target_dir=tmp_path)
    ctx.missing_files = [path]
    ctx.block_path(path, '')
    ui, repo = Interactor(), MemoryRepository()
    stages.ManualInputStage().execute([path], ctx, repo, ui)
    assert ctx.missing_files == [path]
    assert not any('Введите исполнителя' in prompt for prompt in ui.prompts)
    assert not repo.writes and path.read_bytes() == b'original'


@windows
@pytest.mark.parametrize('dry_run', [False, True])
def test_tag_writing_rejects_hardlink(tmp_path: Path, dry_run: bool) -> None:
    path = tmp_path / 'Artist - Title.mp3'
    path.write_bytes(b'original')
    alias = tmp_path / 'alias.mp3'
    alias.hardlink_to(path)
    repo, ctx = MemoryRepository(), SessionContext(dry_run, False)
    stages.TagWritingStage().execute([path], ctx, repo, Interactor())
    assert not repo.writes and repo.get_tags(path).complete_tags is None
    assert ctx.is_path_blocked(path)
    assert path.read_bytes() == alias.read_bytes() == b'original'


@pytest.mark.skipif(
    os.name == 'nt' or not str(Path.cwd()).startswith('/mnt/'),
    reason='Требуется запуск из WSL на /mnt/...',
)
@pytest.mark.parametrize('dry_run', [False, True])
def test_wsl_mounted_tag_write_refused(dry_run: bool) -> None:
    # Только созданный этим тестом временный каталог на смонтированном томе.
    with TemporaryDirectory(prefix='.issue9-test-', dir=Path.cwd()) as directory:
        path = Path(directory) / 'Artist - Title.mp3'
        path.write_bytes(b'original')
        repo, ctx, ui = MemoryRepository(), SessionContext(dry_run, False), Interactor()
        stages.TagWritingStage().execute([path], ctx, repo, ui)
        assert ctx.is_path_blocked(path)
        assert not repo.writes and repo.get_tags(path).complete_tags is None
        assert not ctx.get_stat('tags_written')
        assert 'Модификация на монтированных файловых системах WSL' in '\n'.join(
            ui.messages
        )
        assert path.read_bytes() == b'original'

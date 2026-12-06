import json
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

import catalog_lookup
from catalog_lookup import LookupBatch, LookupFile, SearchCandidate, SearchTerm


def test_itunes_sends_only_selected_text_and_technical_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = Mock(status=200)
    payload = json.dumps(
        {
            'results': [
                {
                    'artistName': 'Fixture Artist',
                    'trackName': 'Fixture & #1',
                    'collectionName': 'Fixture album',
                    'trackTimeMillis': 180000,
                    'trackViewUrl': 'https://music.apple.com/us/album/fixture/1?i=2',
                }
            ],
        }
    ).encode()
    response.read1.side_effect = [payload, b'']
    connection = Mock()
    connection.getresponse.return_value = response
    factory = Mock(return_value=connection)
    monkeypatch.setattr(catalog_lookup.http.client, 'HTTPSConnection', factory)
    candidates = catalog_lookup.search_itunes(
        SearchTerm('Fixture & #1', 'Artist'), Event()
    )

    factory.assert_called_once_with('itunes.apple.com', timeout=3.0)
    method, path = connection.request.call_args.args
    assert method == 'GET'
    assert urlsplit(path).path == '/search'
    assert parse_qs(urlsplit(path).query) == {
        'term': ['Artist Fixture & #1'],
        'country': ['US'],
        'media': ['music'],
        'entity': ['song'],
        'limit': ['5'],
    }
    assert candidates[0].release == 'Fixture album'
    assert candidates[0].duration_ms == 180000
    assert candidates[0].url.startswith('https://music.apple.com/')
    connection.close.assert_called_once()


def test_batch_deduplicates_and_preserves_partial_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catalog_lookup, '_MIN_INTERVAL', 0)
    monkeypatch.setattr(catalog_lookup, '_read_release', lambda _: 'Local album')
    expected = SearchCandidate('Fixture Artist', 'Song', 'Local album', 180000, '')
    other = SearchCandidate('Other Artist', 'Song', 'Compilation', 241000, '')
    fetch = Mock(side_effect=[(expected, other), (), OSError('503'), TimeoutError()])
    shared = SearchTerm('Song', 'Fixture Artist')
    files = {
        0: LookupFile(shared, tmp_path / 'one.mp3', 'FIXTURE ARTIST', '', True, 180000),
        1: LookupFile(
            SearchTerm('SONG', 'Fixture Artist'),
            tmp_path / 'two.mp3',
            '',
            'Different title',
            True,
            241000,
        ),
        2: LookupFile(SearchTerm('Absent'), tmp_path / 'three.mp3', '', '', True),
        3: LookupFile(SearchTerm('Unavailable'), tmp_path / 'four.mp3', '', '', True),
        4: LookupFile(SearchTerm('Timeout'), tmp_path / 'five.mp3', '', '', True),
        5: LookupFile(SearchTerm('Excluded'), tmp_path / 'six.mp3', '', '', True),
    }
    batch = LookupBatch(files, fetch=fetch)
    fetch.assert_not_called()
    assert batch.planned_requests((0, 1, 2, 3, 4)) == 4
    assert batch.start((0, 1, 2, 3, 4))
    deadline = monotonic() + 2
    while batch.pending and monotonic() < deadline:
        batch.poll()
        sleep(0.005)
    assert not batch.pending
    assert [call.args[0] for call in fetch.call_args_list] == [
        shared,
        SearchTerm('Absent'),
        SearchTerm('Unavailable'),
        SearchTerm('Timeout'),
    ]
    assert batch.results[0].values == (('FIXTURE ARTIST', 'Song'),)
    assert 'разница 0.0 с' in batch.results[0].message
    assert batch.results[1].values == ()
    assert 'разница 61.0 с' in batch.results[1].message
    assert batch.results[2].message == 'Совпадений нет'
    assert 'недоступен' in batch.results[3].message
    assert '3 секунды' in batch.results[4].message
    assert 5 not in batch.results


def test_stopping_active_queue_cancels_wait_and_does_not_send_next(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catalog_lookup, '_MIN_INTERVAL', 0)
    entered, halted = Event(), Event()

    def wait_for_stop(_term: SearchTerm, stop: Event) -> tuple[SearchCandidate, ...]:
        entered.set()
        if stop.wait(2):
            halted.set()
        return ()

    fetch = Mock(side_effect=wait_for_stop)
    batch = LookupBatch(
        {
            index: LookupFile(
                SearchTerm(str(index)), tmp_path / f'{index}.mp3', '', '', True
            )
            for index in range(2)
        },
        fetch=fetch,
    )
    assert batch.start((0, 1))
    assert entered.wait(1)
    batch.stop()
    assert halted.wait(1)
    deadline = monotonic() + 1
    while batch.pending and monotonic() < deadline:
        batch.poll()
        sleep(0.005)
    assert not batch.pending and not batch.results
    fetch.assert_called_once()

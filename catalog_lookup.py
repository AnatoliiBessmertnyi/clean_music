"""Explicit, rate-limited iTunes catalog lookups for the Deep review."""

import http.client
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic
from unicodedata import category
from urllib.parse import urlencode, urlsplit

from mutagen import File, MutagenError

_HOST = 'itunes.apple.com'
_TIMEOUT = 3.0
_MIN_INTERVAL = 3.2
_MAX_RESPONSE = 1_000_000


@dataclass(frozen=True)
class SearchTerm:
    title: str
    artist: str = ''


@dataclass(frozen=True)
class SearchCandidate:
    artist: str
    title: str
    release: str
    duration_ms: int | None
    url: str
    version: str = ''


@dataclass(frozen=True)
class LookupFile:
    term: SearchTerm
    source: Path
    artist: str
    title: str
    can_fill: bool
    duration_ms: int | None = None


@dataclass(frozen=True)
class LookupResult:
    message: str
    values: tuple[tuple[str, str], ...] = ()


def _key(value: str) -> str:
    return ' '.join(value.casefold().split())


def _query_key(term: SearchTerm) -> tuple[str, str]:
    return _key(term.title), _key(term.artist)


def _candidate(value: object) -> SearchCandidate | None:
    if not isinstance(value, dict):
        return None
    artist, title, release, link = (
        str(value[key]).strip() if isinstance(value.get(key), str) else ''
        for key in ('artistName', 'trackName', 'collectionName', 'trackViewUrl')
    )
    if (
        not artist
        or not title
        or any(
            len(field) > 512 or any(category(char) in {'Cc', 'Cf'} for char in field)
            for field in (artist, title, release, link)
        )
    ):
        return None
    url = urlsplit(link)
    if url.scheme != 'https' or url.netloc not in ('music.apple.com', _HOST):
        link = ''
    length = value.get('trackTimeMillis')
    version = {'cleaned': 'цензурированная версия', 'explicit': 'ненормативная лексика'}
    return SearchCandidate(
        artist,
        title,
        release,
        length if type(length) is int and length > 0 else None,
        link,
        version.get(str(value.get('trackExplicitness')), ''),
    )


def search_itunes(term: SearchTerm, stop: Event) -> tuple[SearchCandidate, ...]:
    deadline = monotonic() + _TIMEOUT
    params = urlencode(
        {
            'country': 'US',
            'media': 'music',
            'entity': 'song',
            'limit': '5',
            'term': ' '.join(filter(None, (term.artist, term.title))),
        }
    )
    connection = http.client.HTTPSConnection(_HOST, timeout=_TIMEOUT)
    try:
        connection.connect()
        sock = connection.sock

        def checkpoint() -> None:
            remaining = deadline - monotonic()
            if stop.is_set() or remaining <= 0:
                raise TimeoutError
            if sock is not None:
                sock.settimeout(remaining)

        checkpoint()
        connection.request(
            'GET', '/search?' + params, headers={'Accept': 'application/json'}
        )
        checkpoint()
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f'HTTP {response.status}')
        data = bytearray()
        while True:
            checkpoint()
            chunk = response.read1(min(65536, _MAX_RESPONSE + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > _MAX_RESPONSE:
                raise ValueError('слишком большой ответ')
        payload = json.loads(data)
        if not isinstance(payload, dict) or not isinstance(
            payload.get('results'), list
        ):
            raise ValueError('неожиданный формат ответа')
        return tuple(
            candidate
            for entry in payload['results'][:5]
            if (candidate := _candidate(entry)) is not None
        )
    finally:
        connection.close()


def _read_release(path: Path) -> str:
    try:
        audio = File(path, easy=True)
        if audio is not None:
            albums = audio.get('album', [])
            return str(albums[0]).strip() if albums else ''
    except (OSError, MutagenError, TypeError, ValueError):
        pass
    return ''


def _summarize(
    file: LookupFile, candidates: tuple[SearchCandidate, ...]
) -> LookupResult:
    if not candidates:
        return LookupResult('Совпадений нет')
    local_release = _read_release(file.source)
    local_ms = file.duration_ms
    cards = []
    values: list[tuple[str, str]] = []
    for candidate in candidates:
        same_title = _key(candidate.title) == _key(file.term.title)
        same_artist = not file.term.artist or _key(candidate.artist) == _key(
            file.term.artist
        )
        delta = (
            abs(local_ms - candidate.duration_ms)
            if local_ms is not None and candidate.duration_ms is not None
            else None
        )
        if (
            file.can_fill
            and (not file.artist or _key(file.artist) == _key(candidate.artist))
            and (not file.title or _key(file.title) == _key(candidate.title))
        ):
            pair = (file.artist or candidate.artist, file.title or candidate.title)
            if pair not in values:
                values.append(pair)
        duration = (
            f'{candidate.duration_ms / 1000:.1f} с'
            if candidate.duration_ms
            else 'длительность неизвестна'
        )
        if delta is not None:
            duration += f', разница {delta / 1000:.1f} с'
        release = candidate.release or 'релиз неизвестен'
        if local_release and candidate.release:
            release += (
                ' (совпадает)'
                if _key(local_release) == _key(candidate.release)
                else ' (другой релиз)'
            )
        signals = 'название совпадает' if same_title else 'название отличается'
        if file.term.artist:
            signals += (
                ', исполнитель совпадает' if same_artist else ', исполнитель отличается'
            )
        title = candidate.title + (
            f' [{candidate.version}]' if candidate.version else ''
        )
        cards.append(
            f'{candidate.artist} — {title} | {release} | {duration} | {signals}'
            + (f'\n{candidate.url}' if candidate.url else '')
        )
    return LookupResult('\n'.join(cards), tuple(values))


class LookupBatch:
    """Keep the request queue and its results inside one review."""

    def __init__(
        self,
        files: dict[int, LookupFile],
        *,
        fetch: Callable[
            [SearchTerm, Event], tuple[SearchCandidate, ...]
        ] = search_itunes,
    ) -> None:
        self.files = files
        self.fetch = fetch
        self.results: dict[int, LookupResult] = {}
        self.pending: set[int] = set()
        self._cache: dict[tuple[str, str], tuple[SearchCandidate, ...] | str] = {}
        self._updates: Queue[tuple[int, LookupResult]] = Queue()
        self._stop = Event()
        self._thread: Thread | None = None
        self._next_request = 0.0

    def planned_requests(self, indices: tuple[int, ...]) -> int:
        return len(
            {_query_key(self.files[i].term) for i in indices if i in self.files}
            - self._cache.keys()
        )

    def start(self, indices: tuple[int, ...]) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        selected = tuple(
            dict.fromkeys(
                i for i in indices if i in self.files and i not in self.results
            )
        )
        if not selected:
            return False
        self._stop.clear()
        self.pending.update(selected)
        self._thread = Thread(target=self._run, args=(selected,), daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def poll(self) -> tuple[int, ...]:
        # Snapshot before draining: a finished worker cannot enqueue more results.
        finished = self._thread is not None and not self._thread.is_alive()
        changed: list[int] = []
        while True:
            try:
                index, result = self._updates.get_nowait()
            except Empty:
                break
            self.results[index] = result
            self.pending.discard(index)
            changed.append(index)
        if finished:
            changed.extend(sorted(self.pending))
            self.pending.clear()
        return tuple(changed)

    def _run(self, indices: tuple[int, ...]) -> None:
        groups: dict[tuple[str, str], list[int]] = {}
        for index in indices:
            groups.setdefault(_query_key(self.files[index].term), []).append(index)
        for key, matching_rows in groups.items():
            if self._stop.is_set():
                break
            if key not in self._cache:
                if self._stop.wait(max(0.0, self._next_request - monotonic())):
                    break
                self._next_request = monotonic() + _MIN_INTERVAL
                response = self._request(self.files[matching_rows[0]].term)
                if self._stop.is_set():
                    break
                self._cache[key] = response
            answer = self._cache[key]
            for index in matching_rows:
                if self._stop.is_set():
                    return
                result = (
                    LookupResult(answer)
                    if isinstance(answer, str)
                    else _summarize(self.files[index], answer)
                )
                self._updates.put((index, result))

    def _request(self, term: SearchTerm) -> tuple[SearchCandidate, ...] | str:
        reply: Queue[tuple[SearchCandidate, ...] | str] = Queue()
        stop = Event()

        def retrieve() -> None:
            try:
                result: tuple[SearchCandidate, ...] | str = self.fetch(term, stop)
            except TimeoutError:
                result = 'Истекли 3 секунды ожидания'
            except (OSError, ValueError, http.client.HTTPException):
                result = 'Каталог недоступен или вернул ошибку'
            reply.put(result)

        Thread(target=retrieve, daemon=True).start()
        deadline = monotonic() + _TIMEOUT
        try:
            while not self._stop.is_set():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return 'Истекли 3 секунды ожидания'
                try:
                    return reply.get(timeout=min(remaining, 0.05))
                except Empty:
                    continue
            return 'Поиск остановлен'
        finally:
            stop.set()

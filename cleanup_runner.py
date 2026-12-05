"""Shared entry point for audio cleanup."""

import os
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Literal

from audio_verification import find_ffmpeg_tool
from cleanup_interaction import (
    CleanupCancelledError,
    CleanupInteractor,
    EventHandler,
    QuestionHandler,
)
from config import SUPPORTED_EXTENSIONS
from context import SessionContext
from file_state import check_directory, inspect_file
from interactor import UserInteractor
from pipeline import AudioProcessingPipeline
from pipeline_utils import windows_local_ntfs
from recovery import recover_renames
from recovery_store import RecoveryStore
from report_events import log_operation
from run_report import FileChange, RunReport
from stages import (
    ArtistNormalizationStage,
    DuplicateResolutionStage,
    JunkCleaningStage,
    ManualInputStage,
    NormalizationStage,
    TagRenamingStage,
    TagWritingStage,
)
from tag_repository import TagRepository
from user_settings import Mode

REPORT_START_ERROR = 'Не удалось создать журнал; обработка не начата'

CleanupStatus = Literal['completed', 'failed', 'cancelled', 'report_unavailable']


@dataclass(frozen=True)
class CleanupResult:
    status: CleanupStatus
    report_path: Path | None
    verification_complete: bool
    changes: tuple[FileChange, ...] = ()


class CleanupReportUnavailableError(OSError):
    """The cleanup journal could not be opened or initialized."""


@contextmanager
def cleanup_report(
    directory: Path,
    dry_run: bool,
    *,
    interactor: UserInteractor | None = None,
    on_event: EventHandler | None = None,
) -> Iterator[RunReport]:
    with ExitStack() as stack:
        try:
            report = stack.enter_context(
                RunReport(directory, dry_run, interactor=interactor, on_event=on_event)
            )
        except OSError as exc:
            raise CleanupReportUnavailableError(str(exc)) from exc
        yield report


def run_cleanup(
    directory: Path,
    *,
    mode: Mode,
    dry_run: bool,
    interactor: UserInteractor,
    report_directory: Path,
    debug: bool = False,
    cancellation: Event | None = None,
    ask: QuestionHandler | None = None,
    on_event: EventHandler | None = None,
) -> CleanupResult:
    """Run cleanup synchronously and return after journal verification.

    Callbacks run on the processing thread. An interactive handler must stop
    waiting when cancellation is set, or return None to cancel the run itself.
    The legacy prompt fallback checks cancellation before and after input.
    """
    if mode not in ('safe', 'deep'):
        raise ValueError(f'Unsupported cleanup mode: {mode!r}')
    ui = CleanupInteractor(
        interactor, cancellation if cancellation is not None else Event(), ask
    )
    status: CleanupStatus
    report: RunReport | None = None
    with ExitStack() as recovery_session:
        try:
            with cleanup_report(
                report_directory, dry_run, interactor=interactor, on_event=on_event
            ) as report:
                status = execute_cleanup(
                    directory, mode, ui, report, recovery_session, debug=debug
                )
        except CleanupCancelledError:
            status = 'cancelled'
        except CleanupReportUnavailableError as exc:
            interactor.display_error(f'{REPORT_START_ERROR}: {exc}')
            return CleanupResult('report_unavailable', None, False)
        except Exception as exc:
            if report is None:
                raise
            interactor.display_error(f'Запуск прерван: {exc or type(exc).__name__}')
            status = 'failed'
    assert report is not None
    return CleanupResult(
        status, report.path, report.verification_complete, tuple(report.changes)
    )


def execute_cleanup(
    target_dir: Path,
    mode: Mode,
    interactor: UserInteractor,
    report: RunReport,
    recovery_session: ExitStack,
    *,
    debug: bool,
    on_valid_directory: Callable[[], None] | None = None,
) -> Literal['completed', 'failed']:
    """Execute the shared pipeline inside an open journal and recovery scope."""
    ctx = SessionContext(
        dry_run=report.dry_run, debug=debug, report=report, deep=mode == 'deep'
    )
    if isinstance(interactor, CleanupInteractor):
        ctx.cancellation_checkpoint = interactor.check_cancelled
    repo = TagRepository()
    execution = 'прогноз' if ctx.dry_run else 'обычный запуск'
    interactor.display(f'2/5 Выбрано: {target_dir} | {mode} | {execution}')
    ctx.target_dir = target_dir
    interactor.display('3/5 Проверка инструментов...')
    notices = []
    if find_ffmpeg_tool('ffprobe') is None:
        notices.append(
            'ffprobe недоступен. Для прогноза запись тегов моделируется без ffprobe.'
            if ctx.dry_run
            else 'ffprobe недоступен. Будут пропущены изменения тегов artist/title '
            'и переименования, требующие успешной записи этих тегов.'
        )
        ctx.ffprobe_missing_reported = True
    if find_ffmpeg_tool('ffmpeg') is None:
        notices.append('ffmpeg недоступен. Операции CLI не требуют этого инструмента.')
    if notices:
        interactor.display(' '.join(notices))
    diagnostic = ctx.dry_run or os.name != 'nt'
    try:
        with report.progress('directory_check'):
            ctx.check_cancelled()
            interactor.display('4/5 Проверка папки и восстановление...')
            if not target_dir.is_dir():
                raise OSError('путь не является доступной папкой')
            if os.name == 'nt' and not windows_local_ntfs(target_dir.absolute()):
                raise OSError('требуется локальный NTFS в Windows')
            if on_valid_directory is not None:
                on_valid_directory()
            ctx.check_cancelled()
            recovery = RecoveryStore(target_dir, diagnostic=diagnostic)
            if recovery_session.enter_context(recovery.session()):
                recover_renames(recovery, ctx, interactor, diagnostic=diagnostic)
            ctx.check_cancelled()
            if not diagnostic:
                ctx.recovery = recovery
    except OSError as exc:
        interactor.display_error(f'{target_dir}: обработка остановлена: {exc}')
        log_operation('recovery', target_dir, 'отказ', str(exc), proposed=diagnostic)
        return 'failed'
    return (
        'completed' if _process(target_dir, ctx, report, repo, interactor) else 'failed'
    )


def _process(
    target_dir: Path,
    ctx: SessionContext,
    report: RunReport,
    repo: TagRepository,
    interactor: UserInteractor,
) -> bool:
    interactor.display('5/5 Сканирование и исходное состояние...')
    with report.progress('scan'):
        ctx.check_cancelled()
        files = get_audio_files(target_dir, ctx, interactor)
        if files is not None:
            interactor.display('Снимаю исходное состояние файлов (SHA-256 и теги)...')
            report.start(target_dir, ctx.cancellation_checkpoint)
    ctx.check_cancelled()
    if files is None:
        return False

    total = len(files)
    stats = get_format_stats(files)
    stats_msg = format_stats_message(stats)

    interactor.display(f'\nНайдено {total} аудиофайлов ({stats_msg}).')
    if not files:
        return True

    # 2. Сборка пайплайна
    pipeline = AudioProcessingPipeline(
        [
            JunkCleaningStage(),
            NormalizationStage(),
            TagRenamingStage(),
            TagWritingStage(),
            DuplicateResolutionStage(),
            ArtistNormalizationStage(),
            ManualInputStage(),
        ]
    )

    # 3. Запуск пайплайна
    files = pipeline.run(
        initial_files=files,
        ctx=ctx,
        repo=repo,
        interactor=interactor,
    )

    # 4. Финальная статистика
    interactor.display('\n' + '=' * 60)
    label = 'Запланированные изменения' if ctx.dry_run else 'Подтверждённые изменения'
    interactor.display(f'=== {label} по счётчикам конвейера ===')
    counts = ctx.planned_stats if ctx.dry_run else ctx.stats
    interactor.display('=' * 60)
    interactor.display(f'Очистка от мусора (имена): {counts.get("junk_removed", 0)}')
    interactor.display(f'Очистка от мусора (теги): {counts.get("tags_cleaned", 0)}')
    interactor.display(
        f'Нормализация тире и пробелов: {counts.get("dash_normalized", 0)}'
    )
    interactor.display(f'Удалено дубликатов: {counts.get("duplicates_removed", 0)}')
    interactor.display(f'Переименовано по тегам: {counts.get("renamed_by_tags", 0)}')
    tag_label = 'Запланировано записей тегов' if ctx.dry_run else 'Записано тегов'
    interactor.display(f'{tag_label}: {counts.get("tags_written", 0)}')
    interactor.display(
        f'Нормализовано исполнителей: '
        f'{counts.get("artists_normalized", 0)} файлов '
        f'({counts.get("artists_normalized_unique", 0)} уникальных)'
    )
    interactor.display(f'Ручной ввод: {counts.get("manual_input", 0)}')

    still_missing: list[Path] = getattr(ctx, '_still_missing', [])
    if still_missing:
        interactor.display(
            f'\nВнимание! Остались файлы с незаполненными тегами: {len(still_missing)}'
        )
        for f in still_missing:
            interactor.display(f'  - {f.name}')
        interactor.display('Рекомендация: AcoustID / MusicBrainz или вручную.')

    interactor.display('\nОбработка завершена. Итоговая сверка будет записана в отчёт.')
    return True


def get_audio_files(
    directory: Path, ctx: SessionContext, interactor: UserInteractor
) -> list[Path] | None:
    """Регистрирует физические объекты, допущенные при сканировании."""
    try:
        check_directory(directory)
        if os.name == 'nt' and not windows_local_ntfs(directory):
            raise OSError('требуется локальный NTFS в Windows')
        entries = list(directory.iterdir())
    except OSError as exc:
        interactor.display_error(f'{directory}: сканирование пропущено: {exc}')
        log_operation('scan', directory, 'отказ', str(exc))
        return None

    files = []
    for path in entries:
        ctx.check_cancelled()
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            identity = inspect_file(path)
        except OSError as exc:
            interactor.display_error(f'{path.name}: пропущен при сканировании: {exc}')
            log_operation('scan', path, 'отказ', str(exc))
            continue
        ctx.registry.register(path, identity=identity)
        files.append(path)
    return files


def get_format_stats(files: list[Path]) -> dict[str, int]:
    """Подсчитывает количество файлов по форматам."""
    counter = Counter(f.suffix.lower() for f in files)
    return dict(counter)


def format_stats_message(stats: dict[str, int]) -> str:
    """Форматирует статистику по форматам для вывода."""
    parts = []
    for ext, count in sorted(stats.items(), key=lambda x: -x[1]):
        ext_upper = ext.upper().lstrip('.')
        parts.append(f'{count} {ext_upper}')
    return ', '.join(parts)

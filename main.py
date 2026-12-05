"""CLI-скрипт для очистки и переименования аудиофайлов."""

import os
import sys
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from audio_verification import find_ffmpeg_tool
from config import SUPPORTED_EXTENSIONS
from context import SessionContext
from export_cli import run_export
from file_state import check_directory, inspect_file
from interactor import ConsoleInteractor, UserInteractor, choose_mode, logged_input
from pipeline import AudioProcessingPipeline
from pipeline_utils import windows_local_ntfs
from recovery import recover_renames
from recovery_store import RecoveryStore
from report_events import log_operation
from run_report import RunReport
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


def get_valid_path() -> Path:
    """Запрашивает у пользователя путь и проверяет его корректность."""
    while True:
        raw = logged_input('2/5 Укажите папку: ').strip().strip('"')
        if raw.strip():
            return Path(raw)
        ConsoleInteractor().display_error('Введите непустой путь к папке.')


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


def main() -> None:
    """Создаёт один журнал до любых вопросов и файловых изменений."""
    if sys.argv[1:2] == ['export-mp3']:
        raise SystemExit(run_export(sys.argv[2:]))
    try:
        report = RunReport(Path(__file__).parent / 'logs', '--dry-run' in sys.argv)
    except OSError as exc:
        sys.stderr.write(f'Не удалось создать журнал; обработка не начата: {exc}\n')
        raise SystemExit(1) from exc
    with ExitStack() as recovery_session, report:
        ConsoleInteractor().display(f'Отчёт запуска: {report.path}')
        _run(report, recovery_session)


def _run(report: RunReport, recovery_session: ExitStack) -> None:
    """Выполняет прежний конвейер внутри журнала запуска."""
    # 1. Инициализация зависимостей
    ctx = SessionContext(
        dry_run='--dry-run' in sys.argv,
        debug='--debug' in sys.argv,
        report=report,
    )
    interactor = ConsoleInteractor()

    interactor.display('=== Обработчик аудиофайлов ===')
    if ctx.dry_run:
        interactor.display(
            '*** СУХОЙ РЕЖИМ: действия конвейера — предложения. '
            'Проверки записи и восстановления выполняются не полностью, '
            'итог отчёта сверяется с диском. ***'
        )

    mode = choose_mode(interactor, dry_run=ctx.dry_run)
    if mode is None:
        return
    ctx.deep = mode.mode == 'deep'
    repo = TagRepository()
    try:
        target_dir = get_valid_path()
    except (EOFError, KeyboardInterrupt) as exc:
        interactor.display(f'2/5 {type(exc).__name__}: запуск отменён.')
        return
    execution = 'прогноз' if ctx.dry_run else 'обычный запуск'
    interactor.display(f'2/5 Выбрано: {target_dir} | {mode.mode} | {execution}')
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
        interactor.display('4/5 Проверка папки и восстановление...')
        if not target_dir.is_dir():
            raise OSError('путь не является доступной папкой')
        if os.name == 'nt' and not windows_local_ntfs(target_dir.absolute()):
            raise OSError('требуется локальный NTFS в Windows')
        mode.save_preference(interactor)
        recovery = RecoveryStore(target_dir, diagnostic=diagnostic)
        if recovery_session.enter_context(recovery.session()):
            recover_renames(recovery, ctx, interactor, diagnostic=diagnostic)
        if not diagnostic:
            ctx.recovery = recovery
    except OSError as exc:
        interactor.display_error(f'{target_dir}: обработка остановлена: {exc}')
        log_operation('recovery', target_dir, 'отказ', str(exc), proposed=diagnostic)
        return
    _process(target_dir, ctx, report, repo, interactor)


def _process(
    target_dir: Path,
    ctx: SessionContext,
    report: RunReport,
    repo: TagRepository,
    interactor: UserInteractor,
) -> None:
    interactor.display('5/5 Сканирование и исходное состояние...')
    files = get_audio_files(target_dir, ctx, interactor)
    if files is None:
        return
    interactor.display('Снимаю исходное состояние файлов (SHA-256 и теги)...')
    report.start(target_dir)

    total = len(files)
    stats = get_format_stats(files)
    stats_msg = format_stats_message(stats)

    interactor.display(f'\nНайдено {total} аудиофайлов ({stats_msg}).')
    if not files:
        return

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


if __name__ == '__main__':
    main()

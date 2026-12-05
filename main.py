"""CLI-скрипт для очистки и переименования аудиофайлов."""

import sys
from contextlib import ExitStack
from pathlib import Path

from cleanup_runner import (
    REPORT_START_ERROR,
    CleanupReportUnavailableError,
    cleanup_report,
    execute_cleanup,
)
from export_cli import run_export
from interactor import ConsoleInteractor, choose_mode, logged_input
from run_report import RunReport


def get_valid_path() -> Path:
    """Запрашивает у пользователя путь и проверяет его корректность."""
    while True:
        raw = logged_input('2/5 Укажите папку: ').strip().strip('"')
        if raw.strip():
            return Path(raw)
        ConsoleInteractor().display_error('Введите непустой путь к папке.')


def main() -> None:
    """Создаёт один журнал до любых вопросов и файловых изменений."""
    if sys.argv[1:2] == ['export-mp3']:
        raise SystemExit(run_export(sys.argv[2:]))
    dry_run = '--dry-run' in sys.argv
    try:
        with (
            ExitStack() as recovery_session,
            cleanup_report(Path(__file__).parent / 'logs', dry_run) as report,
        ):
            ConsoleInteractor().display(f'Отчёт запуска: {report.path}')
            _run(report, recovery_session)
    except CleanupReportUnavailableError as exc:
        sys.stderr.write(f'{REPORT_START_ERROR}: {exc}\n')
        raise SystemExit(1) from exc


def _run(report: RunReport, recovery_session: ExitStack) -> None:
    interactor = ConsoleInteractor()
    interactor.display('=== Обработчик аудиофайлов ===')
    if report.dry_run:
        interactor.display(
            '*** СУХОЙ РЕЖИМ: действия конвейера — предложения. '
            'Проверки записи и восстановления выполняются не полностью, '
            'итог отчёта сверяется с диском. ***'
        )

    mode = choose_mode(interactor, dry_run=report.dry_run)
    if mode is None:
        return
    try:
        target_dir = get_valid_path()
    except (EOFError, KeyboardInterrupt) as exc:
        interactor.display(f'2/5 {type(exc).__name__}: запуск отменён.')
        return
    execute_cleanup(
        target_dir,
        mode.mode,
        interactor,
        report,
        recovery_session,
        debug='--debug' in sys.argv,
        on_valid_directory=lambda: mode.save_preference(interactor),
    )


if __name__ == '__main__':
    main()

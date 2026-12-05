from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Protocol

# Импорты из уже созданных модулей вашего проекта
from context import SessionContext
from interactor import UserInteractor
from tag_repository import TagRepository

logger = logging.getLogger(__name__)


class ProcessingStage(Protocol):
    """
    Протокол (контракт) для этапа обработки аудиофайлов.
    Использует структурную типизацию для гибкости и строгой проверки mypy.
    """

    @property
    def name(self) -> str:
        """Человекочитаемое название этапа для логирования и UI."""
        ...

    def execute(
        self,
        files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        """
        Выполняет бизнес-логику конкретного этапа.

        :param files: Текущий список файлов для обработки.
        :param ctx: Контекст сессии (содержит dry_run, пути и глобальные настройки).
        :param repo: Кэширующий репозиторий тегов.
        :param interactor: Интерфейс для запросов к пользователю (DI).
        :return: Список файлов после обработки (может быть отфильтрован или переименован).
        """
        ...


class AudioProcessingPipeline:
    """
    Оркестратор конвейера обработки.
    Принимает набор этапов и последовательно выполняет их,
    передавая результат (список файлов) от одного этапа к другому.
    """

    def __init__(self, stages: Sequence[ProcessingStage]) -> None:
        # Сохраняем как list, чтобы гарантировать поддержку len() и итерирования
        self._stages: list[ProcessingStage] = list(stages)

    def run(
        self,
        initial_files: list[Path],
        ctx: SessionContext,
        repo: TagRepository,
        interactor: UserInteractor,
    ) -> list[Path]:
        """Запускает конвейер обработки."""
        file_ids = ctx.file_ids(initial_files)
        current_files = ctx.present_paths(file_ids)
        total_stages = len(self._stages)

        for index, stage in enumerate(self._stages, start=1):
            ctx.check_cancelled()
            # Красивый вывод, идентичный старой функции stage()
            interactor.display(f'\n{"=" * 60}')
            interactor.display(f'[Этап {index}/{total_stages}] {stage.name}')
            interactor.display(f'{"=" * 60}')
            ctx.log_debug(f'Начинаю этап {index}/{total_stages}: {stage.name}')

            # Выполняем этап
            progress = (
                ctx.report.progress(
                    'processing', stage.name, index=index, total=total_stages
                )
                if ctx.report is not None
                else nullcontext()
            )
            with progress:
                ctx.check_cancelled()
                stage.execute(current_files, ctx, repo, interactor)
                ctx.check_cancelled()
            current_files = ctx.present_paths(file_ids)

            interactor.display(f'\n✅ Этап "{stage.name}" успешно завершен.')

        ctx.check_cancelled()
        return current_files

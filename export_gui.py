"""Вкладка экспорта MP3 в Windows-клиенте."""

import logging
import os
from collections import Counter
from html import escape
from pathlib import Path
from threading import Event, Thread

from PySide6.QtCore import Qt, QUrl, Signal, Slot  # type: ignore[import-not-found]
from PySide6.QtGui import QDesktopServices  # type: ignore[import-not-found]
from PySide6.QtWidgets import (  # type: ignore[import-not-found]
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from export_cli import ExportCancelledError, export_mp3
from gui_icons import gui_icon

RESULT_LABELS = {
    'published': 'Готово',
    'peak_limited': 'Ограничено по пику',
    'skipped': 'Пропуск',
    'error': 'Отказ',
}
RESULT_ICONS = {
    'published': 'success',
    'peak_limited': 'warning',
    'skipped': 'skip',
    'error': 'error',
}


class ExportPage(QWidget):
    busy_changed = Signal(bool)
    progress_received = Signal(str)
    entry_received = Signal(object, str, object)
    run_finished = Signal(str, str, object)

    def __init__(self) -> None:
        super().__init__()
        self.running = False
        self.cancellation = Event()
        self.report_path: Path | None = None
        self.export_destination: Path | None = None
        self.counts: Counter[str] = Counter()
        self.rows: list[tuple[Path, str, dict[str, object]]] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 12, 22, 18)
        self.controls = QWidget()
        controls = QGridLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        self.source = QLineEdit()
        self.source.setAccessibleName('Источник')
        self.destination = QLineEdit()
        self.destination.setAccessibleName('Назначение')
        for row, (label, field) in enumerate(
            (('Источник', self.source), ('Назначение', self.destination))
        ):
            controls.addWidget(QLabel(label), row, 0)
            controls.addWidget(field, row, 1)
            choose = QPushButton(gui_icon('folder'), 'Выбрать…')
            choose.clicked.connect(
                lambda checked=False, title=label, path=field: self.choose(title, path)
            )
            controls.addWidget(choose, row, 2)
            field.textChanged.connect(self.update_start)
        layout.addWidget(self.controls)

        profile = QLabel(
            'Фиксированный профиль · MP3 CBR 320 кбит/с · 44,1 кГц · ID3v2.3\n'
            'Каналы сохраняются · Цель −18 LUFS (±0,5 LU) · Пик ≤ −1 dBTP'
        )
        profile.setWordWrap(True)
        layout.addWidget(profile)
        self.heading = QLabel('Экспорт MP3')
        self.heading.setObjectName('heading')
        layout.addWidget(self.heading)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.report_status = QLabel()
        layout.addWidget(self.report_status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(7)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.message)

        self.attention_only = QCheckBox('Только требующие внимания')
        self.attention_only.setIcon(gui_icon('filter'))
        self.attention_only.setEnabled(False)
        self.attention_only.toggled.connect(self.filter_results)
        layout.addWidget(self.attention_only)

        splitter = QSplitter()
        self.table = QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.setHeaderLabels(['Трек', 'Результат'])
        self.table.header().setStretchLastSection(False)
        self.table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.header().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.currentItemChanged.connect(self.show_details)
        splitter.addWidget(self.table)
        self.details = QTextBrowser()
        self.details.setPlaceholderText('Выберите трек, чтобы увидеть подробности')
        splitter.addWidget(self.details)
        splitter.setSizes([540, 610])
        layout.addWidget(splitter, 1)

        footer = QHBoxLayout()
        footer.addStretch()
        self.open_report = QPushButton(gui_icon('report'), 'Открыть отчёт')
        self.open_report.clicked.connect(self.show_report)
        self.open_folder = QPushButton(gui_icon('folder'), 'Открыть папку экспорта')
        self.open_folder.clicked.connect(self.show_folder)
        self.stop = QPushButton(gui_icon('stop'), 'Остановить')
        self.stop.clicked.connect(self.cancel_run)
        self.start = QPushButton(gui_icon('export'), 'Экспортировать')
        self.start.setObjectName('preview')
        self.start.clicked.connect(self.start_run)
        for button in (self.open_report, self.open_folder, self.stop, self.start):
            button.setEnabled(False)
            footer.addWidget(button)
        layout.addLayout(footer)

        self.progress_received.connect(self.show_progress)
        self.entry_received.connect(self.add_entry)
        self.run_finished.connect(self.finish_run)

    def choose(self, title: str, field: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, title, field.text())
        if path:
            field.setText(path)

    @Slot()
    def update_start(self) -> None:
        self.start.setEnabled(
            not self.running
            and bool(self.source.text().strip() and self.destination.text().strip())
        )

    @Slot()
    def start_run(self) -> None:
        if not self.start.isEnabled():
            return
        self.running = True
        self.busy_changed.emit(True)
        self.cancellation.clear()
        self.report_path = None
        self.export_destination = None
        self.report_status.clear()
        self.table.clear()
        self.rows.clear()
        self.attention_only.setEnabled(False)
        self.attention_only.setChecked(False)
        self.counts.clear()
        self.details.clear()
        self.update_summary()
        self.message.clear()
        self.heading.setText('Экспорт выполняется')
        self.controls.setEnabled(False)
        self.update_start()
        self.stop.setEnabled(True)
        self.open_report.setEnabled(False)
        self.open_folder.setEnabled(False)
        self.progress.show()
        Thread(
            target=self.run_export,
            args=(Path(self.source.text()), Path(self.destination.text())),
        ).start()

    def run_export(self, source: Path, destination: Path) -> None:
        report_path: Path | None = None

        def remember_report(path: Path) -> None:
            nonlocal report_path
            report_path = path

        status = 'Экспорт завершён'
        message = ''
        try:
            if export_mp3(
                source,
                destination,
                on_report=remember_report,
                cancellation=self.cancellation,
                on_progress=self.progress_received.emit,
                on_entry=self.entry_received.emit,
            ):
                status = 'Экспорт завершён с отказами'
        except ExportCancelledError:
            status = 'Экспорт остановлен'
            message = 'Опубликованные копии сохранены.'
        except OSError as exc:
            status = 'Экспорт прерван из-за ошибки'
            message = '\n'.join((str(exc), *getattr(exc, '__notes__', ())))
        except Exception as exc:
            logging.exception('Сбой экспорта MP3')
            status = 'Сбой экспорта'
            message = str(exc)
        self.run_finished.emit(status, message, report_path)

    @Slot(str)
    def show_progress(self, progress: str) -> None:
        if self.running and not self.cancellation.is_set():
            self.message.setText(progress)

    @Slot()
    def cancel_run(self) -> None:
        if self.running:
            self.cancellation.set()
            self.stop.setEnabled(False)
            self.heading.setText('Экспорт останавливается')
            self.message.setText(
                'Запрос принят. Ожидаем безопасной остановки. '
                'Уже опубликованные копии сохранятся.'
            )

    @Slot(str, str, object)
    def finish_run(self, status: str, message: str, report_path: Path | None) -> None:
        self.running = False
        # The callback runs inside the guarded destination, after report creation.
        self.export_destination = (
            report_path.parent if report_path is not None else None
        )
        self.report_path = (
            report_path
            if report_path is not None and os.path.isfile(report_path)
            else None
        )
        self.heading.setText(status)
        self.message.setText(message)
        self.progress.hide()
        self.controls.setEnabled(True)
        self.stop.setEnabled(False)
        self.attention_only.setEnabled(bool(self.rows))
        self.open_report.setEnabled(self.report_path is not None)
        self.report_status.setText(
            'Отчёт доступен' if self.report_path is not None else 'Отчёт недоступен'
        )
        self.open_folder.setEnabled(
            self.export_destination is not None
            and os.path.isdir(self.export_destination)
        )
        self.summary.setText(
            'По полученным результатам · ' + self.summary.text()
            if self.rows
            else 'Нет подтверждённых результатов.'
        )
        self.update_start()
        self.busy_changed.emit(False)

    def update_summary(self) -> None:
        limited = self.counts['peak_limited']
        self.summary.setText(
            f'Обработано: {sum(self.counts.values())}   ·   '
            f'Готово: {self.counts["published"] + limited}   ·   '
            f'Из них ограничено по пику: {limited}   ·   '
            f'Пропуски: {self.counts["skipped"]}   ·   Отказы: {self.counts["error"]}'
        )

    @Slot(object, str, object)
    def add_entry(self, path: Path, status: str, fields: dict[str, object]) -> None:
        item = QTreeWidgetItem([path.as_posix(), RESULT_LABELS[status]])
        item.setIcon(1, gui_icon(RESULT_ICONS[status]))
        item.setData(0, Qt.ItemDataRole.UserRole, len(self.rows))
        item.setToolTip(0, path.as_posix())
        self.rows.append((path, status, fields))
        self.counts[status] += 1
        self.table.addTopLevelItem(item)
        self.update_summary()
        if self.table.currentItem() is None:
            self.table.setCurrentItem(item)

    @Slot(bool)
    def filter_results(self, attention_only: bool) -> None:
        first_visible = None
        for index, (_, status, _) in enumerate(self.rows):
            item = self.table.topLevelItem(index)
            assert item is not None
            hidden = attention_only and status not in ('skipped', 'error')
            item.setHidden(hidden)
            if not hidden and first_visible is None:
                first_visible = item
        self.details.setPlaceholderText(
            'Нет результатов, требующих внимания'
            if attention_only and first_visible is None
            else 'Выберите трек, чтобы увидеть подробности'
        )
        current = self.table.currentItem()
        if current is None or current.isHidden():
            if first_visible is None:
                self.table.selectionModel().clear()
                self.details.clear()
            else:
                self.table.setCurrentItem(first_visible)

    def show_details(self, item: QTreeWidgetItem | None) -> None:
        if item is None:
            self.details.clear()
            return
        path, status, fields = self.rows[item.data(0, Qt.ItemDataRole.UserRole)]
        details = f'<h2>{escape(path.as_posix())}</h2><p>{RESULT_LABELS[status]}</p>'
        if status in ('published', 'peak_limited'):
            details += (
                f'<h1>{fields["source_lufs"]:.2f} → {fields["output_lufs"]:.2f} LUFS</h1>'
                '<p>Источник → копия</p>'
                f'<p>Усиление: {fields["gain_db"]:+.2f} dB · '
                f'Отклонение от цели: {fields["deviation_lu"]:+.2f} LU</p>'
                f'<p>Пик источника: {fields["source_dbtp"]:.2f} dBTP · '
                f'Пик копии: {fields["output_dbtp"]:.2f} dBTP</p>'
            )
        if status == 'peak_limited':
            details += (
                '<p style="color: #ffc455">Усиление ограничено потолком −1 dBTP. '
                'Копия готова.</p>'
            )
        if 'reason' in fields:
            details += (
                '<p>' + escape(str(fields['reason'])).replace('\n', '<br>') + '</p>'
            )
        self.details.setHtml(details)

    @Slot()
    def show_report(self) -> None:
        if self.report_path is not None:
            available = os.path.isfile(self.report_path)
            if not available:
                self.open_report.setEnabled(False)
                self.report_status.setText('Отчёт недоступен')
            self.open_path(self.report_path, available=available)

    @Slot()
    def show_folder(self) -> None:
        if self.export_destination is not None:
            available = os.path.isdir(self.export_destination)
            self.open_folder.setEnabled(available)
            self.open_path(self.export_destination, available=available)

    def open_path(self, path: Path, *, available: bool) -> None:
        if not available or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.message.setText(f'Не удалось открыть: {path}')

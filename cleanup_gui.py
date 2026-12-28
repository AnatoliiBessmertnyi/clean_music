"""Windows Widgets client for audio cleanup."""

from __future__ import annotations

import logging
import os
import sys
from html import escape
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from typing import override

from PySide6.QtCore import (  # type: ignore[import-not-found]
    QAbstractTableModel,
    QFile,
    QModelIndex,
    QPersistentModelIndex,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QFont, QIcon  # type: ignore[import-not-found]
from PySide6.QtWidgets import (  # type: ignore[import-not-found]
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from cleanup_interaction import Answer, Question, StageEvent
from cleanup_runner import CleanupResult, run_cleanup
from export_gui import ExportPage
from gui_icons import gui_icon
from preview_results import PreviewRow, preview_rows
from report_events import Operation
from run_report import FileChange
from user_settings import Mode, settings_path

PHASES = {
    'directory_check': 'Проверка папки',
    'scan': 'Сканирование',
    'processing': 'Обработка',
    'verification': 'Итоговая сверка',
}
OPERATION_NAMES = {
    'rename': 'Переименование',
    'tags': 'Запись тегов',
    'duplicate_delete': 'Удаление точной копии',
    'recovery': 'Восстановление',
    'scan': 'Сканирование',
    'selection': 'Выбор файлов',
}
RESULT_ICONS = {
    'успех': 'success',
    'пропуск': 'skip',
    'конфликт': 'warning',
    'неопределённость': 'warning',
    'отказ': 'error',
    'блокировка': 'error',
    'ошибка проверки': 'error',
    'ошибка проверки: файловый объект заменён': 'error',
    'результат удаления неопределён': 'warning',
    'отсутствует после запуска (удаление не подтверждено)': 'warning',
    'нет исходного снимка': 'warning',
}
ATTENTION_STATUSES = RESULT_ICONS.keys() - {'успех'}
type ResultRow = PreviewRow | FileChange | Operation
STYLESHEET = """
QWidget { background: #1c1e21; color: #f0f0f1; font-size: 15px; }
QPushButton, QLineEdit { padding: 8px 12px; border: 1px solid #67696d;
    border-radius: 6px; background: #282a2d; }
QPushButton:hover { border-color: #ffc455; }
QPushButton:checked, QPushButton#preview:enabled { background: #ffc455; color: #171717;
    font-weight: bold; border-color: #ffc455; }
QPushButton:disabled { background: #282a2d; color: #a4a4a8; border-color: #44464a; }
QPushButton:focus, QLineEdit:focus { border-color: #ffc455; }
QLabel#section { color: #ffc455; font-weight: bold; padding: 5px 0; }
QLabel#heading { font-size: 29px; font-weight: bold; }
QLabel#phases { padding: 6px 0; }
QFrame[frameShape="4"], QSplitter::handle { color: #56585d; background: #56585d; }
QTableView, QTreeWidget, QPlainTextEdit, QListWidget, QTextBrowser { border: 1px solid #424448; }
QTabBar::tab { background: #282a2d; padding: 9px 22px; border-bottom: 3px solid #424448; }
QTabBar::tab:selected { border-bottom-color: #ffc455; }
QTabBar::tab:disabled { color: #a4a4a8; }
QProgressBar { border: 0; background: #424448; }
QProgressBar::chunk { background: #ffc455; }
QHeaderView::section { background: #2b2d30; color: #f0f0f1; padding: 9px;
    border: 0; text-align: left; }
QTableView::item:selected, QTreeWidget::item:selected, QListWidget::item:selected {
    background: #594322; color: #fff3da; }
"""


class PreviewTable(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[ResultRow] = []

    def replace_rows(self, rows: list[ResultRow]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    @override
    def rowCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.rows)

    @override
    def columnCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return 0 if parent is not None and parent.isValid() else 2

    @override
    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> str | None:
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
        ):
            return ('Файл', 'Результат')[section]
        return None

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> str | QColor | QIcon | None:
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        path = Path(row.path)
        status = row.result if isinstance(row, Operation) else row.status
        if role == Qt.ItemDataRole.DisplayRole:
            return path.name if index.column() == 0 else status
        if role == Qt.ItemDataRole.DecorationRole and index.column() == 1:
            if isinstance(row, PreviewRow):
                if row.conflict:
                    return gui_icon('warning')
                if row.skipped:
                    return gui_icon('skip')
            elif icon := RESULT_ICONS.get(status):
                return gui_icon(icon)
        if role == Qt.ItemDataRole.ToolTipRole:
            if index.column() == 0:
                return str(path)
            if isinstance(row, Operation):
                return row.reason
            return (
                '\n'.join((status, *row.notes))
                if isinstance(row, PreviewRow)
                else status
            )
        if (
            role == Qt.ItemDataRole.ForegroundRole
            and index.column() == 1
            and isinstance(row, PreviewRow)
            and row.proposed
        ):
            return QColor('#ffc455')
        return None


class PreviewDialog(QDialog):
    def __init__(self, question: Question, parent: QWidget, *, dry_run: bool) -> None:
        super().__init__(parent)
        self.question = question
        self.setWindowTitle(
            'Решение для предпросмотра' if dry_run else 'Решение для очистки'
        )
        self.resize(640, 380)
        layout = QVBoxLayout(self)
        message = QLabel(question.message.strip())
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setWordWrap(True)
        layout.addWidget(message)
        if question.paths:
            paths = QPlainTextEdit('\n'.join(path.name for path in question.paths))
            paths.setReadOnly(True)
            paths.setMaximumHeight(120)
            layout.addWidget(paths)
        self.options = QListWidget()
        self.entry = QLineEdit(question.default)
        self.review_actions: list[QComboBox] = []
        buttons = QDialogButtonBox()
        proceed = buttons.addButton(
            'Продолжить', QDialogButtonBox.ButtonRole.AcceptRole
        )
        stop = buttons.addButton('Остановить', QDialogButtonBox.ButtonRole.RejectRole)
        if question.input_kind == 'review':
            stop.setIcon(gui_icon('stop'))
            self._show_review(layout, proceed, dry_run=dry_run)
        elif question.input_kind == 'text':
            layout.addWidget(self.entry)
            self.entry.setFocus()
        else:
            if question.input_kind == 'exclude':
                layout.addWidget(QLabel('Отметьте варианты, которые нужно исключить'))
            for identifier, label in question.options:
                item = QListWidgetItem(label, self.options)
                item.setToolTip(label)
                if question.input_kind == 'exclude':
                    item.setCheckState(Qt.CheckState.Unchecked)
                elif identifier == question.default:
                    self.options.setCurrentItem(item)
            if question.input_kind == 'choice' and self.options.currentRow() < 0:
                self.options.setCurrentRow(0)
            layout.addWidget(self.options)
            self.options.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _show_review(
        self, layout: QVBoxLayout, proceed: QPushButton, *, dry_run: bool
    ) -> None:
        self.resize(960, 520)
        lookup = self.question.lookup
        columns = ['Файл', 'Теги и ограничения', 'Действие']
        if lookup:
            columns.append('Поиск')
        table = QTableWidget(len(self.question.rows), len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        search_cells: dict[int, QTableWidgetItem] = {}
        for index, row in enumerate(self.question.rows):
            for column, value in enumerate((row.path.name, row.description)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(str(row.path) if column == 0 else value)
                table.setItem(index, column, cell)
            action = QComboBox()
            action.addItem('Пропустить', 'n')
            for identifier, label in row.actions:
                action.addItem(label, identifier)
                action.setItemData(
                    action.count() - 1, label, Qt.ItemDataRole.ToolTipRole
                )
            table.setCellWidget(index, 2, action)
            self.review_actions.append(action)
            if lookup and index in lookup.files:
                check = QTableWidgetItem('Выбрать')
                check.setCheckState(Qt.CheckState.Unchecked)
                table.setItem(index, 3, check)
                search_cells[index] = check
        table.resizeRowsToContents()
        layout.addWidget(table)
        layout.addWidget(QLabel('Выбранные правки'))
        summary = QPlainTextEdit()
        summary.setReadOnly(True)
        summary.setPlaceholderText('Все строки пропускаются.')
        layout.addWidget(summary)

        def update_selection() -> None:
            changes = [
                f'{row.path}\n{action.currentText()}'
                for row, action in zip(
                    self.question.rows, self.review_actions, strict=True
                )
                if action.currentData() != 'n'
            ]
            summary.setPlainText('\n\n'.join(changes))
            if self.question.kind != 'mismatch_review':
                proceed.setIcon(gui_icon('skip'))
            elif changes:
                proceed.setText(
                    f'Учесть в прогнозе ({len(changes)})'
                    if dry_run
                    else f'Применить {len(changes)} правок'
                )
                proceed.setIcon(gui_icon('preview-light' if dry_run else 'success'))
            else:
                proceed.setText(
                    'Продолжить прогноз без правок'
                    if dry_run
                    else 'Продолжить без правок'
                )
                proceed.setIcon(gui_icon('skip'))

        for action in self.review_actions:
            action.currentIndexChanged.connect(update_selection)
        update_selection()
        if lookup is None:
            return

        details = QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlaceholderText('Выберите строку, чтобы увидеть подробности поиска.')
        layout.addWidget(details)
        controls = QHBoxLayout()
        select_all = QPushButton(gui_icon('select-all'), 'Отметить доступные')
        search = QPushButton(gui_icon('search'), 'Найти данные для выбранных')
        stop = QPushButton(gui_icon('stop'), 'Остановить поиск')
        stop.setEnabled(False)
        for button in (select_all, search, stop):
            button.setAutoDefault(False)
            controls.addWidget(button)
        layout.addLayout(controls)

        def show_details() -> None:
            row = table.currentRow()
            result = lookup.results.get(row)
            cell = search_cells.get(row)
            status = cell.text() if cell and cell.text() != 'Выбрать' else ''
            details.setPlainText(result.message if result else status)

        def selected_rows() -> tuple[int, ...]:
            return tuple(
                index
                for index, cell in search_cells.items()
                if cell.checkState() == Qt.CheckState.Checked
                and index not in lookup.results
            )

        def update_search_controls() -> None:
            busy = bool(lookup.pending)
            search.setEnabled(not busy and bool(selected_rows()))
            select_all.setEnabled(
                not busy and search_cells.keys() != lookup.results.keys()
            )
            stop.setEnabled(busy)

        def select_available() -> None:
            for index, cell in search_cells.items():
                if index not in lookup.results:
                    cell.setCheckState(Qt.CheckState.Checked)

        def launch() -> None:
            selected = selected_rows()
            if not selected:
                return
            count = lookup.planned_requests(selected)
            if (
                count
                and QMessageBox.question(
                    self,
                    'Поиск в iTunes',
                    f'Строк выбрано: {len(selected)}. Внешних запросов: {count}. '
                    'Передать названия и исполнителей для поиска?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            if lookup.start(selected):
                for index in selected:
                    search_cells[index].setText('В очереди')
                update_search_controls()
                show_details()

        def refresh() -> None:
            changed = lookup.poll()
            for index in changed:
                cell = search_cells[index]
                if index in lookup.results:
                    result = lookup.results[index]
                    # The catalog returns these fixed messages for single outcomes.
                    status = {
                        'Совпадений нет': 'Совпадений нет',
                        'Истекли 3 секунды ожидания': 'Ошибка поиска',
                        'Каталог недоступен или вернул ошибку': 'Ошибка поиска',
                    }.get(result.message, 'Найдены варианты')
                    cell.setText(status)
                    cell.setToolTip(result.message)
                    cell.setCheckState(Qt.CheckState.Unchecked)
                    cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                    action = self.review_actions[index]
                    row = self.question.rows[index]
                    for identifier, label in row.with_lookup(lookup, index).actions[
                        len(row.actions) :
                    ]:
                        action.addItem(label, identifier)
                        action.setItemData(
                            action.count() - 1, label, Qt.ItemDataRole.ToolTipRole
                        )
                else:
                    cell.setText('Поиск остановлен')
            if changed:
                update_search_controls()
            if table.currentRow() in changed:
                show_details()

        timer = QTimer(self)
        timer.timeout.connect(refresh)
        timer.start(150)
        select_all.clicked.connect(select_available)
        search.clicked.connect(launch)
        stop.clicked.connect(lookup.stop)
        table.currentCellChanged.connect(show_details)
        table.itemChanged.connect(update_search_controls)
        self.finished.connect(lookup.stop)
        update_search_controls()

    def answer(self) -> Answer:
        if self.question.input_kind == 'review':
            return Answer(
                tuple(str(action.currentData()) for action in self.review_actions)
            )
        if self.question.input_kind == 'text':
            return Answer(self.entry.text())
        if self.question.input_kind == 'exclude':
            return Answer(
                tuple(
                    identifier
                    for index, (identifier, _) in enumerate(self.question.options)
                    if self.options.item(index).checkState() == Qt.CheckState.Checked
                )
            )
        index = self.options.currentRow()
        return Answer(
            self.question.options[index][0] if index >= 0 else self.question.default
        )


class PreviewWorker:
    def __init__(self, window: PreviewWindow) -> None:
        self.window = window
        self.errors: list[str] = []
        self.operations: list[Operation] = []

    def prompt(self, message: str, default: str = '') -> str:
        raise RuntimeError(f'Вопрос без структурированных вариантов: {message}')

    def display(self, message: str) -> None:
        logging.getLogger('clean_music').info(message)

    def display_error(self, message: str) -> None:
        self.errors.append(message)
        logging.getLogger('clean_music').error(message)

    def observe(self, event: StageEvent | Operation) -> None:
        if isinstance(event, Operation):
            self.operations.append(event)
        else:
            self.window.progress_received.emit(event)

    def ask(self, question: Question, cancellation: Event) -> Answer | None:
        replies: Queue[Answer | None] = Queue(maxsize=1)
        self.window.question_received.emit(question, replies)
        while not cancellation.is_set():
            try:
                return replies.get(timeout=0.1)
            except Empty:
                continue
        return None

    def run(self, directory: Path, mode: Mode, dry_run: bool) -> None:
        result = None
        rows: list[ResultRow] = []
        try:
            result = run_cleanup(
                directory,
                mode=mode,
                dry_run=dry_run,
                interactor=self,
                report_directory=settings_path().parent / 'logs',
                cancellation=self.window.cancellation,
                ask=self.ask,
                on_event=self.observe,
            )
        except Exception as exc:
            self.display_error(str(exc) or type(exc).__name__)
        if dry_run:
            changes = result.changes if result else ()
            rows.extend(preview_rows(changes, self.operations))
            covered = {os.path.normcase(change.path) for change in changes}
            rows.extend(
                operation
                for operation in self.operations
                if not any(
                    os.path.normcase(path) in covered
                    for path in operation.originals or (operation.path,)
                )
            )
        else:
            rows.extend(
                operation for operation in self.operations if not operation.proposed
            )
            if result:
                rows.extend(
                    change for change in result.changes if change.status != 'не изменён'
                )
        self.window.run_finished.emit(
            result, rows, '\n'.join(dict.fromkeys(self.errors))
        )


class PreviewWindow(QMainWindow):
    progress_received = Signal(object)
    question_received = Signal(object, object)
    run_finished = Signal(object, object, str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle('Фонотакт')
        self.resize(1190, 690)
        self.setMinimumSize(820, 560)
        self.cancellation = Event()
        self.running = False
        self.dry_run = False
        self.completed_stages = 0
        self.total_stages = 0
        self.report_path: Path | None = None

        page = QWidget()
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.tabs.addTab(page, 'Очистка')
        self.export_page = ExportPage()
        self.tabs.addTab(self.export_page, 'Экспорт MP3')
        self.export_page.busy_changed.connect(self.set_cleanup_available)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(22, 12, 22, 18)
        layout.setSpacing(11)
        self.controls = QWidget()
        controls = QHBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(QLabel('Папка'))
        self.directory = QLineEdit()
        self.directory.setReadOnly(True)
        self.directory.setPlaceholderText('Выберите локальную папку NTFS')
        controls.addWidget(self.directory, 1)
        choose = QPushButton(gui_icon('folder'), 'Выбрать…')
        choose.clicked.connect(self.choose_directory)
        controls.addWidget(choose)
        controls.addWidget(QLabel('Режим'))
        self.modes = QButtonGroup(self)
        self.safe = QPushButton('Safe')
        for button in (self.safe, QPushButton('Deep')):
            button.setCheckable(True)
            self.modes.addButton(button)
            controls.addWidget(button)
        self.safe.setChecked(True)
        self.mode_description = QLabel()
        self.mode_description.setWordWrap(True)
        self.safe.toggled.connect(self.describe_mode)
        self.describe_mode(self.safe.isChecked())
        self.directory.textChanged.connect(self.update_apply)
        layout.addWidget(self.controls)
        layout.addWidget(self.mode_description)

        actions = QHBoxLayout()
        preview_description = QLabel(
            'Предпросмотр покажет возможные изменения и сохранит отчёт '
            'без записи в коллекцию.'
        )
        preview_description.setWordWrap(True)
        actions.addWidget(preview_description, 1)
        self.preview = QPushButton(gui_icon('preview'), 'Предпросмотр')
        self.preview.setObjectName('preview')
        self.preview.setEnabled(False)
        self.preview.clicked.connect(self.start_preview)
        actions.addWidget(self.preview)
        self.apply = QPushButton(gui_icon('clean'), 'Запустить очистку…')
        self.apply.setEnabled(False)
        self.apply.clicked.connect(self.start_apply)
        actions.addWidget(self.apply)
        layout.addLayout(actions)

        self.heading = QLabel('Очистка коллекции')
        self.heading.setObjectName('heading')
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.report_status = QLabel()
        self.phases = QLabel()
        self.phases.setObjectName('phases')
        self.phases.setTextFormat(Qt.TextFormat.RichText)
        self.phases.setWordWrap(True)
        self.stage = QLabel()
        self.stage.setWordWrap(True)
        for section_widgets in (
            (self.heading, self.summary, self.report_status),
            (self.phases, self.stage),
        ):
            line = QFrame()
            line.setFrameShape(QFrame.Shape.HLine)
            layout.addWidget(line)
            for widget in section_widgets:
                layout.addWidget(widget)
        self.show_phase('')

        self.attention_only = QCheckBox('Только требующие внимания')
        self.attention_only.setIcon(gui_icon('filter'))
        self.attention_only.setEnabled(False)
        self.attention_only.toggled.connect(self.filter_results)
        layout.addWidget(self.attention_only)

        splitter = QSplitter()
        self.table = QTableView()
        self.model = PreviewTable()
        self.table.setModel(self.model)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(35)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.selectionModel().currentRowChanged.connect(self.show_details)
        splitter.addWidget(self.table)
        self.details = QTextBrowser()
        self.details.setPlaceholderText('Выберите файл, чтобы увидеть подробности')
        splitter.addWidget(self.details)
        splitter.setSizes([540, 610])
        layout.addWidget(splitter, 1)

        footer = QHBoxLayout()
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        footer.addWidget(self.message, 1)
        self.open_report = QPushButton(gui_icon('report'), 'Открыть отчёт')
        self.open_report.setEnabled(False)
        self.open_report.clicked.connect(self.show_report)
        footer.addWidget(self.open_report)
        self.save_report = QPushButton(gui_icon('copy'), 'Сохранить копию…')
        self.save_report.setEnabled(False)
        self.save_report.clicked.connect(self.copy_report)
        footer.addWidget(self.save_report)
        self.stop = QPushButton(gui_icon('stop'), 'Остановить')
        self.stop.setEnabled(False)
        self.stop.clicked.connect(self.cancel_run)
        footer.addWidget(self.stop)
        layout.addLayout(footer)

        self.progress_received.connect(self.show_progress)
        self.question_received.connect(self.show_question)
        self.run_finished.connect(self.finish_run)
        self.setStyleSheet(STYLESHEET)

    @Slot(bool)
    def set_cleanup_available(self, export_running: bool) -> None:
        self.tabs.setTabEnabled(0, not export_running)
        self.update_apply()

    @Slot()
    def choose_directory(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, 'Папка коллекции', self.directory.text()
        )
        if path:
            self.directory.setText(path)
            self.directory.setToolTip(path)

    @Slot()
    def start_preview(self) -> None:
        self.start_run(dry_run=True)

    def selection(self) -> tuple[str, Mode]:
        mode: Mode = 'safe' if self.safe.isChecked() else 'deep'
        return self.directory.text(), mode

    @Slot(bool)
    def describe_mode(self, safe: bool) -> None:
        self.mode_description.setText(
            'Safe может исправить имена файлов и теги. Точные копии сохраняются.'
            if safe
            else 'Deep может исправить имена файлов и теги, разобрать спорные '
            'случаи и удалить подтверждённые точные копии.'
        )

    @Slot()
    def update_apply(self) -> None:
        available = (
            bool(self.directory.text())
            and not self.running
            and not self.export_page.running
        )
        self.apply.setEnabled(available)
        self.preview.setEnabled(available)

    @Slot()
    def start_apply(self) -> None:
        if not self.apply.isEnabled():
            return
        directory, mode = self.selection()
        if mode == 'deep' and not self.confirm_deep(directory):
            return
        self.start_run(dry_run=False)

    def confirm_deep(self, directory: str) -> bool:
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle('Подтверждение Deep')
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(
            f'Папка коллекции: {directory}\n\n'
            'Deep может переименовать файлы, записать теги и удалить '
            'подтверждённые точные копии.'
        )
        dialog.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        dialog.button(QMessageBox.StandardButton.Yes).setText('Запустить Deep')
        dialog.button(QMessageBox.StandardButton.Cancel).setText('Отмена')
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.setEscapeButton(QMessageBox.StandardButton.Cancel)
        confirmed = bool(dialog.exec() == QMessageBox.StandardButton.Yes)
        dialog.deleteLater()
        return confirmed

    def start_run(self, *, dry_run: bool) -> None:
        directory, mode = self.selection()
        if self.running or self.export_page.running or not directory:
            return
        self.dry_run = dry_run
        self.running = True
        self.tabs.setTabEnabled(1, False)
        self.update_apply()
        self.cancellation.clear()
        self.completed_stages = 0
        self.total_stages = 0
        self.controls.setEnabled(False)
        self.stop.setEnabled(True)
        self.open_report.setEnabled(False)
        self.save_report.setEnabled(False)
        self.report_path = None
        self.model.replace_rows([])
        self.attention_only.setEnabled(False)
        self.attention_only.setChecked(False)
        self.details.clear()
        self.heading.setText(
            'Предпросмотр выполняется' if dry_run else 'Очистка выполняется'
        )
        self.summary.clear()
        self.report_status.clear()
        self.message.clear()
        self.message.setToolTip('')
        self.show_phase('Проверка папки')
        self.stage.clear()
        worker = PreviewWorker(self)
        Thread(target=worker.run, args=(Path(directory), mode, dry_run)).start()

    def show_phase(self, active: str) -> None:
        phases = (*PHASES.values(), 'Предпросмотр' if self.dry_run else 'Итог')
        self.phases.setText(
            ' → '.join(
                f'<span style="color: #ffc455">● {phase}</span>'
                if phase == active
                else phase
                for phase in phases
            )
        )

    @Slot(object)
    def show_progress(self, event: StageEvent) -> None:
        if not self.running:
            return
        if event.state == 'completed' and event.index and event.total:
            self.completed_stages = event.index
            self.total_stages = event.total
        if event.state != 'started' or self.cancellation.is_set():
            return
        self.show_phase(PHASES.get(event.phase, event.phase))
        self.stage.setText(
            f'Этап {event.index} из {event.total} · {event.name}' if event.index else ''
        )

    @Slot(object, object)
    def show_question(self, question: Question, replies: Queue[Answer | None]) -> None:
        if not self.running or self.cancellation.is_set():
            replies.put_nowait(None)
            return
        dialog = PreviewDialog(question, self, dry_run=self.dry_run)
        stage = self.stage.text()
        self.stage.setText('Ожидаем вашего решения в открытом диалоге…')
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if not accepted:
            self.cancel_run()
        elif self.running and not self.cancellation.is_set():
            self.stage.setText(stage)
        replies.put_nowait(dialog.answer() if accepted else None)
        dialog.deleteLater()

    @Slot()
    def cancel_run(self) -> None:
        if not self.running:
            return
        self.cancellation.set()
        self.stop.setEnabled(False)
        self.heading.setText('Останавливается')
        self.stage.setText('Запрос принят. Ожидаем безопасной остановки…')

    @Slot(object, object, str)
    def finish_run(
        self, result: CleanupResult | None, rows: list[ResultRow], errors: str
    ) -> None:
        self.running = False
        self.tabs.setTabEnabled(1, True)
        self.controls.setEnabled(True)
        self.stop.setEnabled(False)
        path = result.report_path if result else None
        self.report_path = path if path is not None and os.path.isfile(path) else None
        self.open_report.setEnabled(self.report_path is not None)
        self.save_report.setEnabled(self.report_path is not None)
        self.report_status.setText(
            'Отчёт доступен' if self.report_path is not None else 'Отчёт недоступен'
        )
        status = result.status if result else 'failed'
        self.update_apply()
        self.heading.setText(
            {
                'completed': 'Предпросмотр завершён'
                if self.dry_run
                else 'Очистка завершена',
                'cancelled': 'Предпросмотр отменён'
                if self.dry_run
                else 'Очистка отменена',
                'failed': 'Сбой предпросмотра' if self.dry_run else 'Сбой очистки',
                'report_unavailable': 'Предпросмотр не начат'
                if self.dry_run
                else 'Очистка не начата',
            }[status]
        )
        if not self.dry_run:
            self.show_phase('Итог')
        elif status == 'completed':
            self.show_phase('Предпросмотр')
        if self.total_stages:
            self.stage.setText(
                f'Завершено этапов: {self.completed_stages} из {self.total_stages}'
            )
        else:
            self.stage.clear()
        verified = result is not None and result.verification_complete
        if self.dry_run:
            previews = [row for row in rows if isinstance(row, PreviewRow)]
            self.summary.setText(
                f'Проверено: {len(previews)}   ·   С предложениями: {sum(row.proposed for row in previews)}'
                f'   ·   Без изменений: {sum(not (row.proposed or row.conflict or row.skipped) for row in previews)}'
                f'   ·   Конфликты: {sum(row.conflict for row in previews)}'
                f'   ·   Пропуски: {sum(row.skipped for row in previews)}'
            )
            observed = len(rows) - len(previews)
            if observed:
                self.summary.setText(
                    self.summary.text() + f'   ·   Записей без сверки: {observed}'
                )
        report_message = ''
        if self.dry_run:
            report_message = 'Прогноз не записывает изменения в коллекцию.'
        else:
            operations = [row for row in rows if isinstance(row, Operation)]
            self.summary.setText(
                f'Подтверждённые операции: {sum(row.result == "успех" for row in operations)}'
                f'   ·   Пропуски: {sum(row.result == "пропуск" for row in operations)}'
                f'   ·   Конфликты и отказы: {sum(row.result in ("конфликт", "отказ", "блокировка", "неопределённость") for row in operations)}'
            )
        verification = (
            'Сверка: полная'
            if verified
            else (
                'Сверка: неполная. Показаны доступные результаты.'
                if rows
                else 'Сверка: нет подтверждённых данных.'
            )
        )
        self.summary.setText(self.summary.text() + '\n' + verification)
        if errors:
            self.message.setToolTip(errors)
            report_message += '\n' + errors.splitlines()[0]
        else:
            self.message.setToolTip('')
        self.message.setText(report_message)
        self.model.replace_rows(rows)
        self.attention_only.setEnabled(bool(rows))
        self.filter_results(self.attention_only.isChecked())

    @Slot(bool)
    def filter_results(self, attention_only: bool) -> None:
        first_visible = QModelIndex()
        for index, row in enumerate(self.model.rows):
            if isinstance(row, PreviewRow):
                needs_attention = row.conflict or row.skipped
            else:
                status = row.result if isinstance(row, Operation) else row.status
                needs_attention = status in ATTENTION_STATUSES
            hidden = attention_only and not needs_attention
            self.table.setRowHidden(index, hidden)
            if not hidden and not first_visible.isValid():
                first_visible = self.model.index(index, 0)
        self.details.setPlaceholderText(
            'Нет результатов, требующих внимания'
            if attention_only and not first_visible.isValid()
            else 'Выберите файл, чтобы увидеть подробности'
        )
        current = self.table.currentIndex()
        if not current.isValid() or self.table.isRowHidden(current.row()):
            self.table.setCurrentIndex(first_visible)
            if not first_visible.isValid():
                self.details.clear()

    @Slot(QModelIndex)
    def show_details(self, index: QModelIndex) -> None:
        if not index.isValid():
            self.details.clear()
            return
        row = self.model.rows[index.row()]
        if isinstance(row, Operation):
            tags_written = (
                not row.proposed
                and row.kind == 'rename'
                and row.result in ATTENTION_STATUSES
                and any(
                    isinstance(operation, Operation)
                    and operation.kind == 'tags'
                    and operation.result == 'успех'
                    and not operation.proposed
                    and (
                        (
                            row.identity is not None
                            and row.identity == operation.identity
                        )
                        or not set(row.originals).isdisjoint(operation.originals)
                    )
                    for operation in self.model.rows
                )
            )
            operation_details = (
                OPERATION_NAMES.get(row.kind, row.kind),
                row.result,
                row.path,
                row.target,
                row.stage,
                row.reason,
                f'Исполнитель: {row.artist}' if row.artist is not None else '',
                f'Название: {row.title}' if row.title is not None else '',
                'Для этого файла теги записаны.' if tags_written else '',
            )
            self.details.setHtml(
                ''.join(
                    f'<p>{escape(value)}</p>' for value in operation_details if value
                )
            )
            return
        if isinstance(row, FileChange):
            before, after = row.before, row.after
            verification_details = (
                row.status,
                f'До: {before.path}' if before else '',
                f'После: {after.path}' if after else '',
                *(before.errors if before else ()),
                *(after.errors if after else ()),
            )
            self.details.setHtml(
                ''.join(
                    f'<p>{escape(value)}</p>' for value in verification_details if value
                )
            )
            return
        fields = (
            ('Имя файла', row.path.name, row.name),
            ('Исполнитель', row.artist_before, row.artist),
            ('Название', row.title_before, row.title),
        )
        comparison = ''.join(
            f'<tr><td>{label}</td><td>{escape(before or "—")}</td>'
            f'<td>{escape(after or "—")}</td></tr>'
            for label, before, after in fields
        )
        notes = ''.join(f'<p>{escape(note)}</p>' for note in row.notes)
        self.details.setHtml(
            f'<h2>{escape(row.path.name)}</h2><table width="100%" cellspacing="8">'
            '<tr><td></td><td>Сейчас</td><td style="color: #ffc455">Предлагается</td></tr>'
            f'{comparison}</table>{notes}'
        )

    @Slot()
    def show_report(self) -> None:
        if self.report_path is None:
            return
        path = self.report_path
        available = os.path.isfile(path)
        if not available:
            self.report_path = None
            self.open_report.setEnabled(False)
            self.save_report.setEnabled(False)
            self.report_status.setText('Отчёт недоступен')
        if not available or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.message.setText(f'Не удалось открыть отчёт: {path}')

    @Slot()
    def copy_report(self) -> None:
        if self.report_path is None:
            return
        destination, _ = QFileDialog.getSaveFileName(
            self,
            'Сохранить копию отчёта',
            self.report_path.name,
            'Журналы (*.log);;Все файлы (*)',
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if destination:
            report = QFile(str(self.report_path))
            self.message.setText(
                f'Копия сохранена: {destination}'
                if report.copy(destination)
                else f'Не удалось сохранить копию: {report.errorString()}'
            )

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.export_page.running:
            self.export_page.cancel_run()
            event.ignore()
        elif self.running:
            self.cancel_run()
            event.ignore()
        else:
            super().closeEvent(event)


def main() -> int:
    if sys.platform != 'win32':
        sys.stderr.write('Графический клиент доступен в Windows.\n')
        return 1
    app = QApplication(sys.argv)
    app.setApplicationDisplayName('Фонотакт')
    app.setWindowIcon(
        QIcon(str(Path(__file__).resolve().parent / 'assets' / 'fonotakt.ico'))
    )
    app.setStyle('Fusion')
    app.setFont(QFont('Segoe UI', 10))
    window = PreviewWindow()
    window.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())

import os
import re
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QLayout,
                               QLineEdit, QListWidget, QMessageBox, QPushButton, QStyle, QVBoxLayout)
from shiboken6 import isValid

from .system import IS_MAC, log, run_hidden

MAC_FILE_WINDOW_CHECK = ("ObjC.import('AppKit'); "
                         "$.NSWorkspace.sharedWorkspace.iconForFile('/').size.width > 0 ? 'ready' : 'failed'")
file_windows = {'failed': False}

MAC_COMPUTER_ICON = ':/qt-project.org/styles/commonstyle/images/computer-32.png'


def default_icon():
    return QIcon(MAC_COMPUTER_ICON) if IS_MAC else \
        QApplication.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)


def message_box(icon, title, text, buttons=QMessageBox.StandardButton.Ok, parent=None):
    box = QMessageBox(QMessageBox.Icon.NoIcon if IS_MAC else icon, title, text, buttons, parent)
    if IS_MAC:
        box.setOption(QMessageBox.Option.DontUseNativeDialog)
        picture = QApplication.windowIcon()
        box.setIconPixmap((default_icon() if picture.isNull() else picture).pixmap(64, 64))
    return box


def system_file_windows():
    if not IS_MAC:
        return True
    if file_windows['failed']:
        return False
    answer = run_hidden(['/usr/bin/osascript', '-l', 'JavaScript', '-e', MAC_FILE_WINDOW_CHECK], 4)
    if answer.strip() != 'ready':
        file_windows['failed'] = True
        log('The macOS icon service does not answer; using the simple file window.')
        return False
    return True


def choose_folder(parent, title, start):
    if system_file_windows():
        return QFileDialog.getExistingDirectory(parent, title, start)
    window = FileWindow(parent, title, start)
    return str(window.folder) if window.ask() else ''


def choose_save_file(parent, title, start, filters, chosen):
    if system_file_windows():
        return QFileDialog.getSaveFileName(parent, title, start, ';;'.join(filters), chosen)
    window = FileWindow(parent, title, os.path.dirname(start), os.path.basename(start), filters, chosen)
    return (window.file_path(), window.kind.currentText()) if window.ask() else ('', '')


class FileWindow(QDialog):
    def __init__(self, parent, title, start, name=None, filters=(), chosen=''):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(420, 320)
        self.resize(620, 440)
        self.saving = name is not None
        self.folder = Path.home()
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        self.address = QLineEdit()
        self.address.returnPressed.connect(lambda: self.open_folder(self.address.text()))
        row.addWidget(self.address, 1)
        for text, action in (('Up', lambda: self.open_folder(self.folder.parent)),
                             ('Home', lambda: self.open_folder(Path.home())), ('New folder...', self.new_folder)):
            self._button(row, text, action)
        layout.addLayout(row)
        self.list = QListWidget()
        self.list.itemActivated.connect(lambda item: self.open_folder(self.folder / item.text()))
        layout.addWidget(self.list, 1)
        self.name = QLineEdit(name or '')
        self.kind = QComboBox()
        self.kind.addItems(list(filters))
        self.kind.setCurrentText(chosen)
        if self.saving:
            row = QHBoxLayout()
            row.addWidget(QLabel('Name:'))
            row.addWidget(self.name, 1)
            row.addWidget(self.kind)
            layout.addLayout(row)
        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        row = QHBoxLayout()
        row.addStretch(1)
        self.confirm = self._button(row, 'Save' if self.saving else 'Choose', self.finish)
        self._button(row, 'Cancel', self.reject)
        layout.addLayout(row)
        self.open_folder(start)
        if self.saving:
            self.name.setFocus()
            self.name.selectAll()

    def ask(self):
        accepted = self.exec() == QDialog.DialogCode.Accepted
        if isValid(self):
            self.deleteLater()
        return accepted

    def _button(self, layout, text, action):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(lambda *_: action())
        layout.addWidget(button)
        return button

    def open_folder(self, path):
        try:
            folder = Path(os.path.abspath(os.path.expanduser(str(path).strip() or str(self.folder))))
            with os.scandir(folder) as entries:
                names = [entry.name for entry in entries if not entry.name.startswith('.') and self._is_folder(entry)]
        except (OSError, ValueError) as error:
            self.message.setText(f'This folder cannot be opened: {getattr(error, "strerror", None) or error}')
            return False
        self.folder = folder
        self.address.setText(str(folder))
        self.message.clear()
        self.list.clear()
        self.list.addItems(sorted(names, key=str.casefold))
        return True

    @staticmethod
    def _is_folder(entry):
        try:
            return entry.is_dir()
        except OSError:
            return False

    def new_folder(self):
        name, accepted = QInputDialog.getText(self, self.windowTitle(), 'Name of the new folder:')
        if not accepted or not name.strip():
            return
        try:
            folder = self.folder / name.strip()
            folder.mkdir()
        except (OSError, ValueError) as error:
            self.message.setText(f'The folder could not be created: {getattr(error, "strerror", None) or error}')
            return
        self.open_folder(folder)

    def file_path(self):
        name = self.name.text().strip()
        extension = re.search(r'\*(\.\w+)', self.kind.currentText())
        if extension and os.path.splitext(name)[1].lower() not in ('.png', '.jpg', '.jpeg'):
            name += extension.group(1)
        return str(self.folder / name)

    def finish(self):
        target = self.address.text()
        selected = self.list.selectedItems()
        if selected and not self.saving and target == str(self.folder):
            target = self.folder / selected[0].text()
        if not self.open_folder(target):
            return
        if self.saving:
            name = self.name.text().strip()
            if not name or '/' in name:
                self.message.setText('Enter a file name.')
                return
            path = self.file_path()
            if os.path.isdir(path):
                self.message.setText('A folder with this name already exists.')
                return
            if os.path.exists(path) and message_box(
                    QMessageBox.Icon.Question, self.windowTitle(),
                    f'{os.path.basename(path)} already exists. Replace it?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    self).exec() != QMessageBox.StandardButton.Yes:
                return
        self.accept()


class WrappingRow(QLayout):
    def __init__(self, margin, spacing):
        super().__init__()
        self.items = []
        self.setContentsMargins(margin, margin, margin, margin)
        self.setSpacing(spacing)

    def addItem(self, item):
        self.items.append(item)

    def count(self):
        return len(self.items)

    def itemAt(self, index):
        return self.items[index] if 0 <= index < len(self.items) else None

    def takeAt(self, index):
        return self.items.pop(index) if 0 <= index < len(self.items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, True)

    def sizeHint(self):
        sizes = [item.sizeHint() for item in self.items]
        margins = self.contentsMargins()
        width = sum(size.width() for size in sizes) + self.spacing() * max(0, len(sizes) - 1)
        height = max((size.height() for size in sizes), default=0)
        return QSize(width + margins.left() + margins.right(), height + margins.top() + margins.bottom())

    def minimumSize(self):
        margins = self.contentsMargins()
        width = max((item.sizeHint().width() for item in self.items), default=0)
        height = max((item.sizeHint().height() for item in self.items), default=0)
        return QSize(width + margins.left() + margins.right(), height + margins.top() + margins.bottom())

    def _arrange(self, rect, place):
        margins = self.contentsMargins()
        left, right = rect.x() + margins.left(), rect.right() - margins.right()
        x, y, height = left, rect.y() + margins.top(), 0
        for item in self.items:
            size = item.sizeHint()
            if x > left and x + size.width() - 1 > right:
                x, y, height = left, y + height + self.spacing(), 0
            if place:
                item.setGeometry(QRect(QPoint(x, y), size))
            x += size.width() + self.spacing()
            height = max(height, size.height())
        return y + height + margins.bottom() - rect.y()

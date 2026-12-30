from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox, QStyle

from .system import IS_MAC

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

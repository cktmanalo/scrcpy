import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QWidget

from scrcpy_monitor import dialogs, ui
from scrcpy_monitor.engine import Engine

app = QApplication.instance() or QApplication([])
PNG, JPEG = 'PNG image (*.png)', 'JPEG image (*.jpg)'


class FileWindowTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'videos').mkdir()
        (self.root / 'notes.txt').write_text('x')
        patches = [mock.patch.object(dialogs, 'IS_MAC', True), mock.patch.object(dialogs, 'log'),
                   mock.patch.dict(dialogs.file_windows, failed=False),
                   mock.patch.object(dialogs, 'run_hidden', return_value='')]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def during(self, action):
        QTimer.singleShot(0, lambda: action(QApplication.activeModalWidget()))

    def test_chooses_a_folder_when_the_icon_service_does_not_answer(self):
        def act(window):
            self.assertEqual(['videos'], [window.list.item(i).text() for i in range(window.list.count())])
            self.assertFalse(window.open_folder(self.root / 'missing'))
            self.assertEqual(self.root, window.folder)
            window.list.itemActivated.emit(window.list.item(0))
            window.confirm.click()

        self.during(act)
        self.assertEqual(str(self.root / 'videos'), dialogs.choose_folder(None, 'Folder', str(self.root)))

        def highlight(window):
            window.list.setCurrentRow(0)
            window.confirm.click()

        self.during(highlight)
        self.assertEqual(str(self.root / 'videos'), dialogs.choose_folder(None, 'Folder', str(self.root)))
        self.during(lambda window: window.reject())
        self.assertEqual('', dialogs.choose_folder(None, 'Folder', str(self.root)))
        self.assertEqual(1, dialogs.run_hidden.call_count)

    def test_saves_and_asks_before_replacing(self):
        start = str(self.root / 'snip')
        self.during(lambda window: window.confirm.click())
        self.assertEqual((start + '.jpg', JPEG), dialogs.choose_save_file(None, 'Save', start, (PNG, JPEG), JPEG))
        Path(start + '.png').write_text('x')

        def refuse(window):
            QTimer.singleShot(0, lambda: QApplication.activeModalWidget().button(
                QMessageBox.StandardButton.No).click())
            window.confirm.click()
            self.assertTrue(window.isVisible())
            window.reject()

        self.during(refuse)
        self.assertEqual(('', ''), dialogs.choose_save_file(None, 'Save', start, (PNG, JPEG), PNG))


class WrappingRowTest(unittest.TestCase):
    def test_wraps_without_cutting_or_overlapping_buttons(self):
        window = QWidget()
        row = dialogs.WrappingRow(6, 6)
        buttons = [QPushButton(text) for text in ('Stop device logs', 'Switch to Wi-Fi', 'Connect Wi-Fi device...')]
        for button in buttons:
            row.addWidget(button)
        window.setLayout(row)
        full = row.sizeHint().width()
        for width, lines in ((full, 1), (full - 1, 2)):
            window.resize(width, row.heightForWidth(width))
            window.show()
            app.processEvents()
            self.assertEqual(lines, len({button.y() for button in buttons}))
            for index, button in enumerate(buttons):
                self.assertGreaterEqual(button.width(), button.sizeHint().width())
                self.assertTrue(window.rect().contains(button.geometry()))
                self.assertFalse(any(button.geometry().intersects(other.geometry()) for other in buttons[:index]))
        window.close()


class ExitTest(unittest.TestCase):
    def test_exit_closes_an_open_message(self):
        ticks = []
        controller = SimpleNamespace(exit_requested=False, screen=mock.Mock(), snip=mock.Mock(), panel=None,
                                     fast_tick=lambda: ticks.append(1),
                                     close_dialogs=lambda: ui.Controller.close_dialogs(None))
        box = dialogs.message_box(QMessageBox.Icon.Warning, 'Test', 'Try again?',
                                  QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Cancel)
        guard = QTimer(singleShot=True)
        guard.timeout.connect(lambda: box.done(QMessageBox.StandardButton.Retry))
        guard.start(5000)
        QTimer.singleShot(0, lambda: ui.Controller.request_exit(controller))
        self.assertNotEqual(QMessageBox.StandardButton.Retry, box.exec())
        guard.stop()
        app.processEvents()
        self.assertEqual([1], ticks)

    def test_exit_during_the_low_space_question_does_not_reopen_the_folder_window(self):
        controller = SimpleNamespace(exit_requested=False, prompting=False, owner=lambda: None, engine=mock.Mock(),
                                     post=mock.Mock(), paths=mock.Mock())
        controller.engine.record_dir = os.getcwd()

        def ask(*_):
            controller.exit_requested = True
            return 0

        controller.show_message = ask
        with mock.patch.object(ui.logic, 'disk_free', return_value=700 * 1024 * 1024), \
                mock.patch.object(ui, 'choose_folder', side_effect=[os.getcwd(), '']) as choose:
            self.assertIsNone(ui.Controller.select_record_folder(controller))
        choose.assert_called_once()
        self.assertFalse(controller.prompting)


class SavedTextTest(unittest.TestCase):
    def test_shows_the_real_length_when_known(self):
        engine = SimpleNamespace(session_ending=False, video_duration=mock.Mock(return_value=12.4))
        self.assertEqual('Recording saved: a.mp4 (00:00:12)', Engine.saved_text(engine, 'Recording saved', 'a.mp4'))
        engine.video_duration.return_value = 0.0
        self.assertEqual('Recording saved: a.mp4', Engine.saved_text(engine, 'Recording saved', 'a.mp4'))


if __name__ == '__main__':
    unittest.main()

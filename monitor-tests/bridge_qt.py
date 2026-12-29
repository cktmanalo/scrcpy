import json
import os
import sys
import time
import traceback
from pathlib import Path

STAGE = Path(os.environ['MONITOR_STAGE'])
LAB = Path(os.environ['MONITOR_LAB'])
sys.path.insert(0, str(STAGE))

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Slot
from PySide6.QtGui import QDesktopServices, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMenu, QMessageBox, QPushButton, QSystemTrayIcon

from scrcpy_monitor import app, engine, logic, screenrec, snip, ui, updater

OPTIONS = json.loads(os.environ.get('MONITOR_OPTIONS') or '{}')
controller = None
opened = []
external = []
folder = {'path': None}
free = {'bytes': OPTIONS.get('free')}
release = {'value': OPTIONS.get('release')}

real_find_tool = app.find_tool
real_disk_free = logic.disk_free


def find_tool(*args, **kwargs):
    if OPTIONS.get('no_ffmpeg') and any(str(a).startswith(('ffmpeg', 'ffprobe')) for a in args):
        return None
    return real_find_tool(*args, **kwargs)


def disk_free(path):
    return real_disk_free(path) if free['bytes'] is None else free['bytes']


def fetch_latest_release(repo):
    value = release['value']
    if isinstance(value, dict) and 'error' in value:
        raise RuntimeError(value['error'])
    return value


class FolderChoice:
    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)

    def getExistingDirectory(self, *_args, **_kwargs):
        return folder['path'] or ''


app.find_tool = find_tool
logic.disk_free = disk_free
updater.fetch_latest_release = fetch_latest_release
engine.local_networks = lambda *_: [('127.0.0.1', 30)]
ui.open_path = screenrec.open_path = snip.open_path = lambda path: opened.append(str(path))
ui.QFileDialog = FolderChoice(ui.QFileDialog)


class Links(QObject):
    @Slot('QUrl')
    def open(self, url):
        external.append(url.toString())


links = Links()


def plain(text):
    return text.replace('&', '')


def menu_actions(menu):
    return [action for action in menu.actions() if not action.isSeparator()]


def panel_actions():
    found = {}
    for menu in controller.panel.findChildren(QMenu):
        for action in menu_actions(menu):
            found.setdefault(plain(action.text()), action)
    return found


def tray_tree(menu):
    result = []
    for action in menu_actions(menu):
        entry = {'text': plain(action.text()), 'enabled': action.isEnabled(), 'checked': action.isChecked()}
        if action.menu():
            entry['items'] = tray_tree(action.menu())
        result.append(entry)
    return result


def rows():
    widget = controller.panel.list
    result = []
    for index in range(widget.topLevelItemCount()):
        item = widget.topLevelItem(index)
        texts = [item.text(column) for column in range(5)]
        result.append(dict(zip(('title', 'connection', 'status', 'recording', 'logs'), texts),
                           serial=item.data(0, Qt.ItemDataRole.UserRole), selected=item.isSelected()))
    return result


def buttons():
    panel = controller.panel
    connect = next(b for b in panel.findChildren(QPushButton) if b.text().startswith('Connect Wi-Fi'))
    return {'toggle': panel.toggle, 'combine': panel.combine, 'logs': panel.logs, 'open': panel.open,
            'close': panel.close_button, 'disconnect': panel.disconnect, 'switch': panel.switch, 'refresh': panel.scan,
            'connect': connect}


def describe_dialog():
    dialog = QApplication.activeModalWidget()
    if dialog is None:
        return None
    if isinstance(dialog, QMessageBox):
        return {'kind': 'message', 'title': dialog.windowTitle(), 'text': dialog.text(),
                'buttons': [plain(button.text()) for button in dialog.buttons()]}
    if isinstance(dialog, ui.ConnectDialog):
        return {'kind': 'connect', 'title': dialog.windowTitle(), 'text': dialog.address.text(),
                'port': dialog.port.currentText(), 'buttons': ['Connect', 'Cancel']}
    if isinstance(dialog, ui.LogAppsDialog):
        items = [dialog.list.item(i) for i in range(dialog.list.count())]
        return {'kind': 'apps', 'title': dialog.windowTitle(), 'text': '', 'buttons': ['Clear all', 'OK', 'Cancel'],
                'items': [{'package': item.data(Qt.ItemDataRole.UserRole), 'text': item.text(),
                           'checked': item.checkState() == Qt.CheckState.Checked} for item in items]}
    return {'kind': type(dialog).__name__, 'title': dialog.windowTitle(), 'text': '', 'buttons': []}


def describe_guide():
    guides = [w for w in QApplication.topLevelWidgets() if isinstance(w, ui.GuideDialog) and w.isVisible()]
    if not guides:
        return None
    browser = guides[0].browser
    return {'count': len(guides), 'title': guides[0].windowTitle(), 'file': browser.source().fileName(),
            'scroll': browser.verticalScrollBar().value(), 'limit': browser.verticalScrollBar().maximum(),
            'length': len(browser.toPlainText())}


def describe_about():
    about = getattr(controller, 'about', None)
    try:
        if about is None or not about.isVisible():
            return None
        return {'title': about.windowTitle(), 'text': '\n'.join(label.text() for label in about.findChildren(QLabel))}
    except RuntimeError:
        return None


def op_state(_):
    panel = controller.panel
    snapshot = controller.snapshot()
    state = {'pid': os.getpid(), 'exiting': bool(controller.exit_requested), 'panel': None, 'rows': [], 'columns': [],
             'buttons': {}, 'menu': {}, 'status_bar': '', 'scan': '', 'sort': None, 'tray': None}
    if panel:
        geometry = panel.frameGeometry()
        state.update({
            'panel': {'visible': panel.isVisible(), 'title': panel.windowTitle(),
                      'geometry': [geometry.x(), geometry.y(), geometry.width(), geometry.height()]},
            'columns': list(panel.list.LABELS), 'sort': [panel.list.sort_column, bool(panel.list.sort_descending)],
            'rows': rows(), 'status_bar': panel.status.text(), 'scan': panel.scan_label.text(),
            'buttons': {name: {'text': plain(b.text()), 'enabled': b.isEnabled()} for name, b in buttons().items()},
            'menu': {name: {'enabled': action.isEnabled(), 'checked': action.isChecked()}
                     for name, action in panel_actions().items()}})
    if controller.tray:
        controller.tray_menu.aboutToShow.emit()
        state['tray'] = {'visible': controller.tray.isVisible(), 'text': controller.tray.toolTip(),
                         'items': tray_tree(controller.tray_menu)}
    state.update({
        'sessions': [{'serial': v.serial, 'title': v.title, 'connection': v.connection, 'status': v.status,
                      'recording': bool(v.recording), 'logging': bool(v.logging), 'log': str(v.log_path or ''),
                      'shown': bool(v.window_shown), 'closed': bool(v.user_closed), 'standby': bool(v.standby),
                      'stopping': bool(v.stopping)} for v in snapshot.sessions],
        'busy': int(snapshot.labels or 0) + int(snapshot.merges or 0) + int(snapshot.combines or 0),
        'record_dir': str(snapshot.record_dir), 'log_dir': str(snapshot.device_log_dir),
        'dialog': describe_dialog(), 'guide': describe_guide(), 'about': describe_about(),
        'opened': list(opened), 'external': list(external)})
    screen = QApplication.primaryScreen()
    if screen:
        area = screen.availableGeometry()
        state['screen'] = [area.x(), area.y(), area.width(), area.height()]
    return state


def later(function):
    QTimer.singleShot(0, function)


def op_select(args):
    for serial, item in list(controller.panel.items.items()):
        item.setSelected(serial in args['serials'])
    controller.panel.update_buttons()


def press(action, name):
    if action is None:
        raise RuntimeError(f"'{name}' was not found")
    if not action.isEnabled():
        raise RuntimeError(f"'{name}' is disabled")
    later(action.trigger if hasattr(action, 'trigger') else action.click)


def op_click(args):
    press(buttons().get(args['button']), args['button'])


def op_menu(args):
    press(panel_actions().get(args['item']), args['item'])


def op_tray(args):
    controller.tray_menu.aboutToShow.emit()
    actions = menu_actions(controller.tray_menu)
    if args.get('device'):
        parent = next((a for a in actions if a.menu() and plain(a.text()).startswith(args['device'])), None)
        if parent is None:
            raise RuntimeError(f"{args['device']} is not in the tray menu")
        actions = menu_actions(parent.menu())
    press(next((a for a in actions if plain(a.text()) == args['item']), None), args['item'])


def op_tray_double_click(_):
    later(lambda: controller.tray.activated.emit(QSystemTrayIcon.ActivationReason.DoubleClick))


def op_double_click(args):
    item = controller.panel.items[args['serial']]
    op_select({'serials': [args['serial']]})
    later(lambda: controller.panel.list.itemDoubleClicked.emit(item, 0))


def op_sort(args):
    controller.panel.list.header_clicked(args['column'])


def op_answer(args):
    dialog = QApplication.activeModalWidget()
    if dialog is None:
        raise RuntimeError('No dialog is open')
    name = args['button']
    if isinstance(dialog, ui.ConnectDialog):
        if 'address' in args:
            dialog.address.setText(args['address'])
        if 'port' in args:
            dialog.port.setCurrentText(str(args['port']))
        later(dialog.accept if name == 'Connect' else dialog.reject)
        return
    if isinstance(dialog, ui.LogAppsDialog):
        if 'apps' in args:
            for index in range(dialog.list.count()):
                item = dialog.list.item(index)
                chosen = item.data(Qt.ItemDataRole.UserRole) in args['apps']
                item.setCheckState(Qt.CheckState.Checked if chosen else Qt.CheckState.Unchecked)
        later(dialog.accept if name == 'OK' else dialog.reject)
        return
    button = next((b for b in dialog.buttons() if plain(b.text()) == name), None)
    press(button, name)


def op_folder(args):
    folder['path'] = args['path']


def op_free(args):
    free['bytes'] = args['bytes']


def op_update(args):
    release['value'] = args['release']


def op_close_panel(_):
    later(controller.panel.close)


def op_hide_panel(_):
    controller.panel.hide()


def op_show_panel(_):
    later(controller.show_panel)


def op_close_dialogs(_):
    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, QDialog) and widget.isVisible() and not widget.isModal():
            widget.close()


def guide_browser():
    return next(w for w in QApplication.topLevelWidgets() if isinstance(w, ui.GuideDialog) and w.isVisible()).browser


def fragments(browser):
    block = browser.document().begin()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.charFormat().anchorHref():
                yield fragment
            iterator += 1
        block = block.next()


def reaches(browser, name):
    bar = browser.verticalScrollBar()
    before = bar.value()
    bar.setValue(5)
    browser.scrollToAnchor(name)
    found = bar.value() > 5
    bar.setValue(before)
    return found


def op_links(_):
    browser = guide_browser()
    return [{'href': f.charFormat().anchorHref(), 'text': f.text(),
             'target': reaches(browser, f.charFormat().anchorHref()[1:])
             if f.charFormat().anchorHref().startswith('#') else True} for f in list(fragments(browser))]


def op_link(args):
    browser = guide_browser()
    fragment = list(fragments(browser))[args['index']]
    cursor = QTextCursor(browser.document())
    cursor.setPosition(fragment.position() + 1)
    browser.setTextCursor(cursor)
    browser.ensureCursorVisible()
    point = browser.cursorRect(cursor).center()
    before = browser.verticalScrollBar().value()
    QTest.mouseClick(browser.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(point.x() + 1, point.y()))
    href = fragment.charFormat().anchorHref()
    after = browser.verticalScrollBar().value()
    near = False
    if href.startswith('#'):
        browser.scrollToAnchor(href[1:])
        near = abs(browser.verticalScrollBar().value() - after) <= 60 and after != before
    return {'near': near, 'external': list(external)}


def op_end_session(_):
    later(controller.end_session)


def op_screen(args):
    screen = controller.screen
    action = args['action']
    if action == 'menu':
        menu = QMenu()
        screen.build_menu(menu)
        return [plain(a.text()) for a in menu_actions(menu)]
    if action == 'displays':
        return [str(index + 1) for index in range(len(QApplication.screens()))]
    if action == 'open':
        later(lambda: screen.open(args['mode'], args.get('target') or '', args.get('label') or ''))
    elif action == 'status':
        return {'recording': bool(screen.recording), 'paused': bool(screen.paused), 'open': screen.frame is not None,
                'mode': screen.mode, 'label': screen.label}
    else:
        later(lambda: screen.command(action))
    return None


def op_block(args):
    later(lambda: time.sleep(args['seconds']))


OPERATIONS = {name[3:]: function for name, function in globals().items() if name.startswith('op_')}
counter = {'next': 1}


def poll():
    request = LAB / 'rpc' / f"req-{counter['next']}.json"
    if not request.exists():
        return
    args = json.loads(request.read_text(encoding='utf-8'))
    response = LAB / 'rpc' / f"res-{counter['next']}.json"
    counter['next'] += 1
    try:
        reply = {'ok': True, 'value': OPERATIONS[args.pop('op')](args)}
    except Exception as error:
        reply = {'ok': False, 'error': str(error), 'trace': traceback.format_exc()}
    temporary = response.with_suffix('.tmp')
    temporary.write_text(json.dumps(reply), encoding='utf-8')
    os.replace(temporary, response)


original_init = ui.Controller.__init__


def init(self, *args, **kwargs):
    global controller
    original_init(self, *args, **kwargs)
    controller = self
    for scheme in ('http', 'https', 'mailto'):
        QDesktopServices.setUrlHandler(scheme, links, 'open')
    self.bridge_timer = QTimer()
    self.bridge_timer.timeout.connect(poll)
    self.bridge_timer.start(40)


ui.Controller.__init__ = init

if __name__ == '__main__':
    sys.exit(app.main(sys.argv[1:]))

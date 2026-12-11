"""Appium transport for the existing LivFlow workflow selectors."""
from framework.appium_snapshot import read_page_tree

from framework.livflow_flow import UI, PACKAGE
from appium.webdriver.common.appiumby import AppiumBy
import time


def xpath_literal(value):
    if "'" not in value:
        return "'" + value + "'"
    if '"' not in value:
        return '"' + value + '"'
    return "concat(" + ', "\'", '.join("'" + part + "'" for part in value.split("'")) + ")"


class AppiumUI(UI):
    def __init__(self, serial, driver):
        super().__init__(serial)
        self.driver = driver

    def _dump_once(self, timeout):
        root = read_page_tree(self.driver)
        for node in root.iter():
            if node is not root:
                node.set('class', node.get('class', node.tag))
                node.tag = 'node'
        return root

    def hide_keyboard(self):
        if self.driver.is_keyboard_shown():
            self.driver.hide_keyboard()

    def tap(self, label=None, *, contains=False, class_name=None, resource_id=None,
            container=None, password_field=None):
        deadline = time.monotonic() + 10
        with self.budget(10):
            while time.monotonic() < deadline:
                self.check_cancel()
                root = self.tree()
                selected = self.find(label, contains=contains, class_name=class_name,
                                     resource_id=resource_id, container=container, tree=root,
                                     password_field=password_field)
                if selected:
                    node, (x1, y1, x2, y2) = selected
                    predicates = []
                    for attribute in ('resource-id', 'content-desc', 'text', 'class'):
                        value = node.get(attribute)
                        if value:
                            predicates.append('@' + attribute + '=' + xpath_literal(value))
                    if not predicates:
                        raise AssertionError('控件缺少可定位属性')
                    elements = self.driver.find_elements(AppiumBy.XPATH, '//*[' + ' and '.join(predicates) + ']')
                    matches = []
                    for element in elements:
                        if not element.is_displayed() or not element.is_enabled():
                            continue
                        rect = element.rect
                        if (rect['x'], rect['y'], rect['width'], rect['height']) == (x1, y1, x2-x1, y2-y1):
                            matches.append(element)
                    if len(matches) == 1:
                        matches[0].click()
                        return
                time.sleep(.2)
        raise AssertionError('Appium 未找到稳定且唯一的按钮：' + str(label or resource_id or class_name))

    def enter_login_value(self, value, *, password_field):
        self.tap(class_name='android.widget.EditText', password_field=password_field)
        self.check_cancel()
        self.driver.switch_to.active_element.send_keys(value)

    def adb(self, *args, timeout=40):
        self.check_cancel()
        if args[:2] == ('exec-out', 'screencap'):
            return self.driver.get_screenshot_as_png()
        if args[:3] == ('shell', 'input', 'tap'):
            self.driver.tap([tuple(map(int, args[3:5]))])
        elif args[:3] == ('shell', 'input', 'swipe'):
            self.driver.swipe(*map(int, args[3:]))
        elif args[:3] == ('shell', 'input', 'text'):
            self.driver.switch_to.active_element.send_keys(args[3])
        elif args[:3] == ('shell', 'input', 'keyevent'):
            keys = {'KEYCODE_MOVE_END': 123, 'KEYCODE_DEL': 67}
            for key in args[3:]:
                self.driver.press_keycode(keys[key] if key in keys else int(key))
        elif args[:3] == ('shell', 'am', 'start'):
            self.driver.activate_app(PACKAGE)
        elif args[:3] == ('shell', 'am', 'force-stop'):
            self.driver.terminate_app(PACKAGE)
        elif args[:2] in (('shell', 'dumpsys'), ('shell', 'ls'), ('shell', 'cmd')):
            return super().adb(*args, timeout=timeout)
        else:
            raise ValueError(f'Unsupported Android operation: {args[:3]}')
        return b''

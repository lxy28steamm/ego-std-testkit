"""LivFlow page operations through Appium only; no ADB tap or coordinate fallback."""
import time
from appium.webdriver.common.appiumby import AppiumBy
from framework.appium_snapshot import read_page_tree

PACKAGE = 'com.livsyn.livsyn_collection_app'

class LivFlowPage:
    def __init__(self, driver, timeout=20):
        self.driver=driver
        self.timeout=timeout

    def labels(self, tree=None):
        if tree is None:
            tree = read_page_tree(self.driver)
        return [n.get('content-desc') or n.get('text','') for n in tree.iter()
                if n.get('password')!='true' and n.get('class')!='android.widget.EditText']

    def wait_text(self, text):
        deadline=time.monotonic()+self.timeout
        while True:
            if any(text in label for label in self.labels()):return
            if time.monotonic()>=deadline:raise AssertionError('Appium 未识别到页面文字：'+text)
            time.sleep(.4)

    def tap(self, text):
        # Exact semantic matches; duplicates must never become arbitrary taps.
        if "'" in text:raise ValueError('Unsupported locator text')
        nodes=self.driver.find_elements(AppiumBy.XPATH,
            f"//*[@text='{text}' or @content-desc='{text}']")
        nodes=[n for n in nodes if n.is_displayed() and n.is_enabled()]
        if len(nodes)!=1:raise AssertionError(f'Appium 控件不唯一或不可用：{text}，数量={len(nodes)}')
        nodes[0].click()

    def home(self):
        tree = read_page_tree(self.driver)
        labels = self.labels(tree)
        if any(n.get('clickable')=='true' and (n.get('content-desc') or n.get('text',''))
               in ('结束采集','停止采集') for n in tree.iter()):
            raise AssertionError('APP 正在采集，不执行导航')
        if '暂不登录，继续采集' in labels:self.tap('暂不登录，继续采集')
        self.wait_text('任务')
        self.tap('任务')
        self.wait_text('任务中心')

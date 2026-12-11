"""Appium feasibility smoke: no account changes, recording, upload or parameter writes."""
import pytest
from pages.livflow import LivFlowPage, PACKAGE

pytestmark=[pytest.mark.device, pytest.mark.appium_smoke]

@pytest.fixture
def page(driver, app_config):
    return LivFlowPage(driver, app_config['wait_seconds'])

def test_appium_foreground_package(driver):
    assert driver.current_package == PACKAGE

def test_appium_reads_livflow_controls(page, livflow_ui):
    page.home()
    assert livflow_ui.find('任务')
    assert '任务' in page.labels()
    assert '设备' in page.labels()
    assert '我的' in page.labels()

def test_appium_navigation_roundtrip(page):
    page.home()
    try:
        page.tap('设备')
        page.wait_text('蓝牙设备')
        page.tap('我的')
        page.wait_text('设置')
    finally:
        page.tap('任务')
        page.wait_text('任务中心')

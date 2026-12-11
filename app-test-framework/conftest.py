import hashlib
import logging
from pathlib import Path
from datetime import datetime
from uuid import uuid4

import pytest

from framework.config import load_config

ROOT = Path(__file__).parent
log = logging.getLogger(__name__)


def pytest_addoption(parser):
    parser.addoption('--capture-first', action='store_true',
                     help='Run device connection and recording before other functional checks')
    parser.addoption('--release-230', action='store_true', help='Require installed LivFlow 2.3.0 / 111 before device tests')
    parser.addoption('--release-230-build', type=int, choices=(111, 176), default=None,
                     help='Require the selected LivFlow 2.3.0 build before device tests')
    parser.addoption("--artifact-dir", default=None, help="Directory for this run's evidence")
    parser.addoption("--device", action="store_true", help="Enable real Android tests")
    parser.addoption("--app-config", default=str(ROOT / "config/android.yaml"))


def pytest_configure(config):
    run = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:8]
    selected = config.getoption("--artifact-dir")
    config.artifact_dir = Path(selected).resolve() if selected else ROOT / "reports" / run
    config.artifact_dir.mkdir(parents=True, exist_ok=True)
    if not config.option.htmlpath:
        config.option.htmlpath = str(config.artifact_dir / "report.html")
    config.option.self_contained_html = True
    config.option.log_file = str(config.artifact_dir / "run.log")


def pytest_collection_modifyitems(config, items):
    if config.getoption('--capture-first'):
        order = {
            'test_flow_target_connection': 0,
            'test_flow_short_recording': 1,
            'test_flow_parameter_write_restore': 2,
            'test_flow_search_and_reset': 3,
            'test_flow_filters': 4,
            'test_flow_task_statistics': 5,
            'test_flow_about_and_log_export': 6,
            'test_flow_language_restore': 7,
            'test_flow_upload_and_duplicate_guard': 8,
        }
        def priority(item):
            if item.path.name == 'test_config.py':
                return -1
            return order.get(item.originalname, 9)
        items.sort(key=priority)
    if not config.getoption("--device"):
        for item in items:
            if "device" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="Enable with --device"))


@pytest.fixture(scope="session")
def app_config(pytestconfig):
    return load_config(pytestconfig.getoption("--app-config"))


@pytest.fixture(scope='session', autouse=True)
def release_gate(pytestconfig):
    expected = pytestconfig.getoption('--release-230-build')
    if pytestconfig.getoption('--release-230'):
        if expected not in (None, 111):
            pytest.fail('--release-230 is the legacy 111 gate; select only one build')
        expected = 111
    if expected is not None and pytestconfig.getoption('--device'):
        import os
        import json
        from framework.release_gate import verify_release
        evidence = verify_release(os.environ.get('ANDROID_UDID', ''), expected_code=expected)
        (pytestconfig.artifact_dir / 'release.json').write_text(
            json.dumps(evidence, indent=2), encoding='utf-8')


@pytest.fixture
def driver(app_config):
    from appium import webdriver
    from appium.options.android import UiAutomator2Options
    from appium.webdriver.client_config import AppiumClientConfig
    session = webdriver.Remote(app_config["server_url"],
        options=UiAutomator2Options().load_capabilities(app_config["capabilities"]),
        client_config=AppiumClientConfig(remote_server_addr=app_config["server_url"],timeout=45,init_args_for_pool_manager={"init_args_for_pool_manager":{"retries":0}}))
    session.implicitly_wait(0)
    session.update_settings({"waitForIdleTimeout":0,"waitForSelectorTimeout":0})
    if app_config['capabilities'].get('appium:autoLaunch') is False:
        session.activate_app(app_config['capabilities']['appium:appPackage'])
    try:
        yield session
    finally:
        session.quit()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    session = item.funcargs.get("driver")
    if not report.failed or session is None:
        return
    # Never persist login inputs or log pages as failure evidence.
    try:
        import xml.etree.ElementTree as ET
        tree=ET.fromstring(session.page_source)
        nodes=list(tree.iter())
        labels=' '.join(n.get('text','')+' '+n.get('content-desc','') for n in nodes)
        if any(n.get('password')=='true' or n.get('class')=='android.widget.EditText' for n in nodes) or '设备日志' in labels:
            report.sections.append(('Evidence','Sensitive page: screenshot/XML omitted'))
            return
    except Exception:
        report.sections.append(('Evidence','Page sensitivity unknown: screenshot/XML omitted'))
        return
    stem = hashlib.sha256(item.nodeid.encode()).hexdigest()[:16] + "_" + report.when
    folder = item.config.artifact_dir
    for suffix, capture in [(".png", lambda p: session.save_screenshot(str(p))),
                            (".xml", lambda p: p.write_text(session.page_source, encoding="utf-8"))]:
        try:
            capture(folder / (stem + suffix))
        except Exception:
            log.exception("Failed to capture %s evidence", suffix)
    report.sections.append(("Evidence", str(folder / stem)))

@pytest.fixture
def livflow_ui(driver, app_config):
    from framework.livflow_appium import AppiumUI
    return AppiumUI(app_config["capabilities"]["appium:udid"], driver)

"""Read Android UI snapshots with a bounded retry for transport timeouts."""
import xml.etree.ElementTree as ET

from selenium.common.exceptions import WebDriverException


def read_page_tree(driver):
    try:
        source = driver.page_source
    except WebDriverException as exc:
        message = (exc.msg or '').lower()
        if 'could not proxy command' not in message or 'timeout' not in message:
            raise
        source = driver.page_source
    return ET.fromstring(source)

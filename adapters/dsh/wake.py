"""Open DeepSeek Harness when a new Bluebell message is waiting."""

import logging
import os

from ..desktop_wake import watch_inbox
from ..runtime import config_for, launch
from .windows import is_process_running


LOG = logging.getLogger(__name__)


def running(process_name):
    if not process_name or os.name != "nt":
        return False
    try:
        return is_process_running(process_name)
    except OSError as error:
        LOG.warning("无法检查 dsh 进程，尝试打开应用：%s", error)
        return False


def watch(latest_unread, changes):
    try:
        config = config_for("dsh")
    except (OSError, ValueError, KeyError) as error:
        LOG.warning("无法读取 dsh 启动配置：%s", error)
        return
    if not config.get("auto_launch", True):
        return

    def wake():
        if not running(config.get("process_name")):
            launch(config)

    watch_inbox("dsh", latest_unread, changes, wake)

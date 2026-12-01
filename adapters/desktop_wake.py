"""Watch a desktop agent's unread messages and request a launch when needed."""

import logging
import sqlite3
import subprocess

from shared.settings import Problem, enabled_agents


LOG = logging.getLogger(__name__)


def watch_inbox(account, latest_unread, changes, wake):
    handled = 0
    last_error = None
    version = changes.version(account)
    while version is not None:
        retry_after = None
        try:
            pending = latest_unread() if account in enabled_agents() else 0
            if pending > handled:
                wake()
                handled = pending
            last_error = None
        except (OSError, Problem, sqlite3.Error, subprocess.SubprocessError) as error:
            if str(error) != last_error:
                LOG.warning("Bluebell 暂未能打开 %s：%s", account, error)
                last_error = str(error)
            retry_after = 4
        version = changes.wait(account, version, timeout=retry_after)

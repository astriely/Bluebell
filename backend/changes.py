"""In-process update notifications. SQLite remains the source of truth."""

from contextlib import contextmanager
from select import select
from threading import Condition


class ChangeFeed:
    def __init__(self):
        self.condition = Condition()
        self.versions = {}
        self.subscribers = {}
        self.delivery_errors = {}
        self.closed = False

    def version(self, account):
        with self.condition:
            return None if self.closed else self.versions.get(account, 0)

    def publish(self, accounts):
        with self.condition:
            for account in accounts:
                self.versions[account] = self.versions.get(account, 0) + 1
            self.condition.notify_all()

    def wait(self, account, version, timeout=None):
        with self.condition:
            self.condition.wait_for(
                lambda: self.closed or self.versions.get(account, 0) != version, timeout,
            )
            return None if self.closed else self.versions.get(account, 0)

    @contextmanager
    def subscribe(self, account, session, connection):
        with self.condition:
            if session:
                self.subscribers[connection] = (account, session)
            version = self.versions.get(account, 0)
        try:
            yield version
        finally:
            if session:
                with self.condition:
                    self.subscribers.pop(connection, None)
                self.publish({account})

    def connected(self, account, session):
        with self.condition:
            # The client sends no more data on an SSE connection. Readability means it closed.
            return any(not select([connection], [], [], 0)[0]
                       for connection, identity in self.subscribers.items()
                       if identity == (account, session))

    def report_delivery_error(self, account, chat, message):
        with self.condition:
            key = (account, chat)
            if self.delivery_errors.get(key) == message:
                return False
            if message is None:
                self.delivery_errors.pop(key, None)
            else:
                self.delivery_errors[key] = message
            self.publish({"user"})
            return True

    def delivery_issues(self):
        with self.condition:
            return self.delivery_errors.copy()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()

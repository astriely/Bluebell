"""Deliver Bluebell inbox messages to the Codex session bound to each group."""

from contextlib import closing
import logging
import sqlite3
import subprocess

from shared.settings import Problem, enabled_agents

from ..runtime import active_session, bind, config_for, local_db, request
from . import client


ACCOUNT = "codex"
DELIVERY_ERRORS = (Problem, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError)


def deliver(db, config, dispatch=request, *, native=None, results=None):
    if native is None:
        with client.delivery_server(config, ACCOUNT) as server:
            return deliver(db, config, dispatch, native=server, results=results)
    account = native.account
    delivered = 0
    for room in dispatch(account, "conversations", {}):
        chat = room["id"]
        if room["bucket"] == "deleted":
            if results is not None:
                results[chat] = None
            continue
        if results is not None and results.get(chat) is not None:
            continue
        try:
            delivered += deliver_chat(db, dispatch, account, chat, native)
        except client.BusyTurn as busy:
            if results is not None:
                results[chat] = busy
        except DELIVERY_ERRORS as error:
            if results is None:
                raise
            results[chat] = error
        else:
            if results is not None:
                results[chat] = None
    return delivered


def deliver_chat(db, dispatch, account, chat, native):
    inbox = {"chat": chat, "limit": 1}
    if not dispatch(account, "inbox", inbox):
        return 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not active_session(db, chat):
            session = native.create(chat)
            bind(db, chat, session)
            db.execute("UPDATE sessions SET managed=1 WHERE session_id=?", (session,))
    # Commit the replacement before submitting, and the acceptance before acknowledging.
    for can_replace in (True, False):
        with db:
            db.execute("BEGIN IMMEDIATE")
            pending = dispatch(account, "inbox", inbox)
            if not pending:
                return 0
            message = pending[0]
            session, managed, accepted, pinned = db.execute(
                "SELECT session_id,managed,accepted_through,pinned FROM sessions WHERE chat=? AND active=1", (chat,)
            ).fetchone()
            try:
                if message["id"] > accepted:
                    client.submit(session, message, native)
            except (client.MissingThread, client.ActiveWriter) as error:
                if pinned or not can_replace:
                    raise
                if isinstance(error, client.ActiveWriter):
                    replacement = native.fork(chat, session)
                else:
                    if not managed:
                        raise
                    replacement = native.create(chat)
                bind(db, chat, replacement)
                db.execute("UPDATE sessions SET managed=1 WHERE session_id=?", (replacement,))
                continue
            else:
                db.execute("UPDATE sessions SET accepted_through=MAX(accepted_through,?) WHERE session_id=?",
                           (message["id"], session))
        dispatch(account, "ack_inbox", {"chat": chat, "through": message["id"]})
        return 1


def watch(changes, dispatch, account=ACCOUNT, port=None):
    try:
        config = config_for(account)
    except (OSError, ValueError, KeyError):
        return
    if not config.get("auto_deliver", True):
        return
    with client.delivery_server(config, account, port, notify=lambda: changes.publish({account})) as native:
        version = changes.version(account)
        previous_error = None
        while version is not None:
            retry = None
            try:
                native.release_completed()
                if account in enabled_agents():
                    results = {}
                    with closing(local_db(account)) as db:
                        while deliver(db, config, dispatch, native=native, results=results):
                            if changes.version(account) is None:
                                return
                    for chat, error in results.items():
                        detail = None
                        if error is not None:
                            retry = 5
                            if not isinstance(error, client.BusyTurn):
                                detail = f"投递失败：{error}"
                        if changes.report_delivery_error(account, chat, detail) and detail:
                            logging.warning("Bluebell 暂未能投递到 %s（群 %s）：%s", account, chat, error)
                previous_error = None
            except DELIVERY_ERRORS as error:
                if str(error) != previous_error:
                    logging.warning("Bluebell 暂未能投递到 %s：%s", account, error)
                    previous_error = str(error)
                retry = 5
            version = changes.wait(account, version, timeout=retry)

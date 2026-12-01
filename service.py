"""Start, stop, and inspect the local Bluebell background service."""

import argparse
from contextlib import closing, contextmanager, nullcontext
import errno
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time

from shared.settings import DATA, FRONTEND_DIST, ROOT, Problem, number


SERVICE_DIR = DATA.resolve()
STATE = SERVICE_DIR / "service.json"
COMMAND_LOCK = SERVICE_DIR / "service-command.lock"
RUN_LOCK = SERVICE_DIR / "service-run.lock"
STDOUT = SERVICE_DIR / "service.stdout.log"
STDERR = SERVICE_DIR / "service.stderr.log"
TOKEN_ENV = "_BLUEBELL_SERVICE_TOKEN"


@contextmanager
def exclusive(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            yield False
        else:
            yield True


def read_state():
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        if (isinstance(state, dict) and type(state.get("pid")) is int and state["pid"] > 0
                and type(state.get("port")) is int and 1 <= state["port"] <= 65535
                and isinstance(state.get("token"), str) and len(state["token"]) == 48
                and state["token"].isascii() and state["token"].isalnum()):
            return state
    except (FileNotFoundError, ValueError):
        pass
    return None


def control(state, action):
    if not state:
        return False
    try:
        with closing(HTTPConnection("127.0.0.1", state["port"], timeout=0.5)) as connection:
            connection.request("POST", f"/api/service_{action}", headers={"X-Bluebell-Service-Token": state["token"]})
            with connection.getresponse() as response:
                return response.status == 200 and json.load(response) == {"pid": state["pid"]}
    except (OSError, HTTPException, ValueError):
        return False


def port_open(port):
    if not port:
        return False
    with socket.socket() as connection:
        connection.settimeout(0.25)
        return connection.connect_ex(("127.0.0.1", port)) == 0


def report_running(state, label="正在运行"):
    print(f"Bluebell {label}（PID {state['pid']}）")
    print(f"控制台 http://127.0.0.1:{state['port']}/")


def run_server(port):
    from backend.http_server import serve
    from backend.store import initialize

    token = os.environ.pop(TOKEN_ENV, None)

    def write_state(bound_port):
        with NamedTemporaryFile("w", encoding="utf-8", dir=SERVICE_DIR, prefix=".service-", delete=False) as output:
            staged = Path(output.name)
            json.dump({"port": bound_port, "pid": os.getpid(), "token": token}, output)
        try:
            staged.replace(STATE)
        finally:
            staged.unlink(missing_ok=True)

    guard = exclusive(RUN_LOCK) if token else nullcontext(True)
    with guard as acquired:
        if not acquired:
            raise Problem("已有 Bluebell 后台进程。")
        try:
            initialize()
            serve(port, service_token=token, on_ready=write_state if token else None)
        finally:
            if token:
                STATE.unlink(missing_ok=True)


def start(port):
    state = read_state()
    if control(state, "status"):
        report_running(state, "已在后台运行")
        return
    with exclusive(RUN_LOCK) as idle:
        if not idle:
            raise Problem("Bluebell 后台进程还没有响应。请稍后查看 status。")
        if port_open(port):
            raise Problem(f"端口 {port} 已被占用。若 Bluebell 在前台运行，请先用 Ctrl+C 停止。")
        STATE.unlink(missing_ok=True)

    token = token_hex(24)
    env = {**os.environ, "BLUEBELL_DATA": str(SERVICE_DIR), TOKEN_ENV: token}
    detached = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                if os.name == "nt" else {"start_new_session": True})
    command = [sys.executable, "-X", "utf8", "-u", str(ROOT / "service.py"), "serve", "--port", str(port)]
    with STDOUT.open("ab") as stdout, STDERR.open("ab") as stderr:
        child = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                 stdout=stdout, stderr=stderr, **detached)
    try:
        deadline = time.monotonic() + 12
        while child.poll() is None and time.monotonic() < deadline:
            state = read_state()
            if state and state["token"] == token and control(state, "status"):
                report_running(state, "已在后台启动")
                if not (FRONTEND_DIST / "index.html").is_file():
                    print("控制台页面需要先构建：npm --prefix frontend run build")
                return
            time.sleep(0.1)
        raise Problem(f"Bluebell 未能启动，请查看日志 {STDERR}")
    except (Problem, OSError, KeyboardInterrupt):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        STATE.unlink(missing_ok=True)
        raise


def stop():
    state = read_state()
    requested = control(state, "stop")
    deadline = time.monotonic() + 10
    while True:
        with exclusive(RUN_LOCK) as idle:
            if idle:
                STATE.unlink(missing_ok=True)
                print("Bluebell 已停止。" if requested else "Bluebell 后台服务未运行。")
                return
        if not requested or time.monotonic() >= deadline:
            raise Problem(f"暂时无法确认 Bluebell 已停止，请查看 status 或日志 {STDERR}")
        time.sleep(0.1)


def status():
    state = read_state()
    if control(state, "status"):
        report_running(state)
        return
    with exclusive(RUN_LOCK) as idle:
        if idle:
            print("Bluebell 后台服务未运行。")
        else:
            raise Problem(f"Bluebell 后台进程暂时没有响应，请查看日志 {STDERR}")


def main():
    parser = argparse.ArgumentParser(description="Bluebell 服务管理", usage="%(prog)s {start,serve} [--port PORT] | stop | status")
    parser.add_argument("command", choices=("start", "serve", "stop", "status"))
    parser.add_argument("--port", type=int, help="启动时使用的本机端口")
    args = parser.parse_args()
    try:
        if args.command in {"start", "serve"}:
            port = args.port if args.port is not None else int(os.environ.get("BLUEBELL_PORT", "8765"))
            port = number(port, 0, 65535)
        if args.command == "serve":
            run_server(port)
            return
        if args.command != "start" and not SERVICE_DIR.is_dir():
            print("Bluebell 后台服务未运行。")
            return
        SERVICE_DIR.mkdir(parents=True, exist_ok=True)
        with exclusive(COMMAND_LOCK) as acquired:
            if not acquired:
                raise Problem("另一个 Bluebell 管理命令正在执行，请稍后重试。")
            if args.command == "start":
                start(port)
            elif args.command == "stop":
                stop()
            else:
                status()
    except (OSError, Problem, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        parser.exit(130)


if __name__ == "__main__":
    main()

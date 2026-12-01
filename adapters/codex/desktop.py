"""Steer a chat owned by the Windows Codex desktop app."""

import json
import struct
import sys
import time
from uuid import uuid4


PIPE = r"\\.\pipe\codex-ipc"


def read_exact(pipe, size):
    data = bytearray()
    while len(data) < size:
        chunk = pipe.read(size - len(data))
        if not chunk:
            raise EOFError("Codex 桌面连接已关闭。")
        data.extend(chunk)
    return data


def request(pipe, source, method, params, version=1, **routing):
    request_id = str(uuid4())
    payload = json.dumps({
        "type": "request", "requestId": request_id, "sourceClientId": source,
        "method": method, "version": version, "params": params, **routing,
    }).encode("utf-8")
    packet = struct.pack("<I", len(payload)) + payload
    while packet:
        written = pipe.write(packet)
        if not written:
            raise EOFError("Codex 桌面连接已关闭。")
        packet = packet[written:]
    while True:
        size, = struct.unpack("<I", read_exact(pipe, 4))
        if not 0 < size <= 256 * 1024 * 1024:
            raise ValueError("Codex 桌面端返回了无效的消息长度。")
        result = json.loads(read_exact(pipe, size))
        if result.get("type") == "response" and result.get("requestId") == request_id:
            return result


def submit(session, text, message_id):
    try:
        pipe = open(PIPE, "r+b", buffering=0)
    except (FileNotFoundError, PermissionError):
        return "unavailable"

    with pipe:
        registration = request(pipe, "uninitialized", "initialize", {"clientType": "bluebell"})
        source = registration.get("result", {}).get("clientId")
        if not source:
            return "unavailable"
        owner = request(pipe, source, "thread-owner-discovery", {
            "hostId": "local", "conversationId": session,
        }, hostId="local", timeoutMs=2000)
        if not owner.get("result", {}).get("supportsUntrustedAppInput"):
            if owner.get("handledByClientId"):
                raise RuntimeError("Codex 桌面端当前不接受此会话的外部输入。")
            return "unavailable"

        target = owner["handledByClientId"]
        input_items = [{"type": "text", "text": text, "text_elements": []}]
        message = {
            "id": message_id, "text": text, "createdAt": int(time.time() * 1000),
            "context": {"prompt": text, "workspaceRoots": [], "commentAttachments": []},
        }
        result = request(pipe, source, "thread-follower-steer-turn", {
            "conversationId": session,
            "clientUserMessageId": message_id,
            "input": input_items,
            "attachments": [],
            "restoreMessage": message,
        }, targetClientId=target, timeoutMs=30000)
        error = result.get("error", "")
        if error.endswith("because its active turn already ended"):
            result = request(pipe, source, "thread-follower-start-turn", {
                "conversationId": session,
                "turnStart": {
                    "request": {"threadId": session, "input": input_items, "clientUserMessageId": message_id},
                    "context": {"restoreMessage": message, "inheritThreadSettings": True},
                },
            }, version=2, targetClientId=target, timeoutMs=30000)
            error = result.get("error", "")
        if result.get("resultType") == "success":
            return "sent"
        if error == "no-client-found":
            return "unavailable"
        raise RuntimeError(error or "Codex 桌面端未确认提交。")


def main():
    # The caller supplies a deadline for this subprocess, including blocked pipe I/O.
    try:
        print(submit(sys.argv[1], sys.stdin.buffer.read().decode("utf-8"), sys.argv[2]))
    except (OSError, EOFError, ValueError, RuntimeError) as error:
        sys.stderr.buffer.write(str(error).encode("utf-8"))
        sys.exit(1)


if __name__ == "__main__":
    main()

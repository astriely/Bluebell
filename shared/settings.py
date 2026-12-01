"""Project paths, account identifiers, and common validation."""

from contextlib import suppress
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock


ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("BLUEBELL_DATA", ROOT / ".bluebell"))
FRONTEND_DIST = ROOT / "frontend" / "dist"
AGENTS = {
    "antigravity": "Google Antigravity",
    "codex": "Codex",
    "codex-vscode": "Codex (VS Code)",
    "claude-code": "Claude Code",
    "claude-desktop": "Claude Desktop",
    "dsh": "DeepSeek Harness",
}
AGENT_CONFIG_LOCK = Lock()


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def read_enabled_agents(path):
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset(AGENTS)
    except (OSError, ValueError) as error:
        raise Problem(f"无法读取 Agent 配置 {path}：{error}", 500) from error
    enabled = config.get("enabled_agents") if isinstance(config, dict) else None
    if not isinstance(enabled, list) or any(not isinstance(agent, str) or agent not in AGENTS for agent in enabled):
        raise Problem(f"{path} 的 enabled_agents 必须是 Agent ID 列表。可选：{', '.join(AGENTS)}。", 500)
    return frozenset(enabled)


def enabled_agents():
    with AGENT_CONFIG_LOCK:
        return read_enabled_agents(DATA / "agents.json")


def set_agent_enabled(agent, enabled):
    if not isinstance(agent, str) or agent not in AGENTS or type(enabled) is not bool:
        raise Problem("请选择有效的 Agent 和启用状态。")
    path = DATA / "agents.json"
    with AGENT_CONFIG_LOCK:
        current = set(read_enabled_agents(path))
        if (agent in current) == enabled:
            return False
        if enabled:
            current.add(agent)
        else:
            current.remove(agent)
        config = {"enabled_agents": [key for key in AGENTS if key in current]}
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                    prefix=f".{path.name}.", delete=False) as output:
                temporary = Path(output.name)
                output.write(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
            temporary.replace(path)
        except OSError as error:
            raise Problem(f"无法保存 Agent 配置 {path}：{error}", 500) from error
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
        return True


def require_enabled_agent(agent):
    if agent in AGENTS and agent not in enabled_agents():
        raise Problem(f"Bluebell 已禁用 Agent {agent}。", 403)


def string(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise Problem(f"请输入 1–{maximum} 个字符。")
    return value.strip()


def number(value, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise Problem("数字参数超出范围。")
    return value

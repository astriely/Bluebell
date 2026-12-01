"""Find the native clients used by the local delivery adapters."""

import os
from pathlib import Path
import platform
import re
import shutil

from shared.settings import Problem


def version(path):
    return tuple(int(part) for part in re.findall(r"\d+", path.name))


def extension_binary(extension, relative):
    directories = [Path.home() / edition / "extensions" for edition in (".vscode", ".vscode-insiders")]
    if portable := os.environ.get("VSCODE_PORTABLE"):
        directories.insert(0, Path(portable) / "extensions")
    for directory in directories:
        for install in sorted(directory.glob(f"{extension}-*"), key=version, reverse=True):
            if (install / relative).is_file():
                return str(install / relative)
    return None


def cli_command(config, account):
    configured = config.get("cli")
    if configured and configured != ["codex"]:
        return configured
    binary = None
    if account == "claude-code":
        name = "claude.exe" if os.name == "nt" else "claude"
        binary = shutil.which("claude") or extension_binary("anthropic.claude-code", "resources/native-binary/" + name)
    elif account == "codex-vscode":
        system = platform.system().lower()
        machine = platform.machine().lower()
        machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
        name = "codex.exe" if os.name == "nt" else "codex"
        binary = extension_binary("openai.chatgpt", f"bin/{system}-{machine}/{name}")
    if not binary and account in {"codex", "codex-vscode"}:
        binary = shutil.which("codex")
        if not binary and os.name == "nt" and (program_files := os.environ.get("ProgramFiles")):
            apps = Path(program_files) / "WindowsApps"
            for install in sorted(apps.glob("OpenAI.Codex_*"), key=version, reverse=True):
                executable = install / "app/resources/codex.exe"
                if executable.is_file():
                    binary = str(executable)
                    break
    if not binary:
        raise Problem(f"找不到 {account} 的命令行程序。可以在 Bluebell 的 clients.json 中设置 cli。", 503)
    return [binary]

"""Read-only discovery of the supported clients on the local computer."""

import json
import os
from pathlib import Path
from shutil import which
import sys

from adapters.antigravity import desktop_command as antigravity_desktop


def windows_application_names():
    import winreg

    def subkeys(hive, path):
        try:
            with winreg.OpenKey(hive, path) as key:
                for index in range(winreg.QueryInfoKey(key)[0]):
                    yield winreg.EnumKey(key, index)
        except OSError:
            return

    package_registry = (
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    )
    names = {name.casefold() for name in subkeys(winreg.HKEY_CURRENT_USER, package_registry)}
    uninstall = r"Microsoft\Windows\CurrentVersion\Uninstall"
    for hive, registry_path in (
        (winreg.HKEY_CURRENT_USER, "Software\\" + uninstall),
        (winreg.HKEY_LOCAL_MACHINE, "Software\\" + uninstall),
        (winreg.HKEY_LOCAL_MACHINE, "Software\\WOW6432Node\\" + uninstall),
    ):
        for entry in subkeys(hive, registry_path):
            try:
                with winreg.OpenKey(hive, registry_path + "\\" + entry) as key:
                    name, _ = winreg.QueryValueEx(key, "DisplayName")
                if isinstance(name, str):
                    names.add(name.casefold())
            except OSError:
                continue
    for location in ("APPDATA", "ProgramData"):
        if directory := os.environ.get(location):
            programs = Path(directory) / "Microsoft/Windows/Start Menu/Programs"
            names.update(path.stem.casefold() for path in programs.rglob("*.lnk"))
    return names


def application_names(home):
    if sys.platform == "win32":
        return windows_application_names()
    if sys.platform == "darwin":
        return {path.stem.casefold() for directory in (Path("/Applications"), home / "Applications")
                for path in directory.glob("*.app") if path.is_dir()}
    return set()


def installed_extensions(directory):
    try:
        obsolete = json.loads((directory / ".obsolete").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        obsolete = {}
    if not isinstance(obsolete, dict):
        obsolete = {}
    for identifier in ("openai.chatgpt", "anthropic.claude-code"):
        if any((path / "package.json").is_file() and path.name not in obsolete
               for path in directory.glob(f"{identifier}-*")):
            yield identifier


def detect_agents():
    home = Path.home()
    apps = application_names(home)
    detected = set()
    if antigravity_desktop(home) or {"antigravity", "google antigravity"} & apps:
        detected.add("antigravity")
    if which("codex") or "codex" in apps or any(app.startswith("openai.codex_") for app in apps):
        detected.add("codex")
    if {"claude", "claude desktop"} & apps or any(app.startswith("claude_") for app in apps):
        detected.add("claude-desktop")
    if which("dsh") or "deepseek harness" in apps:
        detected.add("dsh")
    if which("claude") or (home / ".local/bin/claude").is_file() or (home / ".local/bin/claude.exe").is_file():
        detected.add("claude-code")
    vscode_installed = any(name.startswith(("visual studio code", "microsoft visual studio code")) for name in apps)
    if vscode_installed or which("code") or which("code-insiders"):
        directories = [home / edition / "extensions" for edition in (".vscode", ".vscode-insiders")]
        if portable := os.environ.get("VSCODE_PORTABLE"):
            directories.append(Path(portable) / "extensions")
        extensions = {extension for directory in directories for extension in installed_extensions(directory)}
        if "openai.chatgpt" in extensions:
            detected.add("codex-vscode")
        if "anthropic.claude-code" in extensions:
            detected.add("claude-code")
    return detected

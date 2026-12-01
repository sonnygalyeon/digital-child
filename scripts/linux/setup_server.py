#!/usr/bin/env python3
"""Prepare a headless environment and a systemd user unit; do not start services."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def systemd_quote(value: str) -> str:
    if any(ord(c) < 32 for c in value):
        raise ValueError("Пути не должны содержать управляющие символы.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def environment_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def main() -> int:
    if sys.platform != "linux" or os.getuid() == 0:
        print("Запустите скрипт в Linux от обычного пользователя, без sudo.", file=sys.stderr)
        return 1
    uv = shutil.which("uv")
    if uv is None:
        print("Установите uv по инструкции: https://docs.astral.sh/uv/getting-started/installation/")
        return 1
    configuration = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    environment = configuration / "digital-child" / "server.env"
    database = data / "digital-child" / "digital_child.db"
    unit = configuration / "systemd/user/digital-child.service"
    executable = ROOT / ".venv-server/bin/digital-child"
    # Validate paths before installing packages or creating configuration.
    for path in (ROOT, environment, database, executable):
        systemd_quote(str(path))
    process_environment = os.environ.copy()
    process_environment["UV_PROJECT_ENVIRONMENT"] = str(ROOT / ".venv-server")
    subprocess.run(
        [uv, "sync", "--project", str(ROOT), "--locked", "--no-dev", "--python", "3.12"],
        env=process_environment,
        check=True,
    )
    environment.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Preserve credentials and settings across repeated setup.
    if not environment.exists():
        fd = os.open(environment, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(
                "# Private server settings. Give the Pi only DIGITAL_CHILD_API_TOKEN.\n"
                f"DIGITAL_CHILD_API_TOKEN={secrets.token_urlsafe(32)}\n"
                f"DIGITAL_CHILD_OPERATOR_TOKEN={secrets.token_urlsafe(32)}\n"
                f"DIGITAL_CHILD_DB={environment_quote(str(database))}\n"
                "# LLM settings may be configured here or in the project .env.\n"
            )
    unit.parent.mkdir(parents=True, exist_ok=True)
    command = systemd_quote(str(executable)).replace("$", "$$")
    unit.write_text(
        "[Unit]\nDescription=Digital Child headless server\n"
        "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
        "[Service]\nType=simple\n"
        f"WorkingDirectory={systemd_quote(str(ROOT))}\n"
        f"EnvironmentFile={systemd_quote(str(environment))}\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        f"ExecStart={command} serve --host 127.0.0.1 --port 8000\n"
        "Restart=on-failure\nRestartSec=5\nTimeoutStopSec=45\n"
        "UMask=0077\nNoNewPrivileges=true\n\n"
        "[Install]\nWantedBy=default.target\n",
        encoding="utf-8",
    )
    print("Подготовлено отдельное окружение .venv-server без Qt и dev-зависимостей.")
    print("Настройки (токены не выводятся):", environment)
    print("Новая база:", database)
    print("Для существующей личности задайте в server.env путь к её базе.")
    print("Unit:", unit)
    print("Запуск: systemctl --user daemon-reload && systemctl --user enable --now digital-child")
    print("Сервер слушает 127.0.0.1:8000. Для подключения используйте SSH-туннель.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Не удалось подготовить сервер: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

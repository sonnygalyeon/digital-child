#!/usr/bin/env python3
"""Standalone thin terminal client: Python 3.10+, standard library only.

This file may be copied to a Raspberry Pi without installing digital-child.
It deliberately imports no application modules and creates no local agent or DB.
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
HELP = (
    "/help — команды; /identity — личность; /state — состояние; /goals — цели;\n"
    "/history [1–100] — история, включая самостоятельные реплики; /quit — выход.\n"
    "Остальной текст отправляется агенту. Команды локального оператора недоступны."
)


class RemoteError(Exception):
    """An actionable transport/configuration error without exposing credentials."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise RemoteError("Сервер перенаправляет запрос. Укажите конечный URL в настройках.")


def safe_text(value: object) -> str:
    """Keep remote content from issuing terminal control commands."""
    return "".join(c for c in str(value) if c in "\n\t" or (c.isprintable()))


def config_path() -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return root / "digital-child" / "remote.json"


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        if path.stat().st_size > 16_384:
            raise RemoteError("Файл настроек слишком большой.")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RemoteError("Не удалось прочитать JSON настроек клиента.") from exc
    if not isinstance(data, dict):
        raise RemoteError("Настройки клиента должны быть JSON-объектом.")
    return data


def save_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary: str | None = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".remote-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def validate_url(url: str, allow_http: bool) -> str:
    try:
        parsed = urlsplit(url)
        # Accessing port also checks malformed or out-of-range values.
        _ = parsed.port
    except ValueError as exc:
        raise RemoteError("Некорректный адрес сервера.") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(c.isspace() or not c.isprintable() for c in url)
    ):
        raise RemoteError("Нужен HTTP(S) URL без логина, пароля, query и fragment.")
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = parsed.hostname.lower() == "localhost"
    if parsed.scheme == "http" and not loopback and not allow_http:
        raise RemoteError(
            "Для удалённого адреса используйте HTTPS или SSH-туннель. "
            "В доверенной локальной сети HTTP можно включить через --allow-http."
        )
    return url.rstrip("/")


class RemoteClient:
    def __init__(
        self, url: str, token: str, person_id: str, timeout: float, *, allow_http: bool = False
    ) -> None:
        self.url = validate_url(url, allow_http)
        invalid_token = (
            len(token) > 4096
            or not token.isascii()
            or not token.isprintable()
            or any(c.isspace() for c in token)
        )
        if not token or invalid_token:
            raise RemoteError(
                "Задайте ASCII-токен API без пробелов через --configure или окружение."
            )
        if (
            not person_id.strip()
            or len(person_id) > 200
            or "/" in person_id
            or person_id in {".", ".."}
            or not person_id.isprintable()
        ):
            raise RemoteError("person_id: 1–200 печатных символов без '/', кроме '.' и '..'.")
        if not math.isfinite(timeout) or timeout < 1:
            raise RemoteError("Таймаут должен быть конечным числом не меньше секунды.")
        self.person_id = person_id
        self.timeout = timeout
        self._token = token
        self._opener = build_opener(NoRedirect())

    def request(self, path: str, payload: dict[str, object] | None = None) -> Any:
        data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        request = Request(
            self.url + path,
            data=data,
            headers={
                "Authorization": "Bearer " + self._token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="POST" if payload is not None else "GET",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise RemoteError("Ответ сервера превышает лимит клиента (4 MiB).")
            return json.loads(raw)
        except HTTPError as exc:
            if exc.code in {401, 403}:
                raise RemoteError("Доступ запрещён: проверьте токен API.") from exc
            raise RemoteError(f"Сервер вернул HTTP {exc.code}.") from exc
        except (URLError, OSError, ValueError) as exc:
            message = "Не удалось получить ответ сервера. Проверьте сеть и адрес."
            if payload is not None:
                message += (
                    " Запрос мог выполниться: проверьте /history перед повторной отправкой."
                )
            raise RemoteError(message) from exc

    def handle(self, text: str) -> str:
        if text == "/help":
            return HELP
        if text in {"/state", "/identity", "/goals"}:
            return json.dumps(self.request("/v1" + text), ensure_ascii=False, indent=2)
        if text == "/history" or text.startswith("/history "):
            try:
                limit = int(text.split(maxsplit=1)[1]) if " " in text else 10
            except ValueError as exc:
                raise RemoteError("Используйте /history [число от 1 до 100].") from exc
            if not 1 <= limit <= 100:
                raise RemoteError("Допустимо от 1 до 100 сообщений.")
            messages = self.request(
                f"/v1/conversation/{quote(self.person_id, safe='')}?limit={limit}"
            )
            if not isinstance(messages, list):
                raise RemoteError("Некорректная история от сервера.")
            return "\n".join(
                f"{item.get('role', '?')}> {item.get('content', '')}"
                for item in messages
                if isinstance(item, dict)
            ) or "История пока пуста."
        if text.startswith("/"):
            return "Неизвестная команда. " + HELP
        if not text.strip() or len(text) > 50_000:
            raise RemoteError("Сообщение должно содержать 1–50000 символов.")
        result = self.request("/v1/interactions", {"text": text, "person_id": self.person_id})
        if not isinstance(result, dict) or not isinstance(result.get("response"), str):
            raise RemoteError("Некорректный ответ от сервера; проверьте /history.")
        return str(result["response"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Лёгкий удалённый клиент Digital Child")
    parser.add_argument("--config", type=Path, default=config_path())
    parser.add_argument("--url", help="Адрес сервера, например http://127.0.0.1:8000")
    parser.add_argument("--person-id", help="Постоянный ID собеседника")
    parser.add_argument("--timeout", type=float, default=300, help="Таймаут запроса, секунды")
    parser.add_argument("--allow-http", action="store_true", help="HTTP в доверенной LAN")
    parser.add_argument("--configure", action="store_true", help="Сохранить настройки и токен")
    parser.add_argument(
        "--message", help="Одно сообщение или команда вместо интерактивного чата"
    )
    args = parser.parse_args(argv)
    try:
        saved = load_config(args.config)
        url = args.url or os.environ.get("DIGITAL_CHILD_REMOTE_URL") or saved.get("url")
        person_id = (
            args.person_id
            or os.environ.get("DIGITAL_CHILD_REMOTE_PERSON_ID")
            or saved.get("person_id", "rpi-user")
        )
        token = os.environ.get("DIGITAL_CHILD_REMOTE_TOKEN") or saved.get("token", "")
        allow_http = args.allow_http or saved.get("allow_http") is True
        if not all(isinstance(value, str) for value in (url or "", person_id, token)):
            raise RemoteError("URL, токен и person_id в настройках должны быть строками.")
        if args.configure:
            url = input(f"URL [{url or 'http://127.0.0.1:8000'}]: ").strip() or url
            url = url or "http://127.0.0.1:8000"
            person_id = input(f"ID собеседника [{person_id}]: ").strip() or person_id
            token = getpass.getpass("Токен API (пусто — сохранить прежний): ").strip() or token
        client = RemoteClient(
            url or "http://127.0.0.1:8000", token, person_id, args.timeout, allow_http=allow_http
        )
        if args.configure:
            save_config(
                args.config,
                {
                    "url": client.url,
                    "person_id": person_id,
                    "token": token,
                    "allow_http": allow_http,
                },
            )
            print("Настройки сохранены. Токен хранится в файле с правами 0600.")
            return 0
        if args.message is not None:
            print(safe_text(client.handle(args.message)))
            return 0
        identity = client.request("/v1/identity")
        name = identity.get("display_name", "Агент") if isinstance(identity, dict) else "Агент"
        print(safe_text(f"Подключено: {name}. Собеседник: {person_id}. /help — команды."))
        while True:
            try:
                text = input("\nВы> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if text == "/quit":
                break
            if not text:
                continue
            try:
                print(safe_text(f"{name}> {client.handle(text)}"))
            except RemoteError as exc:
                print(safe_text(f"Ошибка: {exc}"), file=sys.stderr)
        return 0
    except (RemoteError, OSError) as exc:
        print(safe_text(f"Ошибка: {exc}"), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

"""Перевод работающей ВМ между режимами HTTPS: свой Caddy или общий прокси машины.

Режим задаёт .env (решение 177): builtin — профиль tls в COMPOSE_PROFILES, Caddy
am-system держит 80/443; external — без него, 80/443 держит общий прокси машины и
передаёт запросы шлюзу на 127.0.0.1:GATEWAY_PORT. vm_upgrade.py существующие строки
.env не трогает — это его правило, поэтому режим меняет отдельный скрипт:

- external — убирает tls из COMPOSE_PROFILES (другие профили остаются), с
  --gateway-port пишет GATEWAY_PORT; DOMAIN и ACME_EMAIL оставляет — для отката;
- builtin — возвращает tls; DOMAIN, если его нет, берёт из PUBLIC_URL, ACME_EMAIL —
  из --email.

Перед записью — копия .env.bak-<дата>-<время>, остальные строки не меняются,
повторный запуск ничего не меняет. Docker скрипт не трогает — печатает команды.
Только стандартная библиотека: хватит системного python3.

    python3 scripts/vm_proxy.py external [--gateway-port N]   # что изменится
    python3 scripts/vm_proxy.py external --apply              # изменить
    python3 scripts/vm_proxy.py builtin [--email ...] --apply
"""

from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

# Соседние скрипты: python3 scripts/vm_proxy.py кладёт их папку в sys.path.
from vm_config import (
    BUILTIN,
    DEFAULT_GATEWAY_PORT,
    EXTERNAL,
    PROXY_MODES,
    ROOT,
    ConfigError,
    check_port,
)
from vm_upgrade import check_machine, read_env

TLS = "tls"
STOP_CADDY = (
    f"docker compose --profile {TLS} stop {TLS} && docker compose --profile {TLS} rm -f {TLS}"
)


@dataclass(frozen=True)
class Switch:
    """Что меняется в .env и куда смотрит прокси после перевода."""

    changes: dict[str, str]
    old: dict[str, str]
    site: str
    port: str


def plan(env: dict[str, str], mode: str, *, port: int | None, email: str | None) -> Switch:
    """Новые значения строк .env для режима; пустой ``changes`` — менять нечего."""
    check_machine(env)
    profiles = [p.strip() for p in env.get("COMPOSE_PROFILES", "").split(",") if p.strip()]
    site = urlsplit(env["PUBLIC_URL"]).netloc
    changes: dict[str, str] = {}
    if mode == EXTERNAL and TLS in profiles:
        changes["COMPOSE_PROFILES"] = ",".join(p for p in profiles if p != TLS)
    if mode == BUILTIN:
        if TLS not in profiles:
            changes["COMPOSE_PROFILES"] = ",".join([*profiles, TLS])
        if not env.get("DOMAIN"):
            changes["DOMAIN"] = site
        if not env.get("ACME_EMAIL"):
            if not email:
                raise ConfigError(
                    "В .env нет ACME_EMAIL: передайте --email — на этот адрес Let's Encrypt "
                    "пришлёт напоминание о сертификате."
                )
            changes["ACME_EMAIL"] = email
    if port is not None and env.get("GATEWAY_PORT") != str(port):
        changes["GATEWAY_PORT"] = str(check_port(port))
    current = changes.get("GATEWAY_PORT") or env.get("GATEWAY_PORT") or str(DEFAULT_GATEWAY_PORT)
    return Switch(changes, {k: env.get(k, "") for k in changes}, site, current)


def rewrite(text: str, changes: dict[str, str], note: str) -> str:
    """Меняет строки KEY=… из ``changes``, недостающие дописывает; прочие — байт в байт."""
    lines = text.splitlines(keepends=True)
    done: set[str] = set()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in changes:
            ending = line[len(line.rstrip("\r\n")) :] or "\n"
            lines[index] = f"{key}={changes[key]}{ending}"
            done.add(key)
    added = [f"{key}={value}\n" for key, value in changes.items() if key not in done]
    if added:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += [f"# {note}\n", *added]
    return "".join(lines)


def switch(
    env_path: Path,
    mode: str,
    *,
    port: int | None,
    email: str | None,
    apply: bool,
    now: datetime,
) -> tuple[Switch, Path | None]:
    """План перевода; с ``apply`` — копия .env и запись. Возвращает план и путь копии."""
    if not env_path.exists():
        raise ConfigError(f"Нет {env_path}: скрипт — для машины, настроенной scripts/vm_config.py.")
    result = plan(read_env(env_path), mode, port=port, email=email)
    if not apply or not result.changes:
        return result, None
    backup = env_path.with_name(f"{env_path.name}.bak-{now:%Y%m%d-%H%M%S}")
    shutil.copy2(env_path, backup)
    # Байты, а не текст: переводы строк и всё, чего план не касается, остаются как были.
    text = env_path.read_bytes().decode("utf-8")
    note = f"Дописано scripts/vm_proxy.py {now:%Y-%m-%d}: режим HTTPS {mode}."
    env_path.write_bytes(rewrite(text, result.changes, note).encode("utf-8"))
    return result, backup


def next_steps(mode: str, result: Switch) -> list[str]:
    """Что сделать с Docker и прокси: скрипт их не трогает."""
    if mode == EXTERNAL:
        steps = [
            f"Остановите Caddy am-system: {STOP_CADDY}\n"
            "   С этого момента am-system снаружи недоступна.",
        ]
        if "GATEWAY_PORT" in result.changes:
            steps.append(f"Перенесите шлюз на 127.0.0.1:{result.port}: docker compose up -d")
        steps.append(f"Запустите общий прокси: сайт {result.site} → 127.0.0.1:{result.port}.")
        return steps
    return ["Остановите общий прокси: он держит 80 и 443.", "Запустите Caddy: docker compose up -d"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Режим HTTPS работающей ВМ: свой Caddy или общий прокси."
    )
    parser.add_argument(
        "mode", choices=PROXY_MODES, help="builtin — свой Caddy, external — общий прокси"
    )
    parser.add_argument("--gateway-port", type=int, help="порт шлюза на 127.0.0.1")
    parser.add_argument(
        "--email", help="для builtin, если в .env нет ACME_EMAIL: адрес для Let's Encrypt"
    )
    parser.add_argument("--apply", action="store_true", help="изменить, а не только показать")
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="файл .env машины")
    args = parser.parse_args(argv)
    try:
        result, backup = switch(
            args.env,
            args.mode,
            port=args.gateway_port,
            email=args.email,
            apply=args.apply,
            now=datetime.now(),
        )
    except ConfigError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    if not result.changes:
        print(f"В .env уже режим {args.mode} — менять нечего.")
        print("Если ещё не сделали:")
    else:
        print("Изменено в .env:" if args.apply else "Изменит в .env (запустите с --apply):")
        for key, value in result.changes.items():
            print(f" - {key}: {result.old[key] or '—'} → {value or '—'}")
        if backup is not None:
            print(f"Копия прежнего файла: {backup}")
        print("Дальше:" if args.apply else "После --apply:")
    for number, step in enumerate(next_steps(args.mode, result), start=1):
        print(f"{number}. {step}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

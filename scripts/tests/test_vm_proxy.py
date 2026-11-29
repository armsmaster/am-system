"""Перевод работающей ВМ между режимами HTTPS: свой Caddy или общий прокси (решение 177)."""

from __future__ import annotations

import importlib
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
REALM = SCRIPTS.parent / "infra" / "keycloak" / "realms" / "am-realm.json"
NOW = datetime(2026, 11, 28, 14, 25, 1)


def load(name: str) -> ModuleType:
    # Как при запуске python3 scripts/vm_proxy.py: соседи — по имени, один vm_config на всех.
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


vm = load("vm_config")
px = load("vm_proxy")


def machine(tmp_path: Path, proxy: str) -> Path:
    realms = tmp_path / "infra" / "keycloak" / "realms"
    realms.mkdir(parents=True)
    shutil.copy(REALM, realms / "am-realm.json")
    vm.build(
        "am.example.ru",
        "ops@example.ru",
        tmp_path,
        force=False,
        today=date(2026, 11, 9),
        proxy=proxy,
    )
    return tmp_path / ".env"


@pytest.fixture
def builtin(tmp_path: Path) -> Path:
    """.env машины со своим Caddy — как её собрал vm_config.py."""
    return machine(tmp_path, "builtin")


@pytest.fixture
def external(tmp_path: Path) -> Path:
    """.env машины за общим прокси: ни профиля tls, ни DOMAIN, ни ACME_EMAIL."""
    return machine(tmp_path, "external")


def values(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(".env.bak-*"))


def test_dry_run_changes_nothing(builtin: Path) -> None:
    before = builtin.read_bytes()

    result, backup = px.switch(builtin, "external", port=8090, email=None, apply=False, now=NOW)

    assert result.changes == {"COMPOSE_PROFILES": "", "GATEWAY_PORT": "8090"}
    assert result.old == {"COMPOSE_PROFILES": "tls", "GATEWAY_PORT": "8080"}
    assert backup is None
    assert builtin.read_bytes() == before
    assert backups(builtin) == []


def test_apply_changes_only_profiles_and_port_and_keeps_a_copy(builtin: Path) -> None:
    before = builtin.read_text(encoding="utf-8").splitlines()

    _, backup = px.switch(builtin, "external", port=8090, email=None, apply=True, now=NOW)

    after = builtin.read_text(encoding="utf-8").splitlines()
    changed = [(old, new) for old, new in zip(before, after, strict=True) if old != new]
    assert changed == [
        ("COMPOSE_PROFILES=tls", "COMPOSE_PROFILES="),
        ("GATEWAY_PORT=8080", "GATEWAY_PORT=8090"),
    ]
    # DOMAIN и ACME_EMAIL остаются: они понадобятся при откате.
    assert {k: values(builtin)[k] for k in ("DOMAIN", "ACME_EMAIL")} == {
        "DOMAIN": "am.example.ru",
        "ACME_EMAIL": "ops@example.ru",
    }
    assert backup == builtin.with_name(".env.bak-20261128-142501")
    assert backup.read_text(encoding="utf-8").splitlines() == before


def test_second_apply_has_nothing_to_change(
    builtin: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert px.main(["external", "--apply", "--env", str(builtin)]) == 0
    capsys.readouterr()
    first = builtin.read_bytes()

    assert px.main(["external", "--apply", "--env", str(builtin)]) == 0

    out = capsys.readouterr().out
    assert "В .env уже режим external — менять нечего." in out
    assert builtin.read_bytes() == first
    assert len(backups(builtin)) == 1


def test_other_profiles_stay(builtin: Path) -> None:
    text = builtin.read_text(encoding="utf-8").replace(
        "COMPOSE_PROFILES=tls", "COMPOSE_PROFILES=tls, monitoring"
    )
    builtin.write_text(text, encoding="utf-8")

    px.switch(builtin, "external", port=None, email=None, apply=True, now=NOW)
    assert values(builtin)["COMPOSE_PROFILES"] == "monitoring"

    px.switch(builtin, "builtin", port=None, email=None, apply=True, now=NOW.replace(second=2))
    assert values(builtin)["COMPOSE_PROFILES"] == "monitoring,tls"


def test_builtin_needs_an_email_when_the_file_has_none(external: Path) -> None:
    with pytest.raises(vm.ConfigError, match="нет ACME_EMAIL: передайте --email"):
        px.switch(external, "builtin", port=None, email=None, apply=True, now=NOW)
    assert backups(external) == []

    result, _ = px.switch(
        external, "builtin", port=None, email="ops@example.ru", apply=True, now=NOW
    )

    # Строк не было — дописаны в конец с пометкой; домен — из PUBLIC_URL.
    assert result.changes == {
        "COMPOSE_PROFILES": "tls",
        "DOMAIN": "am.example.ru",
        "ACME_EMAIL": "ops@example.ru",
    }
    tail = external.read_text(encoding="utf-8").splitlines()[-4:]
    assert tail == [
        "# Дописано scripts/vm_proxy.py 2026-11-28: режим HTTPS builtin.",
        "COMPOSE_PROFILES=tls",
        "DOMAIN=am.example.ru",
        "ACME_EMAIL=ops@example.ru",
    ]


def test_round_trip_returns_the_builtin_values(builtin: Path) -> None:
    original = values(builtin)

    px.switch(builtin, "external", port=None, email=None, apply=True, now=NOW)
    px.switch(builtin, "builtin", port=None, email=None, apply=True, now=NOW.replace(second=2))

    assert values(builtin) == original
    assert len(backups(builtin)) == 2


def test_refuses_a_development_env(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("GATEWAY_PORT=8090\n", encoding="utf-8")

    with pytest.raises(vm.ConfigError, match=r"Это не \.env виртуальной машины"):
        px.switch(path, "external", port=None, email=None, apply=True, now=NOW)
    assert path.read_text(encoding="utf-8") == "GATEWAY_PORT=8090\n"


def test_rewrite_keeps_line_endings_and_finishes_the_last_line() -> None:
    text = "# машина\r\nCOMPOSE_PROFILES=tls\r\nKEYCLOAK_MODE=start"

    result = px.rewrite(text, {"COMPOSE_PROFILES": "", "GATEWAY_PORT": "8090"}, "заметка")

    assert result == (
        "# машина\r\nCOMPOSE_PROFILES=\r\nKEYCLOAK_MODE=start\n# заметка\nGATEWAY_PORT=8090\n"
    )


def test_main_shows_the_plan_and_what_to_do_next(
    builtin: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert px.main(["external", "--gateway-port", "8090", "--env", str(builtin)]) == 0
    out = capsys.readouterr().out
    assert "Изменит в .env (запустите с --apply):" in out
    assert " - COMPOSE_PROFILES: tls → —" in out
    assert "После --apply:" in out

    assert px.main(["external", "--gateway-port", "8090", "--apply", "--env", str(builtin)]) == 0
    out = capsys.readouterr().out
    assert "Копия прежнего файла:" in out
    assert f"1. Остановите Caddy am-system: {px.STOP_CADDY}" in out
    assert "С этого момента am-system снаружи недоступна." in out
    assert "2. Перенесите шлюз на 127.0.0.1:8090: docker compose up -d" in out
    assert "3. Запустите общий прокси: сайт am.example.ru → 127.0.0.1:8090." in out

    assert px.main(["builtin", "--apply", "--env", str(builtin)]) == 0
    out = capsys.readouterr().out
    assert "1. Остановите общий прокси: он держит 80 и 443." in out
    assert "2. Запустите Caddy: docker compose up -d" in out


def test_main_explains_problems(builtin: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert px.main(["external", "--env", str(builtin.with_name("missing.env"))]) == 1
    assert "Ошибка: Нет " in capsys.readouterr().err

    assert px.main(["external", "--gateway-port", "80", "--env", str(builtin)]) == 1
    assert "Ошибка: Порт шлюза — число от 1024 до 65535" in capsys.readouterr().err


def test_builtin_machine_is_already_builtin(builtin: Path) -> None:
    result, backup = px.switch(builtin, "builtin", port=8080, email=None, apply=True, now=NOW)

    assert (result.changes, backup, result.port) == ({}, None, "8080")

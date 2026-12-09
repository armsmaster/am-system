"""Соседние сервисы: справочник, рыночные данные, портфели.

Справочник и рыночные данные `booking` читает под служебной учётной записью
am-booking. Портфели — с токеном пользователя: сервис портфелей отдаёт ровно
те портфели, что видит пользователь, и доступ проверяется в одном месте.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import httpx2

from am_common.app import Resources
from am_common.service_token import ServiceToken, ServiceTokenError, realm_token_url
from booking.roll import Mark
from booking.settings import BookingSettings
from booking.terms import InstrumentHistory

CACHE_SECONDS = 300.0


class ServiceUnavailableError(Exception):
    """Соседний сервис недоступен или ответил ошибкой."""

    def __init__(self, service: str, detail: str) -> None:
        super().__init__(f"{service}: {detail}")
        self.service = service


class _Client:
    service = ""

    def __init__(self, http: httpx2.AsyncClient, base_url: str) -> None:
        self._http = http
        self._base = base_url.rstrip("/")

    async def _get(
        self, path: str, authorization: str, *, missing_ok: bool = False, **params: str
    ) -> Any:
        try:
            response = await self._http.get(
                f"{self._base}{path}", params=params, headers={"Authorization": authorization}
            )
        except httpx2.HTTPError as exc:
            raise ServiceUnavailableError(self.service, str(exc)) from exc
        if missing_ok and response.status_code in {404, 422}:
            return None
        if response.is_error:
            raise ServiceUnavailableError(self.service, f"{response.status_code} for {path}")
        return response.json()


class _ServiceClient(_Client):
    """Запросы под служебной учётной записью."""

    def __init__(self, http: httpx2.AsyncClient, base_url: str, token: ServiceToken | None) -> None:
        super().__init__(http, base_url)
        self._token = token

    async def _service_get(self, path: str, *, missing_ok: bool = False, **params: str) -> Any:
        if self._token is None:
            raise ServiceUnavailableError(self.service, "service credentials are not configured")
        try:
            token = await self._token.get()
        except ServiceTokenError as exc:
            raise ServiceUnavailableError(self.service, str(exc)) from exc
        return await self._get(path, f"Bearer {token}", missing_ok=missing_ok, **params)


OFZ = "ofz_bond"  # тип бумаги ISS у ОФЗ


class RefdataClient(_ServiceClient):
    service = "refdata"

    def __init__(
        self,
        http: httpx2.AsyncClient,
        base_url: str,
        token: ServiceToken | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(http, base_url, token)
        self._clock = clock
        self._calendars: dict[int, tuple[float, dict[date, bool]]] = {}

    async def history(self, instrument_id: UUID) -> InstrumentHistory | None:
        """Бумага и все версии её условий; нет в справочнике — None."""
        found = await self._service_get(f"/instruments/{instrument_id}", missing_ok=True)
        if found is None:
            return None
        versions = []
        for header in found["versions"]:
            number = header["number"]
            version = (
                found["current"]
                if number == found["current"]["number"]
                else await self._service_get(f"/instruments/{instrument_id}/versions/{number}")
            )
            valid_from = version["valid_from"]
            versions.append(
                (None if valid_from is None else date.fromisoformat(valid_from), version["params"])
            )
        return InstrumentHistory(
            id=instrument_id,
            kind=found["kind"],
            secid=found["secid"],
            short_name=found["short_name"],
            versions=versions,
        )

    async def codes(self) -> dict[str, UUID]:
        """Бумаги справочника по коду: SECID и ISIN в верхнем регистре."""
        payload = cast(list[dict[str, Any]], await self._service_get("/instruments"))
        return {
            code.upper(): UUID(item["id"])
            for item in payload
            for code in (item["secid"], item["isin"])
            if code
        }

    async def ofz(self) -> set[UUID]:
        """ОФЗ справочника — по типу бумаги ISS: у них нет кредитного риска (решение 182)."""
        payload = cast(list[dict[str, Any]], await self._service_get("/instruments"))
        return {UUID(item["id"]) for item in payload if item.get("iss_type") == OFZ}

    async def kinds(self) -> dict[str, str]:
        """Вид бумаги по коду — SECID и ISIN в верхнем регистре: bond или fund_share."""
        payload = cast(list[dict[str, Any]], await self._service_get("/instruments"))
        return {
            code.upper(): item["kind"]
            for item in payload
            for code in (item["secid"], item["isin"])
            if code
        }

    async def calendar(self, year: int) -> dict[date, bool]:
        """Исключения торгового календаря за год; держим в памяти несколько минут."""
        cached = self._calendars.get(year)
        if cached is not None and self._clock() - cached[0] < CACHE_SECONDS:
            return cached[1]
        payload = await self._service_get(f"/calendar/{year}")
        exceptions = {date.fromisoformat(item["day"]): item["is_trading"] for item in payload}
        self._calendars[year] = (self._clock(), exceptions)
        return exceptions

    async def calendar_around(self, *days: date) -> dict[date, bool]:
        """Исключения за годы от первой даты до последней и соседние: даты расчётов
        уходят через Новый год, пересчёт идёт от начала истории фонда."""
        years = range(min(d.year for d in days) - 1, max(d.year for d in days) + 2)
        exceptions: dict[date, bool] = {}
        for year in years:
            exceptions |= await self.calendar(year)
        return exceptions


class MarketdataClient(_ServiceClient):
    service = "marketdata"

    async def on_date(self, instrument_id: UUID, what: str, day: date) -> Decimal | None:
        """НКД (``accrued-interest``) или номинал (``face-value``) на дату; нет — None."""
        found = await self._service_get(
            f"/instruments/{instrument_id}/{what}", missing_ok=True, date=day.isoformat()
        )
        return None if found is None else Decimal(found["value"])

    async def marks(self, instrument_id: UUID, first: date, last: date) -> dict[date, Mark]:
        """Цена для оценки, НКД на T+1 и номинал на каждый день; бумаги нет — пусто."""
        found = await self._service_get(
            f"/instruments/{instrument_id}/marks",
            missing_ok=True,
            **{"from": first.isoformat(), "till": last.isoformat()},
        )
        return {
            date.fromisoformat(item["date"]): Mark(
                price=None if item["price"] is None else Decimal(item["price"]["value"]),
                stale=item["price"] is not None and item["price"]["stale"],
                settle=date.fromisoformat(item["settle_date"]),
                accrued=None if item["accrued"] is None else Decimal(item["accrued"]),
                face=None if item["face_value"] is None else Decimal(item["face_value"]),
            )
            for item in found or []
        }

    async def rates(self, day: date) -> dict[str, Decimal]:
        """Последние известные ставки индексов на дату, % годовых: ключевая, RUONIA, RUSFAR."""
        found = await self._service_get("/rates", date=day.isoformat())
        return {item["rate"]: Decimal(item["value"]) for item in found if item["value"] is not None}

    async def metrics(self, instrument_id: UUID, at: datetime) -> Metrics | None:
        """DV01 и модифицированная дюрация бумаги по цене для оценки на момент (design/04):
        облигация с фиксированным купоном — по доходности, флоатер и линкер — по спреду."""
        found = await self._service_get(
            f"/instruments/{instrument_id}/analytics", missing_ok=True, at=at.isoformat()
        )
        if found is None:
            return None
        kind = found.get("type")
        if found["spread"] is not None:
            spread = found["spread"]
            reset = spread.get("reset_duration")
            smooth = spread.get("continuous") or {}
            # Процентный риск (решение 182): флоатер — до ближайшего купона, линкер — нет:
            # номинал догоняет RUONIA каждый день.
            linker = kind == "linker"
            return Metrics(
                "spread",
                Decimal(spread["spread_dv01"]),
                Decimal(spread["spread_duration"]),
                None if reset is None else Decimal(reset),
                bond_type=kind,
                spread_bp=_decimal(spread.get("spread_bp")),
                spread_continuous_bp=_decimal(smooth.get("spread_bp")),
                duration_continuous=_decimal(smooth.get("spread_duration")),
                dv01_continuous=_decimal(smooth.get("spread_dv01")),
                rate_dv01=Decimal(0) if linker else _decimal(spread.get("reset_dv01")),
                rate_dv01_continuous=Decimal(0) if linker else _decimal(smooth.get("reset_dv01")),
                credit_dv01=Decimal(spread["spread_dv01"]),
                credit_dv01_continuous=_decimal(smooth.get("spread_dv01")),
                **_horizon(spread.get("horizon")),
            )
        for item in found["yields"]:
            if item["dv01"] is not None:
                smooth = item.get("continuous") or {}
                dv01, dv01_continuous = Decimal(item["dv01"]), _decimal(smooth.get("dv01"))
                # Фикс: доходность — ставка плюс спред, 1 бп любой из них двигает цену
                # одинаково — процентный и кредитный DV01 равны (решение 182).
                return Metrics(
                    "yield",
                    dv01,
                    Decimal(item["modified_duration"]),
                    bond_type=kind,
                    yield_percent=_decimal(item.get("yield_percent")),
                    yield_continuous=_decimal(smooth.get("yield_percent")),
                    duration_continuous=_decimal(smooth.get("modified_duration")),
                    dv01_continuous=dv01_continuous,
                    rate_dv01=dv01,
                    rate_dv01_continuous=dv01_continuous,
                    credit_dv01=dv01,
                    credit_dv01_continuous=dv01_continuous,
                    **_horizon(item.get("horizon")),
                )
        return None


@dataclass(frozen=True, slots=True)
class Metrics:
    """Чувствительность бумаги: ``basis`` — к доходности или к спреду (флоатер, линкер)."""

    basis: str
    dv01: Decimal  # ₽ на бумагу за 1 бп
    duration: Decimal  # модифицированная, лет
    # Флоатер: модифицированная дюрация до ближайшего купона — для лимитов (design/09).
    reset_duration: Decimal | None = None
    bond_type: str | None = None  # fixed | floater | linker (design/04)
    # Облигация с фиксированным купоном — доходность к горизонту, % годовых.
    yield_percent: Decimal | None = None  # эффективная годовая
    yield_continuous: Decimal | None = None  # непрерывная (решение 156)
    # Флоатер и линкер — спред над фондированием, бп.
    spread_bp: Decimal | None = None
    spread_continuous_bp: Decimal | None = None
    horizon_kind: str | None = None  # offer | maturity
    horizon_date: date | None = None
    # То же в непрерывной капитализации: модифицированная дюрация — дюрация Маколея.
    duration_continuous: Decimal | None = None
    dv01_continuous: Decimal | None = None  # ₽ на бумагу за 1 бп
    # Процентный DV01 (решение 182), ₽ на бумагу за 1 бп ставки: фикс — по доходности,
    # флоатер — до ближайшего купона, линкер — 0.
    rate_dv01: Decimal | None = None
    rate_dv01_continuous: Decimal | None = None
    # Кредитный DV01, ₽ на бумагу за 1 бп спреда: фикс — по доходности, флоатер и линкер —
    # по спреду над фондированием; у ОФЗ кредитного риска нет — 0 (ставит сервис сделок).
    credit_dv01: Decimal | None = None
    credit_dv01_continuous: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PortfolioRef:
    id: UUID
    code: str
    name: str
    kind: str  # compound | physical
    is_fund: bool
    parent_ids: tuple[UUID, ...]
    fund_id: UUID | None
    account_id: UUID | None
    treasury_id: UUID | None


class PortfolioClient(_Client):
    service = "portfolio"

    async def visible(self, authorization: str) -> dict[UUID, PortfolioRef]:
        """Портфели, которые видит пользователь, — по его токену."""
        payload = cast(list[dict[str, Any]], await self._get("/portfolios", authorization))
        return {
            ref.id: ref
            for ref in (
                PortfolioRef(
                    id=UUID(item["id"]),
                    code=item["code"],
                    name=item["name"],
                    kind=item["kind"],
                    is_fund=item["is_fund"],
                    parent_ids=tuple(UUID(p) for p in item["parent_ids"]),
                    fund_id=None if item["fund_id"] is None else UUID(item["fund_id"]),
                    account_id=None if item["account_id"] is None else UUID(item["account_id"]),
                    treasury_id=None if item["treasury_id"] is None else UUID(item["treasury_id"]),
                )
                for item in payload
            )
        }


def physical_under(portfolio_id: UUID, visible: Mapping[UUID, PortfolioRef]) -> list[PortfolioRef]:
    """Physical-портфели под портфелем — каждый один раз (агрегат compound)."""
    children: dict[UUID, list[UUID]] = {}
    for ref in visible.values():
        for parent in ref.parent_ids:
            children.setdefault(parent, []).append(ref.id)
    found: dict[UUID, PortfolioRef] = {}
    stack = [portfolio_id]
    seen: set[UUID] = set()
    while stack:
        current = stack.pop()
        if current in seen or current not in visible:
            continue
        seen.add(current)
        ref = visible[current]
        if ref.kind == "physical":
            found[ref.id] = ref
        stack += children.get(current, [])
    return sorted(found.values(), key=lambda r: r.code)


def service_token(resources: Resources) -> ServiceToken | None:
    settings = cast(BookingSettings, resources.settings)
    secret = settings.keycloak_client_secret
    if secret is None:
        return None
    return ServiceToken(
        resources.http,
        token_url=realm_token_url(settings.keycloak_url, settings.keycloak_realm),
        client_id=settings.keycloak_client_id,
        client_secret=secret.get_secret_value(),
    )


def _decimal(value: object) -> Decimal | None:
    """Число из ответа сервиса; нет — None (старый сервис цен без непрерывных величин)."""
    return None if value is None else Decimal(str(value))


def _horizon(found: Mapping[str, str] | None) -> dict[str, Any]:
    """К чему посчитаны доходность или спред: оферта или погашение и дата."""
    if found is None:
        return {}
    return {"horizon_kind": found["kind"], "horizon_date": date.fromisoformat(found["date"])}

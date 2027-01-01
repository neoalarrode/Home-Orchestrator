"""
Dos formas de saber "cuanto cuesta la luz esta hora", elegibles desde la
interfaz. El motor de planificacion (scheduler.py) no sabe ni le importa
cual se esta usando: solo recibe una lista de (precio, tramo) por hora.

  - "fixed": tarifa con precios fijos por tramo (punta/llano/valle), como
    la 2.0TD española. El usuario declara los 3 precios y los horarios.

  - "pvpc_sensor": precio dinamico leido de un sensor de HA (p.ej. la
    integracion PVPC/ESIOS). Como el precio varia hora a hora sin tramos
    fijos, el "tramo" se calcula por posicion relativa dentro de las 24h
    del dia (el tercio mas caro = punta, el mas barato = valle, el medio
    = llano) para que el mismo algoritmo de reserva/carga/descarga funcione
    igual en los dos modos.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import requests

import ha_client


@dataclass
class FixedTariffConfig:
    punta_price: float = 0.173
    llano_price: float = 0.094
    valle_price: float = 0.075
    punta_periods: list = field(default_factory=lambda: [(10, 14), (18, 22)])
    llano_periods: list = field(default_factory=lambda: [(8, 10), (14, 18), (22, 24)])
    weekend_is_valle: bool = True


# Festivos que la 2.0TD trata como un domingo (valle las 24 h): los nacionales
# de fecha fija no sustituibles y el 6 de enero (Circular CNMC 3/2020). Los
# autonomicos y locales, los trasladados y Viernes Santo NO cuentan.
# BUG REAL (visto el 12-dic): solo se miraba el dia de la semana, y el martes
# 8-dic se descargaron las baterias "en punta" con toda la jornada en valle.
NATIONAL_HOLIDAYS = frozenset({
    (1, 1), (1, 6), (5, 1), (8, 15), (10, 12), (11, 1), (12, 6), (12, 8), (12, 25),
})


def is_all_day_valle(dt: datetime) -> bool:
    return dt.weekday() >= 5 or (dt.month, dt.day) in NATIONAL_HOLIDAYS


def _fixed_price_for_hour(dt: datetime, cfg: FixedTariffConfig) -> tuple[float, str]:
    if cfg.weekend_is_valle and is_all_day_valle(dt):
        return cfg.valle_price, "valle"
    h = dt.hour
    for start, end in cfg.punta_periods:
        if start <= h < end:
            return cfg.punta_price, "punta"
    for start, end in cfg.llano_periods:
        if start <= h < end:
            return cfg.llano_price, "llano"
    return cfg.valle_price, "valle"


def fixed_tariff_prices(now: datetime, horizon_hours: int, cfg: FixedTariffConfig) -> list[tuple[float, str]]:
    hours = [now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=i) for i in range(horizon_hours)]
    return [_fixed_price_for_hour(h, cfg) for h in hours]


def _read_pvpc_hourly_prices(entity_id: str, now: datetime) -> dict[datetime, float]:
    """
    Intenta leer el precio por hora desde los atributos habituales de las
    integraciones PVPC de HA (varian segun version/integracion). Se
    prueban varios formatos conocidos; si no se reconoce ninguno, se
    devuelve solo el precio actual repetido.
    """
    state = ha_client.get_state(entity_id)
    attrs = state.get("attributes", {})
    prices: dict[datetime, float] = {}

    # Formato tipo "price_00h".."price_23h" (integracion pvpc_hourly_pricing clasica)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for h in range(24):
        key = f"price_{h:02d}h"
        if key in attrs and attrs[key] is not None:
            prices[today + timedelta(hours=h)] = float(attrs[key])

    # Formato tipo lista de pronosticos con "date"/"price" o "value"
    for key in ("forecasts", "raw_today", "raw_tomorrow", "prices"):
        series = attrs.get(key)
        if isinstance(series, list):
            for item in series:
                try:
                    dt = datetime.fromisoformat(str(item.get("datetime") or item.get("date")).replace("Z", "+00:00"))
                    val = item.get("price") if item.get("price") is not None else item.get("value")
                    if val is not None:
                        # BUG: `replace(tzinfo=None)` a secas TIRA el huso sin
                        # convertir. Una marca en UTC ("...T22:00:00+00:00",
                        # que es como las dan varias integraciones) se quedaba
                        # como las 22:00 LOCALES: todos los precios desplazados
                        # 1-2 horas. Se convierte primero a hora local, que es
                        # la convencion del resto del modulo (`now` es naive
                        # local).
                        if dt.tzinfo is not None:
                            dt = dt.astimezone()
                        prices[dt.replace(tzinfo=None, minute=0, second=0, microsecond=0)] = float(val)
                except (TypeError, ValueError, AttributeError):
                    continue

    return prices


def pvpc_sensor_prices(entity_id: str, now: datetime, horizon_hours: int) -> list[tuple[float, str]]:
    hours = [now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=i) for i in range(horizon_hours)]

    try:
        hourly = _read_pvpc_hourly_prices(entity_id, now)
    except (ha_client.HAError, requests.RequestException):
        # Sensor no encontrado, o fallo de red/HA pasajero (502/503 del
        # Supervisor, timeout...) - se cae al precio actual repetido en vez
        # de tumbar el ciclo entero de planificacion.
        hourly = {}

    if not hourly:
        # sin datos por hora: usar el estado actual como precio plano
        current = ha_client.get_numeric_state(entity_id, default=0.15)
        prices = [current] * horizon_hours
    else:
        fallback = sum(hourly.values()) / len(hourly)

        def _price_for(h: datetime) -> float:
            p = hourly.get(h)
            if p is not None:
                return p
            # Hora sin dato (tipicamente mañana, que ESIOS publica ~20:30): en vez
            # de la media plana -que borra todo valle/punta de mañana y deja al
            # planificador sin saber que la noche siguiente es barata- se usa el
            # precio de la MISMA hora de un dia cercano ya conocido (persistencia:
            # el perfil diario del PVPC se parece mucho de un dia al siguiente).
            for days in (1, 2, 3, -1, -2):
                q = hourly.get(h - timedelta(days=days))
                if q is not None:
                    return q
            return fallback

        prices = [_price_for(h) for h in hours]

    # BUG REAL: con una serie de precios PLANA (todos iguales) los tres cortes
    # coinciden, y como "valle" se comprueba primero (`p <= valle_cut`) TODAS
    # las horas salian "valle". Ese es exactamente el caso del fallback de
    # arriba (`prices = [current] * horizon_hours`, cuando el sensor PVPC no
    # expone atributos por hora): un horizonte entero de valle hace que
    # `scheduler._reserve_target` colapse a `min_soc_wh` -- el motor deja de
    # cargar desde red y descarga la bateria hasta el suelo. Sin informacion
    # real de tramos, lo correcto es "llano" para todo, que es justo lo que ya
    # devuelve el camino hermano de "sin sensor configurado" (ver
    # get_prices_tiers mas abajo) -- los dos discrepaban.
    if not prices:
        return []
    if max(prices) - min(prices) < 1e-9:
        return [(p, "llano") for p in prices]

    # tramos por posicion relativa dentro de las horas conocidas del horizonte:
    # tercio mas barato = valle, tercio mas caro = punta, resto = llano
    sorted_prices = sorted(prices)
    n = len(sorted_prices)
    valle_cut = sorted_prices[max(0, n // 3 - 1)]
    punta_cut = sorted_prices[min(n - 1, (2 * n) // 3)]

    def tier_for(p: float) -> str:
        if p <= valle_cut:
            return "valle"
        if p >= punta_cut:
            return "punta"
        return "llano"

    return [(p, tier_for(p)) for p in prices]


def get_prices_tiers(tariff_cfg: dict, now: datetime, horizon_hours: int) -> list[tuple[float, str]]:
    if tariff_cfg.get("mode") == "pvpc_sensor":
        entity_id = tariff_cfg.get("pvpc_sensor")
        if entity_id:
            return pvpc_sensor_prices(entity_id, now, horizon_hours)
        # sin sensor configurado todavia: no inventar precio, tratar todo como llano
        return [(0.15, "llano")] * horizon_hours

    # Los valores vienen de un formulario: un precio en blanco o un periodo a
    # medio escribir ("18-") llegan como `None`/NaN, y con eso la comparacion
    # `start <= h < end` lanzaba TypeError en CADA ciclo -- las baterias se
    # quedaban sin ordenes hasta que alguien corrigiera el campo. Un valor
    # invalido cae al de por defecto; un periodo invalido se ignora.
    defaults = FixedTariffConfig()
    cfg = FixedTariffConfig(
        punta_price=_clean_price(tariff_cfg.get("punta_price"), defaults.punta_price),
        llano_price=_clean_price(tariff_cfg.get("llano_price"), defaults.llano_price),
        valle_price=_clean_price(tariff_cfg.get("valle_price"), defaults.valle_price),
        punta_periods=_clean_periods(tariff_cfg.get("punta_periods")),
        llano_periods=_clean_periods(tariff_cfg.get("llano_periods")),
        weekend_is_valle=bool(tariff_cfg.get("weekend_is_valle", True)),
    )
    return fixed_tariff_prices(now, horizon_hours, cfg)


def _clean_price(value, default: float) -> float:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return default
    return price if math.isfinite(price) else default


def _clean_periods(raw) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for period in raw or []:
        try:
            start, end = int(period[0]), int(period[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= start < end <= 24:
            out.append((start, end))
    return out

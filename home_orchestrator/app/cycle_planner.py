"""
Decision de un ciclo del planificador de baterias, como FUNCION PURA.

Antes esta logica vivia inline en `main.run_cycle` (mezclada con lecturas a
Home Assistant, publicacion de sensores y acumulados). Se extrae aqui tal
cual, sin cambiar comportamiento, para poder ejecutar EXACTAMENTE el mismo
codigo en pruebas y simulaciones con reloj acelerado, sin Flask ni HA.

Entradas: previsiones ya calculadas (solar, consumo, precios), el SOC medido
de cada bateria y la configuracion general. Salidas: el plan hora a hora, la
reserva objetivo y los agregados que `run_cycle` necesita para publicar.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime

import battery_exec
import logging
import math

import efficiency_store

import scheduler
import scheduler_dp


log = logging.getLogger(__name__)
DEFAULT_PLANNER = "classic"


@dataclass
class CycleDecision:
    plan: list
    reserve_wh: float
    total_capacity_wh: float
    current_soc_wh: float
    current_soc_pct: float
    min_soc_wh: float
    max_charge_w: float
    max_discharge_w: float
    max_usable_wh: float


def decide(
    now: datetime,
    general_cfg: dict,
    usable_batteries: list,
    socs: dict,
    pv_forecast: list[float],
    load_forecast: list[float],
    prices_tiers: list[tuple[float, str]],
) -> CycleDecision:
    """`usable_batteries`: solo las que tienen SOC disponible este ciclo."""
    total_capacity_wh = sum(b.capacity_wh for b in usable_batteries)
    current_soc_wh = sum(socs[b.id] / 100 * b.capacity_wh for b in usable_batteries)
    # SOC real AHORA MISMO, medido (no la proyeccion de hp.soc_wh del plan).
    current_soc_pct = round(100 * current_soc_wh / total_capacity_wh, 1) if total_capacity_wh else 0
    min_soc_wh = sum(b.min_soc_pct / 100 * b.capacity_wh for b in usable_batteries)
    max_charge_w = sum(b.max_charge_w for b in usable_batteries)
    # Por grupo EcoFlow, no por unidad: ver battery_exec.effective_max_discharge_w.
    max_discharge_w = battery_exec.effective_max_discharge_w(usable_batteries)
    # techo real de carga (SOC maximo declarado por bateria, no el 100% nominal)
    max_usable_wh = sum(b.max_soc_pct / 100 * b.capacity_wh for b in usable_batteries)

    # Prioridad elegida por el usuario: "ahorro" (carga tambien desde red si
    # hace falta), "autoconsumo" (solo excedente solar) o "longevidad" (como
    # "ahorro" pero sin apurar el SOC objetivo por encima del 90%).
    priority_mode = general_cfg.get("priority_mode", "ahorro")
    allow_grid_charging = priority_mode != "autoconsumo"
    paced_charging = bool(general_cfg.get("paced_charging", False)) and allow_grid_charging
    effective_max_usable_wh = max_usable_wh
    if priority_mode == "longevidad" and total_capacity_wh:
        effective_max_usable_wh = min(max_usable_wh, total_capacity_wh * 0.90)

    # Colchon de seguridad: % de la capacidad util (max_usable - min_soc).
    reserve_safety_margin_pct = float(general_cfg.get("reserve_safety_margin_pct") or 0)
    usable_capacity_wh = max(0.0, effective_max_usable_wh - min_soc_wh)
    reserve_safety_margin_wh = usable_capacity_wh * reserve_safety_margin_pct / 100

    common = dict(
        now=now,
        pv_forecast_w=pv_forecast,
        load_forecast_w=load_forecast,
        current_soc_wh=current_soc_wh,
        total_capacity_wh=total_capacity_wh,
        max_charge_w=max_charge_w,
        max_discharge_w=max_discharge_w,
        min_soc_wh=min_soc_wh,
        prices_tiers=prices_tiers,
        contracted_power_w=float(general_cfg.get("contracted_power_w") or 0),
        max_usable_wh=effective_max_usable_wh,
        allow_grid_charging=allow_grid_charging,
        paced_charging=paced_charging,
        reserve_safety_margin_wh=reserve_safety_margin_wh,
    )
    if general_cfg.get("planner", DEFAULT_PLANNER) == "dp":
        try:
            rt = float(general_cfg.get("_roundtrip_eff") or efficiency_store.DEFAULT_ROUNDTRIP)
            eta = math.sqrt(min(1.0, max(0.5, rt)))
            plan, reserve_wh = scheduler_dp.build_plan_dp(
                **common, eta_charge=eta, eta_discharge=eta,
                export_price=float(general_cfg.get("export_price_eur_kwh", 0.04) or 0),
                wear_eur_per_kwh=float(general_cfg.get("battery_wear_eur_kwh", 0.01) or 0),
                load_margin_frac=float(general_cfg.get("dp_load_margin_frac") or 0.0),
                pv_margin_frac=float(general_cfg.get("dp_pv_margin_frac") or 0.0),
            )
        except Exception:
            log.warning("El motor 'dp' fallo; se usa el planificador 'classic' en este ciclo", exc_info=True)
            plan, reserve_wh = scheduler.build_plan(**common)
    else:
        plan, reserve_wh = scheduler.build_plan(
            **common,
            roundtrip_eff=float(general_cfg.get("_roundtrip_eff") or efficiency_store.DEFAULT_ROUNDTRIP),
            wear_eur_per_kwh=float(general_cfg.get("battery_wear_eur_kwh", 0.01) or 0),
        )
    return CycleDecision(
        plan=plan, reserve_wh=reserve_wh, total_capacity_wh=total_capacity_wh,
        current_soc_wh=current_soc_wh, current_soc_pct=current_soc_pct, min_soc_wh=min_soc_wh,
        max_charge_w=max_charge_w, max_discharge_w=max_discharge_w, max_usable_wh=max_usable_wh,
    )


LIVE_LOAD_WINDOW_SECONDS = 120


class LiveLoadSmoother:
    """Consumo en vivo PROMEDIADO (ponderado por tiempo) en una ventana corta,
    para planificar la hora actual. BUG REAL (2-nov, 13:07): la potencia de las
    baterias llega con retraso respecto al contador de red, asi que el consumo
    reconstruido (sol + red + descarga - carga) oscilaba entre 350 y 1190 W con
    la casa estable en ~700 W: cada cambio del plan (descarga <-> carga solar)
    movia el contador al instante y la bateria despues, y eso volvia a cambiar
    el plan cada ~7 s. La media de la ventana es el consumo real."""

    def __init__(self, window_seconds: float = LIVE_LOAD_WINDOW_SECONDS) -> None:
        self.window = window_seconds
        self._samples: deque[tuple[float, float]] = deque()

    def update(self, now_ts: float, value: float | None) -> float | None:
        if value is not None:
            self._samples.append((now_ts, float(value)))
        while self._samples and now_ts - self._samples[0][0] > self.window:
            self._samples.popleft()
        if not self._samples:
            return None
        if len(self._samples) == 1:
            return self._samples[0][1]
        # Cada lectura vale hasta la siguiente; la ultima, hasta ahora (con un
        # minimo para que una lectura recien llegada cuente algo).
        total = weight = 0.0
        pts = list(self._samples)
        for (t0, v), (t1, _) in zip(pts, pts[1:]):
            total += v * (t1 - t0); weight += t1 - t0
        last_t, last_v = pts[-1]
        w_last = max(now_ts - last_t, 1.0)
        total += last_v * w_last; weight += w_last
        return total / weight


def load_with_live_now(load_forecast: list[float], live_total_load_w: float | None) -> list[float]:
    """La hora ACTUAL se planifica con el consumo medido AHORA, no con la media
    historica de esa hora (el sol de la hora actual ya se corrige igual con la
    medida en vivo, ver pv_source). BUG REAL (2-nov, 12:00 punta): previsto
    663 W, real 1,5-2 kW (radiador + bomba de calor). Con 565 W de sol el plan
    solo veia ~100 W de deficit y oscilaba cada pocos segundos entre "descarga",
    "sin accion" y "carga con excedente solar"; cada cambio reiniciaba el
    seguimiento y las baterias apenas daban 200 W mientras se importaban 1,9 kW."""
    if live_total_load_w is None or not load_forecast:
        return load_forecast
    return [max(0.0, float(live_total_load_w))] + list(load_forecast[1:])


def ac_charge_for_now(now_hp, hybrid_pv_now_w: float) -> float:
    """Lo que ya se autoconsume directo en paneles 'hybrid' no hay que
    mandarlo otra vez por AC: se descuenta de la carga a ordenar."""
    ac_charge_w = now_hp.charge_w
    if now_hp.charge_source == "solar":
        ac_charge_w = max(0.0, now_hp.charge_w - hybrid_pv_now_w)
    else:
        # Hora mixta (excedente solar + red): solo la parte SOLAR puede estar
        # ya entrando directa por los paneles "hybrid"; la de red hay que
        # ordenarla entera.
        solar_part = max(0.0, getattr(now_hp, "solar_charge_w", 0.0) or 0.0)
        if solar_part > 0:
            ac_charge_w = max(0.0, now_hp.charge_w - min(hybrid_pv_now_w, solar_part))
    return ac_charge_w


def cap_grid_charge_for_contract(ac_charge_w: float, charge_source: str | None, contracted_power_w: float,
                                 grid_import_w: float | None, live_charge_w: float | None,
                                 margin: float = 0.95) -> float:
    """Limita la carga DESDE RED con la importacion medida AHORA: el plan solo
    conoce la media horaria del consumo, y un pico real (horno + aire) sumado a
    la carga de las baterias superaba la potencia contratada (simulacion: 1-3
    min/dia). base = importacion medida sin la carga actual de las baterias."""
    if charge_source != "grid" or not contracted_power_w or contracted_power_w <= 0 or grid_import_w is None:
        return ac_charge_w
    base = max(0.0, grid_import_w - max(0.0, live_charge_w or 0.0))
    return min(ac_charge_w, max(0.0, contracted_power_w * margin - base))

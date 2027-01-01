"""
Estima la capacidad REAL de cada bateria (a diferencia de la capacidad
declarada por el usuario) observando cuanta energia hace falta para mover
su SOC un delta conocido durante cargas/descargas reales:

    capacidad_real_wh = energia_movida_wh / (delta_soc_pct / 100)

Un segmento (tramo continuo de carga o de descarga) se cierra y se
registra como observacion solo si el delta de SOC es suficientemente
grande (MIN_DELTA_PCT) para que el ruido de medida no domine el calculo.
La salud reportada es la mediana de las ultimas observaciones (mas
robusta que la media frente a una lectura rara), no un dato del BMS.
"""

from __future__ import annotations

import logging
import os
import statistics
import threading
import time

import json_store

log = logging.getLogger("capacity_store")

CAPACITY_PATH = os.environ.get("CAPACITY_PATH", "/data/capacity.json")

MIN_DELTA_PCT = 8.0    # ignorar segmentos demasiado cortos (ruido de medida)
MAX_OBSERVATIONS = 12  # ventana de observaciones recientes que se conservan

# BUG REAL, confirmado en produccion (baterias EcoFlow por BLE): un hueco
# en el feed en vivo (`net_power_w` llega `None` durante una caida de
# conexion BLE, ver `main.py` -- ese tick sencillamente no acumula nada)
# mientras el SOC SI sigue reflejando el cambio real de la bateria produce
# un segmento con un delta de SOC grande pero `segment_energy_wh` casi a
# cero -- una "observacion" de unos pocos Wh de capacidad, que se cuela en
# la mediana y hunde `health_pct` a un 1-5% fisicamente imposible para una
# bateria que sigue ciclando con normalidad. Igual que
# `thermal_model.py` descarta una pendiente fuera de rango (`0.05 <= abs
# (slope) <= 5.0`) en vez de aceptarla ciegamente, aqui se descarta un
# segmento cuya capacidad implicada cae fuera de un rango fisicamente
# plausible respecto a la declarada -- ni tan bajo que solo pueda ser un
# hueco de medida (ninguna bateria de litio pierde el 95% de su capacidad
# de golpe y sigue ciclando normal), ni tan alto que sea un error claro de
# unidades. El limite superior es generoso a proposito: una bateria SI
# puede superar su declarada de verdad (packs de expansion añadidos sin
# actualizar la config) y eso no es un bug, es la señal que esta funcion
# existe para detectar.
MIN_PLAUSIBLE_CAPACITY_RATIO = 0.15
MAX_PLAUSIBLE_CAPACITY_RATIO = 4.0

# Mas de esto sin ver la bateria (HO parado, bateria sin contestar): su carga ha
# cambiado sin energia contada y el segmento en curso no vale.
MAX_GAP_SECONDS = 300.0

_lock = threading.RLock()

# Version de la forma de medir. 2 (2-nov): una STREAM sola en su grupo se mide
# con `battery_power` (ver main._live_battery_totals); las observaciones de antes
# venian de la red (sin el sol por DC, y del grupo cuando iban enlazadas: Ultra X
# al 150-180 %, EF-60999 de 290 a 7000 Wh) y se descartan una vez.
MEASURE_VERSION = 2


def _load() -> dict:
    data = json_store.load(CAPACITY_PATH)
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    # Copia en memoria + volcado a disco diferido y atomico: ver json_store.py
    # (este fichero se reescribia entero en cada ciclo de planificacion).
    json_store.save(CAPACITY_PATH, data)


def _default_entry(name: str) -> dict:
    return {
        "name": name,
        "segment_action": None,
        "segment_start_soc": None,
        "segment_energy_wh": 0.0,
        # Observaciones separadas por direccion (carga vs descarga) — ANTES
        # se mezclaban en una unica lista "observations", pero las perdidas
        # de conversion sesgan cada direccion al reves: un segmento de
        # carga tiende a SOBREestimar la capacidad real (entra mas energia
        # de la que de verdad sube el SOC), uno de descarga tiende a
        # SUBestimarla (sale menos energia util de la que baja el SOC).
        # Mezclarlas hacia que health_pct subiera/bajara solo segun la
        # proporcion reciente de ciclos de carga vs descarga, no segun
        # degradacion real de la bateria. Ver get_health: se calcula la
        # mediana de cada direccion por separado y se combinan las dos.
        "observations_charge": [],
        "observations_discharge": [],
        "measure_version": MEASURE_VERSION,
    }


def _migrate_legacy_observations(entry: dict) -> None:
    """Entradas guardadas por versiones anteriores a este fix tenian una
    unica lista "observations" (mezclada) — se reparte a partes iguales
    como fallback hasta que se acumulen suficientes observaciones nuevas
    ya separadas por direccion (la ventana de MAX_OBSERVATIONS las
    reemplaza sola con el tiempo, no hace falta borrar nada a mano)."""
    legacy = entry.pop("observations", None)
    if legacy and not entry.get("observations_charge") and not entry.get("observations_discharge"):
        entry["observations_charge"] = list(legacy)
        entry["observations_discharge"] = list(legacy)
    entry.setdefault("observations_charge", [])
    entry.setdefault("observations_discharge", [])


def _close_segment(entry: dict, current_soc_pct: float, declared_capacity_wh: float, battery_name: str) -> None:
    action = entry["segment_action"]
    if action not in ("charge", "discharge") or entry["segment_start_soc"] is None:
        return
    delta = abs(current_soc_pct - entry["segment_start_soc"])
    if delta >= MIN_DELTA_PCT and entry["segment_energy_wh"] > 0:
        capacity_wh = entry["segment_energy_wh"] / (delta / 100)
        if declared_capacity_wh > 0:
            ratio = capacity_wh / declared_capacity_wh
            if not (MIN_PLAUSIBLE_CAPACITY_RATIO <= ratio <= MAX_PLAUSIBLE_CAPACITY_RATIO):
                log.warning(
                    "%s: segmento descartado -- capacidad implicada %.1f Wh (%.0f%% de la declarada), "
                    "fuera de rango plausible (probable hueco de datos en vivo durante el segmento, "
                    "no una medicion real)", battery_name, capacity_wh, ratio * 100,
                )
                return
        key = "observations_charge" if action == "charge" else "observations_discharge"
        entry[key].append(round(capacity_wh, 1))
        entry[key] = entry[key][-MAX_OBSERVATIONS:]


def seen(battery_id: str, now_ts: float | None = None) -> None:
    """La bateria contesta pero esta en reposo: no es un hueco."""
    now_ts = time.time() if now_ts is None else now_ts
    with _lock:
        data = _load()
        entry = data.get(battery_id)
        if isinstance(entry, dict):
            _drop_after_gap(entry, now_ts)
            entry["last_ts"] = now_ts
            _save(data)


def _drop_after_gap(entry: dict, now_ts: float) -> bool:
    last = entry.get("last_ts")
    if last is None or 0 <= now_ts - float(last) <= MAX_GAP_SECONDS:
        return False
    entry["segment_action"], entry["segment_start_soc"], entry["segment_energy_wh"] = None, None, 0.0
    return True


def update(battery_id: str, battery_name: str, soc_pct: float | None,
           action: str | None, energy_wh_this_cycle: float,
           declared_capacity_wh: float = 0.0, legacy_id: str | None = None,
           now_ts: float | None = None) -> None:
    """
    Llamar una vez por ciclo con el SOC actual (%), la accion real de ESTA
    bateria ahora mismo ("charge" | "discharge" | None) y la energia (Wh,
    siempre positiva) movida en este ciclo. Cuando la accion cambia (o se
    para), se cierra el segmento anterior y, si el delta de SOC acumulado
    es suficiente Y la capacidad implicada es fisicamente plausible frente
    a `declared_capacity_wh` (ver MIN/MAX_PLAUSIBLE_CAPACITY_RATIO), se
    registra como observacion.

    `battery_id` deberia ser una clave ESTABLE (ver `_stable_battery_key`
    en main.py) — si no hay entrada bajo esa clave pero SI la hay bajo
    `legacy_id` (el id de configuracion de antes de este cambio), se migra
    ese historico de observaciones en vez de perderlo.
    """
    if soc_pct is None:
        return
    now_ts = time.time() if now_ts is None else now_ts
    # BUG REAL: lectura-modificacion-escritura sin `_lock` envolviendo todo
    # el ciclo (ver el mismo arreglo en lifetime_store.accumulate) -- dos
    # llamadas casi simultaneas pueden perder un segmento entero de
    # observacion sin ningun error.
    with _lock:
        data = _load()
        entry = data.get(battery_id)
        # BUG REAL, confirmado por fuzzing adversarial: mismo fallo que ya
        # se corrigio en lifetime_store.accumulate -- si las DOS claves ya
        # tenian datos propios, el historico de observaciones bajo
        # legacy_id se quedaba huerfano en disco para siempre en vez de
        # fusionarse. Se retira siempre de disco si existe, fusionando sus
        # observaciones (recientes primero) si `battery_id` ya tenia las
        # suyas.
        if legacy_id and legacy_id in data and legacy_id != battery_id:
            legacy_entry = data.pop(legacy_id)
            _migrate_legacy_observations(legacy_entry)
            if entry is None:
                entry = legacy_entry
            else:
                _migrate_legacy_observations(entry)
                for key in ("observations_charge", "observations_discharge"):
                    entry[key] = (legacy_entry.get(key, []) + entry.get(key, []))[-MAX_OBSERVATIONS:]
        if entry is None:
            entry = _default_entry(battery_name)
        _migrate_legacy_observations(entry)
        entry["name"] = battery_name
        if entry.get("measure_version") != MEASURE_VERSION:
            entry["observations_charge"], entry["observations_discharge"] = [], []
            entry["segment_action"], entry["segment_start_soc"], entry["segment_energy_wh"] = None, None, 0.0
            entry["measure_version"] = MEASURE_VERSION

        if _drop_after_gap(entry, now_ts):
            energy_wh_this_cycle = 0.0   # el segmento nuevo empieza en el SOC de ahora
        entry["last_ts"] = now_ts

        if action != entry["segment_action"]:
            _close_segment(entry, soc_pct, declared_capacity_wh, battery_name)
            entry["segment_action"] = action
            entry["segment_start_soc"] = soc_pct
            entry["segment_energy_wh"] = 0.0

        if action in ("charge", "discharge"):
            entry["segment_energy_wh"] += energy_wh_this_cycle

        data[battery_id] = entry
        _save(data)


def get_health(battery_id: str, declared_capacity_wh: float, display_id: str | None = None) -> dict | None:
    data = _load()
    entry = data.get(battery_id)
    if not entry or declared_capacity_wh <= 0:
        return None
    _migrate_legacy_observations(entry)
    charge_obs = entry["observations_charge"]
    discharge_obs = entry["observations_discharge"]
    if not charge_obs and not discharge_obs:
        return None

    # Mediana de carga y de descarga POR SEPARADO y luego combinadas — no
    # una mediana unica sobre la mezcla (ver comentario en _default_entry:
    # las perdidas de conversion sesgan cada direccion al reves, mezclarlas
    # hacia que la salud oscilara con la proporcion reciente de carga vs
    # descarga en vez de con la degradacion real). Con las dos direcciones
    # disponibles, la media de ambas medianas compensa ese sesgo simetrico;
    # con solo una direccion disponible (bateria que casi siempre hace lo
    # mismo, p.ej. solo carga de solar) se usa la que haya, mejor una
    # estimacion con sesgo conocido que ninguna.
    medians = []
    if charge_obs:
        medians.append(statistics.median(charge_obs))
    if discharge_obs:
        medians.append(statistics.median(discharge_obs))
    real_capacity_wh = sum(medians) / len(medians)
    health_pct = min(100.0, real_capacity_wh / declared_capacity_wh * 100)
    return {
        "id": display_id if display_id is not None else battery_id,
        "name": entry["name"],
        "declared_capacity_wh": declared_capacity_wh,
        "estimated_capacity_wh": round(real_capacity_wh),
        "health_pct": round(health_pct, 1),
        "observations": len(charge_obs) + len(discharge_obs),
    }


def _stable_key(b: dict) -> str:
    """Ver comentario homologo en lifetime_store.py / main.py."""
    if b.get("source") == "ecoflow":
        ident = b.get("ecoflow_sn") or b.get("ecoflow_ble_address")
        if ident:
            return f"ecoflow:{ident}"
    elif b.get("soc_sensor"):
        return f"ha:{b['soc_sensor']}"
    return b["id"]


def get_all_health(batteries: list[dict]) -> list[dict]:
    out = []
    for b in batteries:
        declared = float(b.get("capacity_wh", 0))
        h = get_health(_stable_key(b), declared, display_id=b["id"])
        if h:
            out.append(h)
        else:
            out.append({
                "id": b["id"], "name": b["name"], "declared_capacity_wh": declared,
                "estimated_capacity_wh": None, "health_pct": None, "observations": 0,
            })
    return out

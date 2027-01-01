"""
Eficiencia REAL de ida y vuelta (round-trip) de cada bateria, aprendida sola
(peticion del usuario, 11-dic: "es el sistema quien decide cuando carga y
descarga"; sustituye al 88 % fijo de la configuracion). Uso interno: no se
publica en Home Assistant.

Se mide SOLO en el lado de alterna (la casa), nunca con la "potencia de
bateria" que informa EcoFlow (`battery_power`/`powGetBpCms`): comprobado el
11-dic contra la API, al descargar coincide con lo que sale por alterna (98-
100 %), asi que no ve las perdidas del inversor y una eficiencia calculada con
ella saldria inflada.

Por unidad y en cada ciclo:
    flujo_ac = grid_power + enchufes   (+ entrega a la casa/enchufes, - absorbe)
    entrada  = lo absorbido de la red (flujo_ac < 0) + lo que entra por sus
               placas (DC, no pasa por alterna)
    salida   = lo entregado a la casa y a sus enchufes (flujo_ac > 0)
Entre dos momentos con el MISMO SOC la energia guardada es la misma, asi que
    eficiencia = salida / entrada
en esa ventana, con las perdidas de carga y descarga dentro (el reposo y el
paso de corriente a los enchufes no cuentan: ver ACTIVE_FLOW_MIN_W). Solo cuenta una ventana que haya movido al menos
MIN_WINDOW_FRACTION de la capacidad en cada sentido, y se descarta lo
fisicamente imposible. Un hueco de datos (Bluetooth/nube caidos) invalida las
ventanas abiertas: la energia de ese rato no se conoce y no se inventa.
"""

from __future__ import annotations

import logging
import os
import threading
import time

import json_store

log = logging.getLogger("efficiency_store")

EFFICIENCY_PATH = os.environ.get("EFFICIENCY_PATH", "/data/efficiency.json")

ACTIVE_FLOW_MIN_W = 40.0      # por debajo: reposo/paso de corriente, no se integra
MIN_WINDOW_FRACTION = 0.3      # cada sentido >= 30 % de la capacidad declarada
MIN_PLAUSIBLE = 0.5
MAX_PLAUSIBLE = 1.0            # nunca sale mas de lo que entra con el mismo SOC
MAX_OBSERVATIONS = 12
MIN_OBSERVATIONS = 3           # hasta tenerlas, la bateria usa DEFAULT_ROUNDTRIP
CHECKPOINT_MAX_AGE_SECONDS = 7 * 86400
DEFAULT_ROUNDTRIP = 0.85       # valor prudente mientras no hay medidas propias
MEASURE_VERSION = 1
MAX_GAP_SECONDS = 300.0        # mas tiempo sin mirar: la ventana abierta no vale (sobrevive a reinicios)

_lock = threading.RLock()


def _load() -> dict:
    data = json_store.load(EFFICIENCY_PATH)
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    json_store.save(EFFICIENCY_PATH, data)


def _entry(data: dict, key: str, name: str) -> dict:
    e = data.get(key)
    if not isinstance(e, dict) or e.get("measure_version") != MEASURE_VERSION:
        e = {"name": name, "cum_in_wh": 0.0, "cum_out_wh": 0.0, "checkpoints": {},
             "observations": [], "measure_version": MEASURE_VERSION}
        data[key] = e
    e["name"] = name
    return e


def update(key: str, name: str, soc_pct: float | None, ac_flow_w: float | None,
           pv_in_w: float, elapsed_h: float, capacity_wh: float, data_gap: bool,
           now_ts: float | None = None) -> None:
    """Un tick del ciclo para una bateria. `ac_flow_w`: grid_power + enchufes
    (positivo = entrega). `data_gap`: el tiempo desde el tick anterior supera
    lo que se puede integrar con fiabilidad -> se cierran las ventanas."""
    now_ts = time.time() if now_ts is None else now_ts
    with _lock:
        data = _load()
        e = _entry(data, key, name)
        # `data_gap` lo mide el proceso en marcha: tras un reinicio no se entera de
        # lo que la bateria hizo mientras HO estaba parado. La ultima vez vista, en disco.
        seen = e.get("last_ts")
        e["last_ts"] = now_ts
        if seen is not None and not 0 <= now_ts - float(seen) <= MAX_GAP_SECONDS:
            data_gap = True
        if data_gap or ac_flow_w is None or soc_pct is None:
            if e["checkpoints"]:
                e["checkpoints"] = {}
                _save(data)
            return
        if elapsed_h > 0:
            # Solo cuando la bateria carga o descarga de verdad: en reposo o con
            # los enchufes alimentados DE PASO desde la red (EF-60999 con el
            # servidor, ~200 W) el flujo neto es ~0 y su ruido de lectura (red y
            # enchufes no llegan exactamente a la vez) se acumularia como falsa
            # entrada/salida. El consumo en reposo existe se cicle o no, asi que
            # tampoco debe pesar en la decision de ciclar.
            flow = ac_flow_w if abs(ac_flow_w) >= ACTIVE_FLOW_MIN_W else 0.0
            pv = max(0.0, pv_in_w or 0.0)
            e["cum_out_wh"] += max(0.0, flow) * elapsed_h
            e["cum_in_wh"] += (max(0.0, -flow) + pv) * elapsed_h
        soc_key = str(int(round(float(soc_pct))))
        cps = {k: v for k, v in e["checkpoints"].items()
               if now_ts - float(v.get("ts", 0)) <= CHECKPOINT_MAX_AGE_SECONDS}
        cp = cps.get(soc_key)
        if cp is None:
            cps[soc_key] = {"in": e["cum_in_wh"], "out": e["cum_out_wh"], "ts": now_ts}
        else:
            d_in = e["cum_in_wh"] - float(cp["in"])
            d_out = e["cum_out_wh"] - float(cp["out"])
            need = MIN_WINDOW_FRACTION * float(capacity_wh or 0)
            if need > 0 and d_in >= need and d_out >= need:
                rt = d_out / d_in
                if MIN_PLAUSIBLE <= rt <= MAX_PLAUSIBLE:
                    e["observations"] = (e["observations"] + [
                        {"rt": round(rt, 4), "in_wh": round(d_in, 1), "out_wh": round(d_out, 1),
                         "soc": int(soc_key), "hours": round((now_ts - float(cp["ts"])) / 3600, 1),
                         "ts": round(now_ts)}])[-MAX_OBSERVATIONS:]
                    log.info("Eficiencia %s: ventana con SOC %s%% -> entra %.0f Wh, sale %.0f Wh = %.1f %%",
                             name, soc_key, d_in, d_out, 100 * rt)
                else:
                    log.info("Eficiencia %s: ventana descartada por imposible (%.0f Wh entran, %.0f salen)",
                             name, d_in, d_out)
                cps = {soc_key: {"in": e["cum_in_wh"], "out": e["cum_out_wh"], "ts": now_ts}}
            # si la ventana aun es corta se conserva el checkpoint mas antiguo
        e["checkpoints"] = cps
        _save(data)


def roundtrip(key: str) -> float | None:
    """Eficiencia aprendida (media ponderada por energia), o None sin medidas
    suficientes."""
    with _lock:
        e = _load().get(key)
    obs = (e or {}).get("observations") or []
    if len(obs) < MIN_OBSERVATIONS:
        return None
    w_in = sum(o["in_wh"] for o in obs)
    w_out = sum(o["out_wh"] for o in obs)
    return w_out / w_in if w_in > 0 else None


def system_roundtrip(keys_and_capacity: list[tuple[str, float]]) -> float:
    """Eficiencia del conjunto para el planificador: la de cada bateria (o el
    valor prudente si aun no tiene medidas) ponderada por capacidad."""
    total = sum(c for _, c in keys_and_capacity if c)
    if not total:
        return DEFAULT_ROUNDTRIP
    acc = 0.0
    for key, cap in keys_and_capacity:
        acc += (roundtrip(key) or DEFAULT_ROUNDTRIP) * (cap or 0)
    return acc / total


def summary() -> dict:
    """Para diagnostico interno (log/estado), no para Home Assistant."""
    with _lock:
        data = _load()
    out = {}
    for key, e in data.items():
        obs = e.get("observations") or []
        out[key] = {"name": e.get("name"), "roundtrip": roundtrip(key), "observations": len(obs),
                    "open_checkpoints": len(e.get("checkpoints") or {})}
    return out

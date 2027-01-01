"""
Acumula, ciclo a ciclo, la energia importada y vertida a red -- kWh
integrados a partir de la potencia en vivo (`grid_total_w`/`vertido_w`,
ver run_cycle() en main.py) que ya se calcula cada ciclo. Mismo patron de
persistencia que savings_store.py: fichero JSON propio, se recupera solo
al reiniciar el addon (nunca se pierde el acumulado por un reinicio).

A peticion expresa del usuario: "crear y exponer un sensor de importacion
desde la red, vertido a la red (ambos acumulativos)" -- se exponen como
sensor.battery_orchestrator_grid_imported_energy/..._exported_energy con
device_class "energy" y state_class "total_increasing" (ver run_cycle()
en main.py, `_publish_sensor_throttled`): el mismo mecanismo YA PROBADO
que usa `sensor.battery_orchestrator_solar_energy` (REST directo a HA via
`ha_client.publish_sensor`, no MQTT Discovery -- mas simple, sin
conexion nueva que mantener, mismo patron de nombres). El mismo contrato
que un contador de verdad, solo sube, HA ya sabe calcular consumos por
periodo el solo a partir de esto -- listo para el Panel de Energia
oficial de HA (Configuracion -> Ajustes del panel de energia -> Red
electrica: consumo/vertido).
"""

from __future__ import annotations

import logging
import math
import os
import threading

import json_store
from datetime import datetime

STORE_PATH = os.environ.get("GRID_ENERGY_PATH", "/data/grid_energy.json")

# Hueco maximo entre dos llamadas que se integra como energia real -- un
# hueco mas largo (addon parado horas, reloj del sistema saltando...) se
# descarta ENTERO en vez de integrarlo, para no inflar el acumulado con
# una estimacion inventada sobre un intervalo que no se pudo medir de
# verdad. Mismo criterio de "nunca inventar dato" que el resto del repo.
log = logging.getLogger(__name__)

MAX_INTEGRATION_GAP_HOURS = 2.0
# Un contador externo que "salta" mas que esto entre dos lecturas no es
# consumo: es un contador que cayo a 0 y volvio, o se sustituyo. 3 dias a
# 10 kW son 720 kWh; se toma un margen sobre lo fisicamente posible en una
# vivienda, y por encima se reancla sin sumar.
MAX_COUNTER_STEP_KWH = 800.0
# Techo fisico de potencia de una vivienda y holgura por el retraso con que
# HA refresca el contador (la lectura puede llevar ~2 min de atraso). Un
# incremento mayor que MAX_HOUSE_KW x (tiempo desde la ultima lectura +
# holgura) no es consumo: es un contador que cayo a 0 y volvio.
MAX_HOUSE_KW = 50.0
COUNTER_LAG_SLACK_HOURS = 120.0 / 3600.0
COUNTER_STEP_MARGIN_KWH = 0.1

_lock = threading.RLock()


def _naive_local(dt: datetime) -> datetime:
    """Toda fecha que entre aqui, a la MISMA convencion: naive en hora local.

    BUG REAL, y de los que tumban el ciclo entero: `run_cycle` trabaja con
    `datetime.now()` (naive, local) y `energy_recovery` escribia
    `datetime.now(timezone.utc)` (consciente). Restarlas lanza
    `TypeError: can't subtract offset-naive and offset-aware datetimes`, y eso
    aborta `run_cycle` en CADA ejecucion.

    Y aunque no lanzara seria igual de malo: mezclar UTC con hora local daria
    un intervalo desplazado por el huso, o sea energia inventada.

    Se normaliza aqui, en el punto por el que pasan todas, en vez de confiar
    en que cada llamante use la convencion correcta.
    """
    if dt.tzinfo is not None:
        return datetime.fromtimestamp(dt.timestamp())   # conserva `fold` (hora repetida)
    return dt


def _default() -> dict:
    return {"imported_kwh": 0.0, "exported_kwh": 0.0, "last_update": None}


def _load() -> dict:
    data = json_store.load(STORE_PATH)
    merged = _default()
    if isinstance(data, dict):
        merged.update(data)
    return merged


def _save(data: dict) -> None:
    # Copia en memoria + volcado a disco diferido y atomico: ver json_store.py
    # (este fichero se reescribia entero en cada ciclo de planificacion).
    json_store.save(STORE_PATH, data)


def accumulate(now: datetime, imported_w: float | None, exported_w: float | None) -> dict:
    """Integra por rectangulo simple usando el tiempo transcurrido desde
    la ULTIMA llamada real -- nunca un intervalo fijo asumido (`cycle_
    seconds`), para no arrastrar error si un ciclo tarda mas o llega por
    el disparador reactivo fuera de horario. La PRIMERA llamada tras un
    reinicio no integra nada (no hay "antes" con el que calcular un
    intervalo real), solo fija el punto de partida — mismo criterio que
    `_temp_ema`/EMAs del resto del repo con su primera lectura."""
    now = _naive_local(now)
    with _lock:
        data = _load()
        last_iso = data.get("last_update")
        if last_iso is not None:
            try:
                last = _naive_local(datetime.fromisoformat(last_iso))
                # Restar en hora consciente (`astimezone()` sobre una naive la
                # toma como local con su horario de verano): restando las naive,
                # el adelanto de hora de marzo daba 1 h de mas y entraba en el
                # margen de 2 h como consumo.
                elapsed_s = (now.astimezone() - last.astimezone()).total_seconds()
                # En octubre la hora repetida pierde su marca al guardarse en texto y
                # salia 1 h de mas: el instante absoluto no tiene esa ambiguedad.
                if data.get("last_ts") is not None and data.get("last_ts_for") == last_iso:
                    elapsed_s = now.timestamp() - float(data["last_ts"])
                dt_hours = max(0.0, elapsed_s) / 3600.0
                if dt_hours <= MAX_INTEGRATION_GAP_HOURS:
                    # Se acota el signo: estos dos acumulados se publican como
                    # `total_increasing` y HA interpreta un `total_increasing`
                    # que BAJA como un reset de contador (con el salto que eso
                    # mete en las graficas del Panel de Energia). `exported_w`
                    # sale del sensor CRUDO del usuario, y un medidor que
                    # reporte el vertido en negativo restaba del acumulado.
                    # `None` NO es cero: significa "no hay sensor que lo mida".
                    # Un cero se acumula (no suma nada, pero es un dato real);
                    # un None no toca el contador, para que no parezca que hay
                    # una medida de 0 W donde no hay medicion ninguna.
                    if imported_w is not None:
                        data["imported_kwh"] += (max(0.0, imported_w) / 1000.0) * dt_hours
                    if exported_w is not None:
                        data["exported_kwh"] += (max(0.0, exported_w) / 1000.0) * dt_hours
            except ValueError:
                pass
        data["last_update"] = now.isoformat()
        data["last_ts"], data["last_ts_for"] = now.timestamp(), data["last_update"]
        _save(data)
        return data


def from_counters(imported_kwh: float | None, exported_kwh: float | None, now: datetime) -> dict:
    """Acumula a partir de CONTADORES externos en kWh, en vez de integrar
    potencia nosotros.

    Es bastante mas exacto, y no por poco. Integrar potencia significa
    muestrear una señal que salta de 139 a 493 W en segundos y multiplicar
    cada muestra por el tiempo transcurrido: el error depende de en que
    instante caiga cada muestra. Medido contra un Shelly Pro 3EM real, la
    desviacion diaria iba de +58% a -22% sin patron. Un contador de energia
    lo integra en continuo dentro del propio aparato: su incremento ES la
    energia del periodo, sin muestreo de por medio.

    Solo se suman los INCREMENTOS. Si un contador baja (se reinicio el
    aparato, se sustituyo) no se resta ni se cuenta el valor entero como
    consumo -- se toma como punto de partida nuevo y se sigue desde ahi.
    """
    # Marca de tiempo en EPOCH (no en hora local naive): un cambio de hora
    # de otono o un reloj que retrocede no puede dar un intervalo negativo que
    # baje el limite y descarte un incremento legitimo.
    now_epoch = now.timestamp()
    now = _naive_local(now)
    with _lock:
        data = _load()
        previos = data.get("counters") or {}
        for clave, valor in (("imported_kwh", imported_kwh), ("exported_kwh", exported_kwh)):
            if valor is None:
                continue
            valor = float(valor)
            if not math.isfinite(valor):
                continue
            anterior = previos.get(clave)
            marcas = data.get("counters_ts") or {}
            if anterior is not None:
                delta = valor - float(anterior)
                limite = MAX_COUNTER_STEP_KWH
                try:
                    dt_h = (now_epoch - float(marcas[clave])) / 3600.0
                    # dt < 0 = el reloj retrocedio: no se puede acotar por tiempo,
                    # queda solo el techo absoluto.
                    if dt_h >= 0:
                        limite = min(limite, MAX_HOUSE_KW * (dt_h + COUNTER_LAG_SLACK_HOURS) + COUNTER_STEP_MARGIN_KWH)
                except (KeyError, TypeError, ValueError):
                    pass  # sin marca previa (o en formato antiguo): solo el techo absoluto
                if 0 < delta <= limite:
                    data[clave] += delta
                elif delta > limite:
                    log.warning("Contador %s: salto de %.3f kWh en menos de lo fisicamente posible "
                                "(limite %.3f) -- se reancla sin sumarlo.", clave, delta, limite)
                # delta < 0: el contador externo se reinicio. Ni se resta ni se
                # cuenta entero -- solo se reancla mas abajo.
            previos[clave] = valor
            marcas[clave] = now_epoch
            data["counters_ts"] = marcas
        data["counters"] = previos
        data["last_update"] = now.isoformat()
        _save(data)
        return data


def forget_counters(claves) -> None:
    """Borra el ancla de un contador externo que ya NO esta declarado. Si se
    vuelve a declarar dias despues, su primera lectura solo ancla (sin esto se
    sumaria el salto entero, contando dos veces lo ya integrado por potencia)."""
    with _lock:
        data = _load()
        previos = data.get("counters") or {}
        marcas = data.get("counters_ts") or {}
        cambiado = False
        for c in claves:
            if c in previos or c in marcas:
                previos.pop(c, None); marcas.pop(c, None); cambiado = True
        if cambiado:
            data["counters"] = previos
            data["counters_ts"] = marcas
            _save(data)


def add_energy(imported_wh: float, exported_wh: float, now: datetime) -> dict:
    """Suma energia YA MEDIDA y reposiciona el punto de partida.

    Lo usa la reconstruccion del hueco de un reinicio (ver energy_recovery.py):
    esos kWh no salen de integrar la potencia de ahora, salen del historico
    real de HA. Al fijar `last_update` a `now` se evita ademas que la primera
    llamada a `accumulate` vuelva a contar el mismo hueco -- lo contaria por
    segunda vez, y encima mal.
    """
    with _lock:
        data = _load()
        data["imported_kwh"] += max(0.0, imported_wh) / 1000.0
        data["exported_kwh"] += max(0.0, exported_wh) / 1000.0
        data["last_update"] = _naive_local(now).isoformat()
        _save(data)
        return data


def reset_baseline(now: datetime) -> dict:
    """Fija el punto de partida SIN integrar nada.

    Para el arranque cuando el hueco no se ha podido reconstruir: es preferible
    no contabilizar ese rato a rellenarlo extrapolando la potencia instantanea
    del momento del arranque sobre un intervalo que nadie midio.
    """
    with _lock:
        data = _load()
        data["last_update"] = _naive_local(now).isoformat()
        _save(data)
        return data


def set_totals(imported_kwh: float, exported_kwh: float, since: str | None = None) -> dict:
    """Fija los dos acumulados a valores concretos -- para dejarlos alineados
    con un historico recien reconstruido (ver `/api/energy/backfill_history`).

    Tambien reinicia `last_update`: la siguiente vuelta de `accumulate` solo
    fija el punto de partida sin integrar el hueco, para no sumar de golpe el
    tiempo que haya pasado durante la reconstruccion."""
    with _lock:
        data = _load()
        data["imported_kwh"] = max(0.0, float(imported_kwh))
        data["exported_kwh"] = max(0.0, float(exported_kwh))
        data["last_update"] = None
        if since is not None:
            data["since"] = since
        _save(data)
        return data


def totals() -> dict:
    return _load()

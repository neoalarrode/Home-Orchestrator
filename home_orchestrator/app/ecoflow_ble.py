"""
Cliente para el puente BLE — un custom_component GENERICO aparte en Home
Assistant (neoalarrode/Battery-Orchestrator-BLE-Bridge), no codigo de este
addon: Battery Orchestrator corre en su propio contenedor Docker sin
acceso a Bluetooth, asi que el habla BLE de verdad lo hace ese componente
(dentro del proceso de HA Core, unico sitio con acceso real al adaptador
Bluetooth y a los ESPHome BT Proxy) y aqui solo se le piden cosas por
SERVICIOS de HA — mismo patron que ya usa `climate_link.py` para
descubrir zonas de Climate Orchestrator, aqui aplicado a control real, no
solo lectura.

El puente es generico de marca (campo "brand" en cada servicio, hoy solo
existe "ecoflow"), pero ESTE modulo sigue siendo especifico de EcoFlow a
proposito — el mismo patron que ya usa `battery_exec.py` para despachar
por "ecoflow_mode": el dia que se sume otra marca, seria un modulo nuevo
tipo `<marca>_ble.py` con las mismas 4 funciones, no un cambio aqui.

Los 5 servicios del puente (ver su propio repositorio):
  battery_orchestrator_ble_bridge.discover
  battery_orchestrator_ble_bridge.get_state
  battery_orchestrator_ble_bridge.set_charging_task
  battery_orchestrator_ble_bridge.set_discharging_task
  battery_orchestrator_ble_bridge.disconnect
"""

from __future__ import annotations

import functools
import threading
import time

import ha_client

DOMAIN = "battery_orchestrator_ble_bridge"
BRAND = "ecoflow"

# El pairing/handshake BLE puede tardar varios segundos de verdad (mas
# aun a traves de un ESPHome BT Proxy, un salto de red de mas frente a un
# adaptador local) — un timeout HTTP normal de la app se quedaria corto.
BLE_CALL_TIMEOUT_SECONDS = 40

# Si una conexion fresca falla (timeout, fuera de alcance...), no se
# reintenta hasta que pase este enfriamiento -- sin esto, un sitio que
# pide `fresh=True` cada pocos segundos (ver _live_sensor_loop en
# main.py) machacaria la bateria con un intento de conexion tras otro sin
# ningun respiro, lo que en la practica empeora la inestabilidad en vez
# de arreglarla (el propio ESPHome BT Proxy o el dispositivo pueden
# necesitar un momento para quedar disponibles otra vez).
FRESH_RETRY_COOLDOWN_SECONDS = 60

# Cache del ultimo estado conocido por direccion + lock por direccion
# (nunca dos conexiones BLE a la vez a la MISMA bateria desde hilos
# distintos de esta app -- `/api/live` sondeado cada 5s por el dashboard,
# el bucle de fondo cada ~10s, el ciclo de planificacion, el menu de
# puertos MPPT... todos piden el estado de las mismas baterias. Sin esto,
# conexiones concurrentes a un mismo dispositivo BLE pueden colisionar en
# el puente y dejar el ciclo de planificacion esperando indefinidamente).
_state_cache: dict[str, dict] = {}
_state_cache_ts: dict[str, float] = {}
_state_cache_lock = threading.Lock()

# Una lectura guardada mas vieja que esto ya NO se sirve como si fuera actual.
# BUG REAL: la cache no caducaba nunca, asi que si Bluetooth dejaba de
# responder se seguia leyendo la ultima potencia (p.ej. 3 kW cargando)
# durante horas, y ese valor se integraba en los contadores de energia. Con
# `None` el llamante cae a Cloud (modo hybrid) o no acumula nada.
STATE_CACHE_MAX_AGE_SECONDS = 180


def _cached(address: str) -> dict | None:
    with _state_cache_lock:
        ts = _state_cache_ts.get(address)
        if ts is None or (time.time() - ts) > STATE_CACHE_MAX_AGE_SECONDS:
            return None
        return _state_cache.get(address)
_address_locks: dict[str, threading.Lock] = {}
_address_locks_guard = threading.Lock()
_last_fresh_attempt: dict[str, float] = {}
_last_fresh_failed: dict[str, bool] = {}


def state_age(address: str) -> float:
    """Segundos desde la ultima lectura buena (infinito si no hay ninguna)."""
    with _state_cache_lock:
        ts = _state_cache_ts.get(address)
    return float("inf") if ts is None else time.time() - ts


def last_read_failed(address: str) -> bool:
    """La ultima lectura por Bluetooth de esta bateria no llego (lo guardado es de antes)."""
    return bool(_last_fresh_failed.get(address))


# Ultima orden que no llego, por bateria. Durante este rato, quien pueda elegir
# (modo hibrido) prueba antes por la nube: cada intento por Bluetooth a un equipo
# que no contesta son BLE_CALL_TIMEOUT_SECONDS de espera.
ORDER_FAILED_SECONDS = 60
_order_failed_at: dict[str, float] = {}


def _note_order(fn):
    """Apunta si la orden llego o no."""
    @functools.wraps(fn)
    def wrapper(address, *args, **kwargs):
        ok = False
        try:
            ok = fn(address, *args, **kwargs)
            return ok
        finally:
            if ok:
                _order_failed_at.pop(address, None)
            else:
                _order_failed_at[address] = time.monotonic()
    return wrapper


def order_failed_recently(address: str) -> bool:
    """La ultima orden por Bluetooth a esta bateria no llego, y hace poco."""
    at = _order_failed_at.get(address)
    return at is not None and time.monotonic() - at < ORDER_FAILED_SECONDS


def _lock_for(address: str) -> threading.Lock:
    with _address_locks_guard:
        lock = _address_locks.get(address)
        if lock is None:
            lock = threading.Lock()
            _address_locks[address] = lock
        return lock


def discover() -> list[dict] | None:
    """Dispositivos EcoFlow vistos por Bluetooth ahora mismo (sin conectar
    a ninguno) — `None` si el puente no esta instalado o no respondio."""
    resp = ha_client.call_service_with_response(
        DOMAIN, "discover", {"brand": BRAND}, timeout=BLE_CALL_TIMEOUT_SECONDS,
    )
    return resp.get("devices") if resp else None


def get_state(address: str, user_id: str, *, fresh: bool = False) -> dict | None:
    """
    Devuelve el ultimo estado conocido de esta bateria — `None` si
    todavia no hay ningun dato de verdad, nunca un cero inventado.

    `fresh=False` (por defecto — lo usa TODO el camino de lectura normal:
    planificacion, `/api/live`, previsión solar...): SOLO lee la caché,
    JAMAS abre una conexion BLE nueva ni espera a nada — si no hay nada
    en caché todavia, se devuelve `None` al instante. Es lo que hace
    posible que, en modo Híbrido, un Bluetooth caido no bloquee ni un
    segundo la lectura: el llamante ve `None` enseguida y cae a Cloud sin
    esperar ningun timeout. Bluetooth y Cloud coexisten sin pisarse — uno
    no bloquea al otro.

    `fresh=True` (solo lo usa `_live_sensor_loop`, cada ~10s en su propio
    hilo de fondo): esta es la UNICA via que de verdad conecta por BLE
    (hasta 30-40s de emparejamiento) y actualiza la caché para que el
    resto de la app la vaya viendo — con lock por direccion (nunca dos
    conexiones a la vez a la MISMA bateria) y un enfriamiento de
    `FRESH_RETRY_COOLDOWN_SECONDS` tras un fallo (para no reintentar
    conectar cada 10s sin descanso si Bluetooth esta caido; en cuanto
    vuelva a responder, esta misma via lo detecta sola y retoma BLE).
    """
    if not fresh:
        return _cached(address)

    with _lock_for(address):
        last_attempt = _last_fresh_attempt.get(address)
        if (
            last_attempt is not None
            and _last_fresh_failed.get(address)
            and (time.time() - last_attempt) < FRESH_RETRY_COOLDOWN_SECONDS
        ):
            return _cached(address)  # puede ser None, es correcto asi
        _last_fresh_attempt[address] = time.time()
        state = ha_client.call_service_with_response(
            DOMAIN, "get_state",
            {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}},
            timeout=BLE_CALL_TIMEOUT_SECONDS,
        )
        _last_fresh_failed[address] = state is None
        if state:
            with _state_cache_lock:
                _state_cache[address] = state
                _state_cache_ts[address] = time.time()
        return state


@_note_order
def set_charging_task(
    address: str, user_id: str,
    enable: bool | None = None, power_limit_w: float | None = None, target_soc: float | None = None,
) -> bool:
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}}
    if enable is not None:
        extra["enable"] = enable
    if power_limit_w is not None:
        extra["power_limit_w"] = power_limit_w
    if target_soc is not None:
        extra["target_soc"] = target_soc
    resp = ha_client.call_service_with_response(DOMAIN, "set_charging_task", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))


@_note_order
def set_discharging_task(
    address: str, user_id: str, enable: bool | None = None, power_limit_w: float | None = None,
) -> bool:
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}}
    if enable is not None:
        extra["enable"] = enable
    if power_limit_w is not None:
        extra["power_limit_w"] = power_limit_w
    resp = ha_client.call_service_with_response(DOMAIN, "set_discharging_task", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))


# Cuatro controles adicionales del STREAM (ver eflib/devices/stream_ac*.py
# en Battery-Orchestrator-BLE-Bridge, vendorizado de rabits/ha-ef-ble) —
# mismo patron de servicio HA que los dos de arriba. Requieren que el
# puente tenga registrados los servicios correspondientes (ver ese repo).
@_note_order
def set_base_load(address: str, user_id: str, watts: float) -> bool:
    """Carga base que entrega la unidad en modo semiautomatico (puente >= 0.5.0)
    -- la usa el seguimiento de carga (load_follower.py), que hace de contador."""
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}, "watts": max(0.0, float(watts))}
    resp = ha_client.call_service_with_response(DOMAIN, "set_base_load", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))


def set_backup_reserve(address: str, user_id: str, pct: float) -> bool:
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}, "pct": pct}
    resp = ha_client.call_service_with_response(DOMAIN, "set_backup_reserve", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))


def set_feed_grid(address: str, user_id: str, enable: bool) -> bool:
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}, "enable": enable}
    resp = ha_client.call_service_with_response(DOMAIN, "set_feed_grid", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))


def set_outlet(address: str, user_id: str, outlet: int, enable: bool) -> bool:
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}, "outlet": outlet, "enable": enable}
    resp = ha_client.call_service_with_response(DOMAIN, "set_outlet", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))


def set_grid_import_limit(address: str, user_id: str, watts: float) -> bool:
    extra = {"brand": BRAND, "address": address, "credentials": {"user_id": user_id}, "watts": watts}
    resp = ha_client.call_service_with_response(DOMAIN, "set_grid_import_limit", extra, timeout=BLE_CALL_TIMEOUT_SECONDS)
    return bool(resp and resp.get("ok"))

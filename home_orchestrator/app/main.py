from __future__ import annotations

import json
import math
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.serving import make_server

import anomaly_store
import battery_exec
import load_follower
import capacity_store
import climate_link
import device_registry
import config_store
import energy_budget
import cycle_planner
import deferrable_exec
import deferrable_scheduler
import deferrable_store
import efficiency_store
import ecoflow_ble
import ecoflow_cloud
import ecoflow_login
import forecast_store
import grafana_sync
import grid_energy_store
import grid_flow
import internet_failover
import ha_client
import ha_statistics
import json_store
import ha_websocket
import history_store
import lifetime_store
import monotonic_sensor
import pv_source
import savings_store
import energy_mqtt
import outlet_energy_store
import power_reserve
import solar_energy_store
import tariff_source

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("battery_orchestrator")

app = Flask(__name__, static_folder="static", template_folder="templates")

# Puerto adicional, expuesto directamente por el add-on (ver "ports" en
# config.yaml), para poder ver el panel sin pasar por el Ingress de Home
# Assistant — pensado para dejarlo fijo en una tablet de pared con una app
# tipo WallPanel/Fully Kiosk. Es SOLO LECTURA: ni expone la configuracion
# (nombres de entidades, api key de Forecast.Solar...) ni permite forzar
# "Ejecutar ciclo ahora", porque a diferencia de Ingress no lleva delante
# la autenticacion de Home Assistant. El puerto normal (Ingress) sigue
# teniendo acceso completo como siempre.
WALLPANEL_PORT = int(os.environ.get("WALLPANEL_PORT", 8098))
WALLPANEL_ALLOWED_GET = {"/", "/api/status", "/api/live", "/api/savings", "/api/battery_health", "/api/anomaly"}

# Puerto adicional de acceso COMPLETO (lectura y escritura), pensado para
# acceder desde dentro de la red local sin pasar por Ingress — p.ej. desde
# automaciones externas, scripts o herramientas de administracion que
# necesiten llamar a endpoints de configuracion. Al igual que Ingress,
# no lleva ninguna restriccion de ruta ni metodo; a diferencia del
# wallpanel (8098), si expone /api/config, /api/run_now, etc.
# ADVERTENCIA: no expongas este puerto a Internet sin autenticacion.
FULL_ACCESS_PORT = int(os.environ.get("FULL_ACCESS_PORT", 8097))


@app.before_request
def _restrict_wallpanel_port():
    if request.environ.get("SERVER_PORT") != str(WALLPANEL_PORT):
        return None  # peticion por Ingress (u otro puerto): sin restriccion
    if request.method == "GET" and request.path in WALLPANEL_ALLOWED_GET:
        return None
    return jsonify({
        "error": "No disponible desde el puerto de solo lectura (wallpanel). "
                 "Configura el add-on desde el panel lateral de Home Assistant.",
    }), 403


# WebSocket reactivo hacia HA (ver ha_websocket.py): en cuanto cambia un
# sensor que nos interesa, dispara una reevaluacion del ciclo de
# planificacion al instante, en vez de esperar al proximo `cycle_seconds`.
# `_reactive_trigger` sigue coalescendo varios cambios seguidos en una
# sola ejecucion mas (ver ReactiveTrigger.worker_loop), pero SIN el
# margen minimo por defecto entre ejecuciones (`min_interval_seconds=0`,
# a diferencia de Climate, que mantiene los 5s de fabrica) -- a peticion
# expresa del usuario de tiempo real riguroso, no una pausa fija tras
# cada ciclo. Seguro de bajar a 0 porque ya no es la unica proteccion:
# el debounce a nivel de COMANDO en battery_exec.py (no de ciclo) es
# quien de verdad evita machacar EcoFlow/HA con ordenes repetidas: sin
# el, bajar esto a 0 SI hubiera sido peligroso. El ciclo periodico sigue
# funcionando igual, como respaldo si el WebSocket se cae.
# Consumo en vivo promediado para planificar la hora actual (ver
# cycle_planner.LiveLoadSmoother): el instantaneo oscilaba con el propio plan.
_live_load_smoother = cycle_planner.LiveLoadSmoother()

_reactive_trigger = ha_websocket.ReactiveTrigger(lambda: _run_cycle_locked(), min_interval_seconds=0)
# Conexion COMPARTIDA del core -- ver ha_websocket.shared(). El callback ya no
# va en el constructor: con la conexion compartida cada plugin se registra con
# su propia clave, y solo se le avisa de las entidades que EL vigila.
_ha_ws_client = ha_websocket.shared()
_ha_ws_client.subscribe("battery", lambda entity_id, new_state: _reactive_trigger.trigger())
# Un cambio de SOC/potencia que llega por el feed MQTT de EcoFlow (fuera de
# cualquier sensor de HA vigilado, ver `_watched_entities_from_cfg`) no
# disparaba por si solo una reevaluacion -- esperaba al backstop periodico
# o a que cambiara algun otro sensor mientras tanto. El dato en si ya era
# en vivo (feed MQTT continuo, `_live_sensor_loop` cada 10s); lo que
# faltaba era enganchar ESE canal al mismo disparador reactivo.
ecoflow_cloud.set_live_update_callback(lambda: _reactive_trigger.trigger())

_state_lock = threading.Lock()
_last_status = {
    "last_run": None,
    "plan": [],
    "distribution": None,
    "log_lines": [],
    "skipped_batteries": [],
    "pv_now_actual": None,
    "current_soc_pct": None,
    "next_punta": None,
    "next_tariff_change": None,
    "energy_flow": None,
    "consumption_comparison": None,
    "anomaly": None,
    "deferrable_loads": [],
    "soc_forecast": None,
    "climate_orchestrator": None,
    "error": None,
}

ANOMALY_NOTIFICATION_ID = "battery_orchestrator_anomaly"

# Los sensores que este addon publica en HA (mas abajo) no necesitan
# actualizarse cada `cycle_seconds` (30-60s tipico) para ser utiles: ni el
# precio/tramo ni el estado cambian de verdad a ese ritmo. Publicarlos sin
# mas en cada ciclo escribe una fila nueva en el recorder de HA cada vez
# (aunque el valor no haya cambiado) y, en el caso de
# "sensor.battery_orchestrator_grid_signal", dispara una reevaluacion
# reactiva en CADA zona de Climate Orchestrator que lo escuche - en una
# instalacion con muchas entidades esto es carga real y evitable. Se
# publica como mucho cada PUBLISH_MIN_INTERVAL_SECONDS, salvo la PRIMERA
# vez (para no dejar al resto de HA sin dato ninguno mientras arranca).
_PROCESS_START_MONOTONIC = time.monotonic()
SKIPPED_BATTERY_GRACE_SECONDS = 60
# Ultimo SOC bueno de cada bateria {id: (soc_pct, monotonic)}: si una bateria no
# responde en un ciclo se sigue CONTANDO su energia en el plan (no se le mandan
# ordenes) mientras el dato tenga menos de esto. BUG REAL (11-dic): al omitir la
# STREAM Ultra X (3,84 kWh) desaparecia su energia del total, el plan creia no
# llegar a la reserva de la punta y ponia a cargar las otras tres a 3,6 kW; al
# volver la Ultra X paraba -- 8 cambios en 50 min y el SOC publicado saltando.
PLANNING_SOC_MAX_AGE_SECONDS = 900
_last_good_soc: dict[str, tuple[float, float]] = {}
_last_cache_soc_log = 0.0
PUBLISH_MIN_INTERVAL_SECONDS = 0
# Se publica en cuanto el valor cambia (decision del usuario, 3-nov: "segun
# obtenemos datos nuevos"); un valor IGUAL al ultimo publicado solo se reenvia
# cada PUBLISH_HEARTBEAT_SECONDS, para que la entidad reaparezca sola tras un
# reinicio de HA (un estado creado por REST no sobrevive al reinicio).
PUBLISH_HEARTBEAT_SECONDS = 300
# Medido el 28-dic: los enchufes de las baterias mandaban ~8.500 lecturas por hora a
# HA (casi la mitad de todo lo de Energy) por bailar unos vatios. Los cambios de menos de
# OUTLET_MIN_CHANGE_W se publican como mucho cada SMALL_CHANGE_SECONDS.
OUTLET_MIN_CHANGE_W = 25
SMALL_CHANGE_SECONDS = 10
_last_published_at: dict[str, float] = {}
_last_published_value: dict[str, tuple] = {}
# Ciclo de fondo y peticiones API (p.ej. un recalculo manual que tambien
# publique sensores) pueden llamar a _publish_sensor_throttled casi a la
# vez -- sin lock, dos hilos podian leer "toca publicar" a la vez para el
# mismo entity_id y mandar la peticion HTTP duplicada a HA.
_publish_lock = threading.Lock()


def _publish_sensor_throttled(entity_id: str, state, attributes: dict,
                               min_interval: float = PUBLISH_MIN_INTERVAL_SECONDS, mqtt: bool = False,
                               min_change: float = 0.0) -> None:
    """Publica un sensor a HA, como mucho una vez cada `min_interval`.

    CADA sensor es independiente. Antes esta funcion dejaba escapar la
    excepcion de `publish_sensor` (que hace `raise_for_status`), y los sitios
    que llaman agrupan VARIAS publicaciones bajo un solo `try`: un fallo
    transitorio de HA en la primera -- un timeout, un 500 al reiniciar --
    se llevaba por delante las siguientes, que tenian su valor perfectamente
    calculado y listo. Y el log no decia cual habia fallado.

    Al fallar NO se marca la hora a proposito: asi el siguiente ciclo
    reintenta en vez de quedarse callado el intervalo entero. Con el
    throttle marcado, un fallo puntual dejaba el sensor sin actualizar
    bastante mas de lo que costo el fallo.
    """
    if state is None:
        # Publicar un hueco deja la entidad en "None" y ensucia el historico:
        # mejor no tocarla y conservar el ultimo valor bueno.
        return
    with _publish_lock:
        now_ts = time.time()
        last = _last_published_at.get(entity_id)
        if last is not None and (now_ts - last) < min_interval:
            return
        value = (state, json.dumps(attributes, sort_keys=True, default=str))
        if min_change and last is not None and (now_ts - last) < SMALL_CHANGE_SECONDS:
            prev = _last_published_value.get(entity_id)
            # Un cambio pequeño espera; encenderse o apagarse del todo, no.
            if prev is not None and prev[1] == value[1] and abs(state - prev[0]) < min_change \
                    and bool(state) == bool(prev[0]):
                return
        if (last is not None and _last_published_value.get(entity_id) == value
                and (now_ts - last) < PUBLISH_HEARTBEAT_SECONDS):
            return
        try:
            # `mqtt`: por MQTT Discovery (entidad con unique_id, se le puede
            # asignar zona en HA); sin broker, por REST como siempre.
            if not (mqtt and energy_mqtt.publish(entity_id, state, attributes)):
                ha_client.publish_sensor(entity_id, state, attributes)
        except Exception:
            log.warning(
                "No se ha podido publicar %s en HA (se reintenta en el proximo ciclo)",
                entity_id, exc_info=True,
            )
            return
        _last_published_at[entity_id] = now_ts
        _last_published_value[entity_id] = value


CLIMATE_POWER_SENSOR = "sensor.battery_orchestrator_climate_power"
CLIMATE_SPLIT_PATH = os.environ.get("CLIMATE_SPLIT_PATH", "/data/climate_split.json")
# Dias de historico de la potencia de climatizacion antes de usar la previsión
# de Climate: hace falta para quitar del historico la calefaccion de otros dias
# (si no, se contaria dos veces).
CLIMATE_SPLIT_MIN_DAYS = 3
# Hasta aqui el historico de climatizacion contaba 400-600 W fantasma por aire en
# reposo (habia horas con mas climatizacion que consumo total de la casa). Restarlo
# dejaria la base por los suelos y a Energy sin reserva: no se usa hasta que todos
# los dias que se promedian sean posteriores (12-dic).
CLIMATE_SPLIT_CLEAN_SINCE = "2026-12-11T16:00:00"


def _apply_climate_forecast(cfg: dict, load_forecast: list[float], climate_live: dict, horizon: int,
                            history_days: int, now: datetime, base_forecast=None) -> tuple[list[float], list[float]]:
    """Previsión de consumo = (historico SIN climatizacion) + (lo que Climate
    preve gastar cada hora). Decision del usuario (4-nov): con frio, Energy
    guardaba la reserva de un dia normal. Devuelve (previsión, base sin
    climatizacion). Sin Climate, sin previsión fiable de TODAS sus zonas o sin
    CLIMATE_SPLIT_MIN_DAYS de historico, todo sigue como antes."""
    if not (cfg.get("climate_orchestrator_zones") or []):
        return load_forecast, load_forecast
    # El historico de la potencia de climatizacion: lo que permite separarla.
    _publish_sensor_throttled(CLIMATE_POWER_SENSOR, round(float(climate_live.get("total_w") or 0.0)), {
        "device_class": "power", "state_class": "measurement", "unit_of_measurement": "W",
        "friendly_name": "Battery Orchestrator Potencia de climatizacion",
    })
    split = json_store.load(CLIMATE_SPLIT_PATH) or {}
    if not split.get("since"):
        split = {"since": now.isoformat()}
        json_store.save(CLIMATE_SPLIT_PATH, split)
    min_days = CLIMATE_SPLIT_MIN_DAYS
    if str(split["since"]) < CLIMATE_SPLIT_CLEAN_SINCE:
        split = {"since": CLIMATE_SPLIT_CLEAN_SINCE, "full_window": True}
        json_store.save(CLIMATE_SPLIT_PATH, split)
    if split.get("full_window"):
        min_days = max(min_days, history_days)
    try:
        days = (now - datetime.fromisoformat(split["since"])).total_seconds() / 86400
    except (TypeError, ValueError):
        days = 0.0
    forecast = climate_live.get("heat_forecast")
    if days < min_days or not forecast:
        return load_forecast, load_forecast
    if base_forecast is None:
        return load_forecast, load_forecast
    # BUG (12-dic, antes de que llegara a usarse): se restaba la mediana de la
    # climatizacion a la mediana del consumo. Con aires que van a ratos esas dos
    # medianas no son del mismo dia (ver ha_client._combined_forecast): se resta
    # dia a dia. Donde Climate no llega a prever, el consumo tipico completo.
    base = base_forecast()
    combined = [base[i] + forecast[i] if i < len(forecast) else load_forecast[i] for i in range(len(load_forecast))]
    return combined, base


def _int_setting(section: dict, key: str, default: int, lo: int, hi: int) -> int:
    """Ajuste entero de la configuracion, tolerante a un campo del formulario
    en blanco (llega como `None`): antes `int(None)` lanzaba TypeError en CADA
    ciclo y el planificador se quedaba parado hasta corregir el campo."""
    try:
        value = int(section.get(key))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


# El resumen de cada ciclo (una linea por bateria, por carga diferible, y la
# decision de la hora) se escribia en el log en CADA ciclo: con el ciclo
# reactivo eso eran ~115 ciclos por minuto y unas 14.000 lineas cada 20 minutos
# (medido), casi todas identicas a las del ciclo anterior -- el log rotaba tan
# rapido que los avisos de verdad duraban minutos. Se escribe cuando CAMBIA
# algo, y como latido cada cierto tiempo aunque no cambie nada.
LOG_HEARTBEAT_SECONDS = 600
_last_logged: dict[str, tuple[tuple, float]] = {}
# El sufijo de "orden ya enviada" aparece y desaparece cada vez que se reafirma
# una orden: no es un cambio de decision, no cuenta para comparar.
_LOG_VOLATILE_SUFFIX = " [misma orden ya enviada hace poco, omitida]"


# Cambios solo de CIFRAS (la potencia de carga se ajusta unos vatios casi cada
# ciclo, el SOC una decima): una linea por bateria cada 2 s toda la noche.
LOG_NUMBERS_ONLY_SECONDS = 60
_LOG_NUMBERS = re.compile(r"\d+(?:\.\d+)?(?= ?(?:W|%))")


def _log_lines_if_changed(group: str, lines: list[str]) -> None:
    signature = tuple(line.replace(_LOG_VOLATILE_SUFFIX, "") for line in lines)
    now_ts = time.time()
    last = _last_logged.get(group)
    if last is not None:
        age = now_ts - last[1]
        if last[0] == signature and age < LOG_HEARTBEAT_SECONDS:
            return
        if age < LOG_NUMBERS_ONLY_SECONDS and (
                [_LOG_NUMBERS.sub("#", x) for x in last[0]] == [_LOG_NUMBERS.sub("#", x) for x in signature]):
            return
    _last_logged[group] = (signature, now_ts)
    for line in lines:
        log.info(line)


_ecoflow_missing_main_sn_warned: set[str] = set()


def _battery_from_cfg(b: dict, cfg: dict) -> battery_exec.Battery:
    """
    `cfg` (config completa, no solo la entrada de esta bateria) hace falta
    para las baterias EcoFlow: las credenciales de la cuenta (Access/Secret
    Key) son globales de la instalacion, no se repiten en cada bateria.
    """
    source = b.get("source") or "ha"
    ecoflow_mode = b.get("ecoflow_mode") if source == "ecoflow" else None
    # BUG REAL, confirmado por fuzzing adversarial: `Battery.ecoflow_set_
    # charging_task`/`..._discharging_task` en modo cloud (`via_cloud()`,
    # battery_exec.py) exigen `ecoflow_main_sn` -- sin el, NINGUN comando
    # de carga/descarga llega nunca al equipo real, ciclo tras ciclo, con
    # el unico rastro un "AVISO" por ciclo mezclado con el resto del log.
    # Si TODO un grupo enlazado se queda sin esa unidad principal resuelta
    # (config a medias, o la API nunca llego a resolverla), el grupo
    # entero pierde control real de forma indefinida. Se avisa alto y
    # claro UNA vez por bateria, en vez de dejar que se note solo mirando
    # el log linea a linea.
    if ecoflow_mode in ("cloud", "hybrid") and not b.get("ecoflow_main_sn") and b["id"] not in _ecoflow_missing_main_sn_warned:
        _ecoflow_missing_main_sn_warned.add(b["id"])
        log.warning(
            "Bateria EcoFlow '%s' en modo %s sin `ecoflow_main_sn` resuelto -- los comandos de "
            "carga/descarga por Cloud NUNCA llegaran al equipo real mientras falte (la API no "
            "ha podido identificar la unidad principal del grupo, o la configuracion esta a "
            "medias). Revisa el alta de esta bateria.",
            b.get("name") or b["id"], ecoflow_mode,
        )
    return battery_exec.Battery(
        id=b["id"],
        name=b["name"],
        capacity_wh=float(b["capacity_wh"]),
        soc_sensor=b.get("soc_sensor") or "",
        charge_switch=b.get("charge_switch") or "",
        discharge_switch=b.get("discharge_switch") or "",
        max_charge_w=float(b.get("max_charge_w", 1200)),
        max_discharge_w=float(b.get("max_discharge_w", 1200)),
        min_soc_pct=float(b.get("min_soc_pct", 3)),
        max_soc_pct=float(b.get("max_soc_pct", 100)),
        charge_power_limit_entity=b.get("charge_power_limit_entity") or None,
        discharge_power_limit_entity=b.get("discharge_power_limit_entity") or None,
        source=source,
        ecoflow_mode=ecoflow_mode,
        ecoflow_sn=b.get("ecoflow_sn") or None,
        ecoflow_main_sn=b.get("ecoflow_main_sn") or None,
        ecoflow_ble_address=b.get("ecoflow_ble_address") or None,
        ecoflow_access_key=cfg.get("ecoflow_access_key") or None if ecoflow_mode in ("cloud", "hybrid") else None,
        ecoflow_secret_key=cfg.get("ecoflow_secret_key") or None if ecoflow_mode in ("cloud", "hybrid") else None,
        ecoflow_user_id=cfg.get("ecoflow_user_id") or None if ecoflow_mode in ("bluetooth", "hybrid") else None,
        ecoflow_max_out_w=_ecoflow_max_out_w(b, cfg),
    )


def _ecoflow_max_out_w(b: dict, cfg: dict) -> float | None:
    """Limite de salida que informa el equipo (cache BLE, sin conectar)."""
    if (b.get("source") or "ha") != "ecoflow" or not b.get("ecoflow_ble_address") or not cfg.get("ecoflow_user_id"):
        return None
    state = ecoflow_ble.get_state(b["ecoflow_ble_address"], cfg["ecoflow_user_id"]) or {}
    try:
        value = float(state.get("max_ac_out_power"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _watched_entities_from_cfg(cfg: dict) -> set[str]:
    """
    Que sensores de HA le interesa escuchar al WebSocket reactivo (ver
    ha_websocket.py) — cualquiera cuyo cambio deberia disparar una
    reevaluacion del ciclo de planificacion antes del proximo `cycle_seconds`.
    Las baterias EcoFlow (BLE/Cloud) NO son entidades de HA — se leen por su
    propio canal (BLE bridge, MQTT), asi que no aportan nada aqui; su
    frescura ya la cubre `_live_sensor_loop`/el ciclo periodico.
    """
    watched: set[str] = set()
    watched.add(cfg.get("load_sensor") or "")
    watched.add(cfg.get("export_sensor") or "")
    watched.add(cfg.get("net_grid_sensor") or "")
    # Contadores de energia del medidor: su cambio dispara el ciclo, que es
    # lo que los suma al acumulado y lo publica (ver run_cycle).
    watched.add(cfg.get("grid_import_energy_sensor") or "")
    watched.add(cfg.get("grid_export_energy_sensor") or "")
    if (cfg.get("tariff") or {}).get("mode") == "pvpc_sensor":
        watched.add((cfg.get("tariff") or {}).get("pvpc_sensor") or "")
    for array in cfg.get("pv_arrays") or []:
        watched.add(array.get("current_sensor") or "")
    for b in cfg.get("batteries") or []:
        if (b.get("source") or "ha") != "ha":
            continue
        watched.add(b.get("soc_sensor") or "")
        watched.add(b.get("power_sensor") or "")
        watched.add(b.get("net_power_sensor") or "")
        watched.add(b.get("charge_power_sensor") or "")
    for load in cfg.get("deferrable_loads") or []:
        watched.add(load.get("power_sensor") or "")
    watched.discard("")
    return watched


_ecoflow_group_key_warned: set[str] = set()


def _ecoflow_group_key(b: dict, address: str | None) -> str:
    """Identificador del GRUPO enlazado al que pertenece esta bateria EcoFlow.

    Hace falta porque la potencia que reportan tanto BLE (`battery_power`) como
    Cloud (`powGetBpCms`) es la del grupo entero, no la de la unidad: sin
    agrupar, cada bateria declarada suma el mismo dato otra vez.

    En modo `hybrid`/`cloud`, `ecoflow_main_sn` lo resuelve la propia API
    (`get_main_sn`) y es el identificador real del grupo -- todas las unidades
    enlazadas comparten el mismo. En BLE PURO no hay forma de saberlo: el alta
    por Bluetooth hace `setdefault("ecoflow_main_sn", sn)` (ver
    `_reconcile_ecoflow_sn_from_ble`), asi que cada unidad acaba con su propio
    SN como main_sn. En ese caso se devuelve una clave propia por unidad, que
    equivale a NO agrupar (comportamiento anterior) y se avisa una vez: es
    preferible a inventarse un grupo que no se puede verificar, pero deja el
    problema visible en el log en vez de en silencio."""
    main_sn = b.get("ecoflow_main_sn")
    own_sn = b.get("ecoflow_sn")
    if main_sn and main_sn != own_sn:
        return main_sn  # grupo resuelto por la API: varias unidades lo comparten
    if main_sn and own_sn and main_sn == own_sn:
        # Puede ser la unidad PRINCIPAL de un grupo (correcto) o una unidad de
        # BLE puro cuyo main_sn se relleno con su propio SN (no agrupable).
        return main_sn
    key = own_sn or address or b.get("id") or ""
    if b.get("ecoflow_mode") == "bluetooth" and key and key not in _ecoflow_group_key_warned:
        _ecoflow_group_key_warned.add(key)
        log.warning(
            "Bateria EcoFlow en modo Bluetooth sin `ecoflow_main_sn` resuelto: no se puede "
            "saber a que grupo pertenece, asi que su potencia se cuenta por separado. Si "
            "tienes varias unidades ENLAZADAS en modo Bluetooth puro, el total puede salir "
            "multiplicado -- pasalas a modo Hibrido para que la API resuelva el grupo.",
        )
    return key


def _ecoflow_group_owners(batteries_cfg: list[dict]) -> dict[str, str]:
    """Que bateria de cada grupo se queda con la potencia del grupo.

    La potencia que reportan BLE y Cloud es la del GRUPO entero, asi que solo
    puede contarse una vez. Hasta ahora se la quedaba la PRIMERA que apareciera
    en la lista de configuracion -- o sea, un detalle del orden en que el
    usuario dio de alta las baterias decidia a cual se le atribuia toda la
    energia del grupo. Arbitrario y, peor, inestable: reordenar la lista movia
    la energia de una unidad a otra.

    Ahora se la queda la unidad PRINCIPAL (`ecoflow_sn == ecoflow_main_sn`),
    que es la que de verdad reporta el dato del grupo y no depende del orden.
    Si en un grupo no hay ninguna principal declarada, se cae a la primera --
    mismo comportamiento que antes, pero solo en ese caso.

    Devuelve {clave_de_grupo: id_de_bateria}.
    """
    owners: dict[str, str] = {}
    primeras: dict[str, str] = {}
    for b in batteries_cfg:
        if (b.get("source") or "ha") != "ecoflow":
            continue
        clave = _ecoflow_group_key(b, b.get("ecoflow_ble_address"))
        primeras.setdefault(clave, b.get("id"))
        main_sn, own_sn = b.get("ecoflow_main_sn"), b.get("ecoflow_sn")
        if main_sn and own_sn and main_sn == own_sn:
            owners[clave] = b.get("id")  # la principal manda
    for clave, bid in primeras.items():
        owners.setdefault(clave, bid)
    return owners


# Techo de sensatez para CUALQUIER lectura de potencia en vivo (red, batería,
# solar) ANTES de dejarla entrar en una integración de energía -- ver los
# incidentes reales del 27/08 y de la noche del 30-31/08: un glitch puntual
# de un sensor de origen (Shelly, puente BLE/Cloud de una batería EcoFlow...)
# devolvió un valor absurdamente alto UNA sola vez, y como nada lo frenaba se
# integró tal cual -- saltos de miles de kWh en acumulados `total_increasing`
# que HA nunca corrige solo (se arrastran para siempre en el histórico). No
# es un límite de lo que esta instalación puede dar de verdad (la potencia
# contratada es mucho menor) -- es deliberadamente holgado, solo para
# atrapar valores que NINGÚN sensor real de esta instalación podría reportar.
# Se DESCARTA el ciclo entero para esa lectura (como si el sensor no hubiera
# respondido) -- nunca se recorta ("clampea") al techo: un valor recortado
# seguiría siendo un dato inventado, solo que una mentira más pequeña.
IMPLAUSIBLE_POWER_CEILING_W = 30000.0


def _plausible_power_w(
    value: float | None, context: str, ceiling_w: float = IMPLAUSIBLE_POWER_CEILING_W,
) -> float | None:
    """Filtro de última línea contra lecturas de potencia disparatadas antes
    de que lleguen a cualquier integración de energía -- ver
    `IMPLAUSIBLE_POWER_CEILING_W` arriba para el porqué. `context` es solo
    para el log (qué sensor/batería era), no cambia el comportamiento."""
    if value is None:
        return None
    if not abs(value) <= ceiling_w:   # asi tambien cae un nan
        log.warning(
            f"Lectura de potencia descartada por inverosímil ({context}): "
            f"{value} W (techo {ceiling_w} W) -- se trata como sensor sin dato este ciclo"
        )
        return None
    return value


def _live_battery_charge_discharge_w(batteries_cfg: list[dict], cfg: dict) -> tuple[float, float, bool]:
    """
    Carga y descarga TOTAL de todas las baterias AHORA MISMO, leido en vivo
    de HA (nunca de la previsión del planificador) — misma logica de
    power_sensor_mode que ya usa `/api/live` para cada bateria por separado,
    aqui sumada para reconstruir el flujo de energia real de la instalacion
    completa (ver `run_cycle`, "energy_flow"). Bateria sin ningun sensor de
    potencia declarado simplemente no aporta nada a la suma — nunca un cero
    inventado que esconda que falta ese dato.

    El tercer valor (`any_data`) distingue "ninguna bateria tiene sensor
    declarado" (no hay dato de verdad, 0.0 seria un cero inventado) de
    "las baterias SI tienen sensor y ahora mismo miden 0W" (0.0 real) —
    quien llama necesita saber cual de los dos casos es para decidir si
    cae a la previsión del planificador o no.

    Baterias EcoFlow en modo "bluetooth" (ver ecoflow_ble.py): `battery_power`
    es del GRUPO/pack entero, NO por unidad -- docstring desactualizado,
    ver el "BUG REAL" mas abajo en el propio codigo para el porque. Esta
    funcion calcula el AGREGADO de todo el sistema de baterias (para el
    flujo de energia total de la instalacion), asi que usar el agregado
    del grupo aqui es lo correcto -- no confundir con `_live_battery_totals`
    (usado por capacidad/salud), que SI necesita el dato por unidad
    (`grid_power`, ver su propio comentario).

    Baterias EcoFlow en modo "cloud" (ver ecoflow_cloud.py): `powGetBpCms`
    es la potencia AGREGADA de todo el grupo (system real-time aggregated
    battery power), no hay forma de saber por el API cuanto pone CADA
    unidad enlazada por separado — asi que solo se cuenta UNA VEZ por
    grupo (la entrada cuyo `ecoflow_sn` coincide con el `ecoflow_main_sn`,
    sea cual sea el orden en que el usuario las haya declarado), nunca
    sumando el mismo dato varias veces por tener varias baterias del mismo
    grupo declaradas. En modo "hybrid" se intenta primero BLE (preciso,
    por unidad) y solo se cae al agregado de Cloud si BLE no responde.
    """
    total_charge_w = 0.0
    total_discharge_w = 0.0
    any_data = False
    ecoflow_main_sns_counted: set[str] = set()
    group_owners = _ecoflow_group_owners(cfg["batteries"])
    for b in batteries_cfg:
        source = b.get("source") or "ha"
        net_power = None
        if source == "ecoflow":
            ecoflow_mode = b.get("ecoflow_mode")
            if ecoflow_mode in ("bluetooth", "hybrid"):
                address, user_id = b.get("ecoflow_ble_address"), cfg.get("ecoflow_user_id")
                # BUG REAL, reportado por el usuario y confirmado contra su
                # sistema STREAM de 4 unidades: `battery_power` del puente BLE es
                # la potencia del GRUPO ENTERO, no de esta unidad -- el
                # comentario de arriba afirmaba lo contrario. Encaja con el
                # convenio del propio puente, que ya distingue `battery_level`
                # (grupo) de `battery_level_main` (unidad): `battery_power`, sin
                # sufijo `_main`, es el del grupo.
                #
                # Sin desduplicar, CADA bateria declarada del grupo sumaba la
                # potencia completa: con 4 unidades, todo lo que depende de esta
                # suma salia x4 -- el sensor de potencia publicado a HA (que
                # ademas alimenta `true_load_forecast`), el flujo de energia, la
                # reconstruccion de consumo en modo "combined" y los totales del
                # Panel de Energia. Se cuenta UNA vez por grupo, igual que ya se
                # hacia con el agregado de Cloud.
                group_key = _ecoflow_group_key(b, address)
                if group_key in ecoflow_main_sns_counted:
                    pass  # el grupo ya aporto su potencia en otra bateria de esta vuelta
                elif group_owners.get(group_key) != b.get("id"):
                    pass  # no es la unidad dueña del grupo (ver _ecoflow_group_owners)
                elif address and user_id:
                    state = ecoflow_ble.get_state(address, user_id)
                    if state and state.get("battery_power") is not None:
                        net_power = float(state["battery_power"])
                        ecoflow_main_sns_counted.add(group_key)
            if net_power is None and ecoflow_mode in ("cloud", "hybrid"):
                main_sn = b.get("ecoflow_main_sn")
                access_key, secret_key = cfg.get("ecoflow_access_key"), cfg.get("ecoflow_secret_key")
                if (main_sn and main_sn not in ecoflow_main_sns_counted
                        and group_owners.get(main_sn, b.get("id")) == b.get("id")
                        and access_key and secret_key):
                    client = ecoflow_cloud.get_client(access_key, secret_key)
                    state = client.get_live_state(main_sn, required_fields=("powGetBpCms",)) if client else None
                    if state and state.get("powGetBpCms") is not None:
                        net_power = float(state["powGetBpCms"])
                        ecoflow_main_sns_counted.add(main_sn)
        else:
            mode = b.get("power_sensor_mode") or ("separate" if b.get("power_sensor") or b.get("charge_power_sensor") else "none")
            if mode == "combined" and b.get("net_power_sensor"):
                net_power = ha_client.get_numeric_state(b.get("net_power_sensor"), default=None)
            elif mode == "separate":
                charge = (
                    ha_client.get_numeric_state(b.get("charge_power_sensor"), default=None)
                    if b.get("charge_power_sensor") else None
                )
                power = ha_client.get_numeric_state(b.get("power_sensor"), default=None) if b.get("power_sensor") else None
                if charge is not None or power is not None:
                    net_power = abs(charge or 0.0) - abs(power or 0.0)
        net_power = _plausible_power_w(net_power, f"batería {b.get('name', b.get('id'))}")
        if net_power is None:
            continue
        any_data = True
        if net_power > 0:
            total_charge_w += net_power
        else:
            total_discharge_w += abs(net_power)
    return total_charge_w, total_discharge_w, any_data


def _energy_counter_kwh(entity_id: str | None) -> float | None:
    """Lectura de un contador de energia acumulada en kWh (convierte Wh/MWh
    segun su `unit_of_measurement`). `None` si no esta declarado o no responde
    -- nunca un 0: un contador que no se lee no aporta incremento."""
    if not entity_id:
        return None
    try:
        st = ha_client.get_state(entity_id)
        raw = str(st.get("state", "")).strip().lower()
        if raw in ("unavailable", "unknown", "none", ""):
            return None
        value = float(raw)
        if not math.isfinite(value):
            return None
        unit = (st.get("attributes") or {}).get("unit_of_measurement", "kWh")
        return value / 1000.0 if unit == "Wh" else value * 1000.0 if unit == "MWh" else value
    except Exception:
        return None


def _net_grid_now_w(cfg: dict, label: str = "net_grid_sensor") -> float | None:
    """Red neta en el punto de conexion AHORA MISMO (positivo importando). Si el
    seguimiento de carga esta leyendo el contador directamente (Shelly por RPC,
    1/s), se usa esa lectura: es la misma medida que la entidad de HA pero sin
    los ~15 s de retraso con que HA la refresca. Si no, la entidad de HA."""
    follower = globals().get("_load_follower")
    meter = follower.meter_now_w() if follower is not None else None
    if meter is not None:
        return _plausible_power_w(meter, f"{label} (contador directo)")
    return _plausible_power_w(ha_client.get_numeric_state(cfg.get("net_grid_sensor"), default=None), label)


def _read_for_reserve() -> dict:
    cfg = config_store.load_config()
    charge_w, _discharge_w, ok = _live_battery_charge_discharge_w(cfg["batteries"], cfg)
    return {"contracted_w": float(cfg["general"].get("contracted_power_w") or 0),
            "grid_w": _net_grid_now_w(cfg), "charge_w": charge_w if ok else 0.0,
            "grid_charging": _charge_source_now == "grid"}


_power_reserve = power_reserve.PowerReserve(_read_for_reserve, lambda: _reactive_trigger.trigger())


def _live_export_w(cfg: dict, known_net_grid_w: float | None = None) -> float | None:
    """
    Vertido a red AHORA MISMO, leido en vivo — deriva del mismo modo
    "separado vs unificado" que gobierna "Consumo de la casa"
    (`load_sensor_mode`). Nunca cuenta como "consumo de la casa" ni afecta
    a `contracted_power_w`/grid_w, porque el excedente vertido no pasa por
    la linea contratada — es puramente informativo.

    `known_net_grid_w`: si quien llama ya ha leido `net_grid_sensor` este
    mismo ciclo (para reconstruir el consumo, ver run_cycle/api_live), se
    pasa aqui para no volver a pedirselo a HA por lo mismo.

    `None` significa "no hay dato de verdad" (sin sensor declarado, o el
    sensor no responde ahora mismo) — nunca un cero inventado; quien llama
    debe tratarlo como "vertido no disponible", no como "0W de verdad".
    """
    mode = cfg.get("load_sensor_mode") or "separate"
    if mode == "combined" and cfg.get("net_grid_sensor"):
        net = known_net_grid_w if known_net_grid_w is not None else _net_grid_now_w(cfg, "net_grid_sensor (vertido)")
        return max(0.0, -net) if net is not None else None
    if cfg.get("export_sensor"):
        return _plausible_power_w(
            ha_client.get_numeric_state(cfg.get("export_sensor"), default=None), "export_sensor")
    return None


_ecoflow_ble_reconcile_last_try: dict[str, datetime] = {}
ECOFLOW_BLE_RECONCILE_INTERVAL_SECONDS = 120


def _reconcile_ecoflow_ble_addresses(cfg: dict) -> None:
    """
    En modo Hibrido, una bateria EcoFlow se puede dar de alta solo con lo
    que el descubrimiento encontro en ese momento -- si el dispositivo no
    se estaba anunciando por Bluetooth justo entonces, se añade solo con
    el SN de Cloud, sin direccion BLE. Aqui se reintenta el descubrimiento
    BLE cada par de minutos para esas baterias pendientes y, en cuanto el
    dispositivo aparezca por Bluetooth (se empareja por SN, que el puente
    devuelve tambien en el descubrimiento BLE), se vincula sola -- sin que
    el usuario tenga que volver a pasar por "Buscar baterias EcoFlow" a
    mano ni perder lo ya guardado.
    """
    pending = [
        b for b in cfg["batteries"]
        if b.get("source") == "ecoflow" and b.get("ecoflow_mode") == "hybrid"
        and b.get("ecoflow_sn") and not b.get("ecoflow_ble_address")
    ]
    if not pending:
        return

    now = datetime.now()
    due = [
        b for b in pending
        if now - _ecoflow_ble_reconcile_last_try.get(b["id"], datetime.min)
        >= timedelta(seconds=ECOFLOW_BLE_RECONCILE_INTERVAL_SECONDS)
    ]
    if not due:
        return
    for b in due:
        _ecoflow_ble_reconcile_last_try[b["id"]] = now

    devices = ecoflow_ble.discover()
    if not devices:
        return  # puente sin instalar o sin nada visible ahora mismo -- se reintenta en el proximo turno

    by_sn = {d.get("sn"): d for d in devices if d.get("sn")}
    for b in due:
        d = by_sn.get(b.get("ecoflow_sn")) or by_sn.get(b.get("ecoflow_main_sn"))
        if d and d.get("address"):
            # Solo se toca ESTE campo, sobre la config recien leida: guardar el
            # `cfg` entero (cargado al empezar el ciclo) pisaba lo que se
            # hubiera cambiado desde la interfaz mientras tanto.
            config_store.update_battery(cfg, b["id"], {"ecoflow_ble_address": d["address"]})
            log.info(f"[{b.get('name')}] vinculada automaticamente por Bluetooth ({d['address']}) — ya no depende solo de Cloud")


def _reconcile_ecoflow_sn_from_ble(cfg: dict) -> None:
    """
    Espejo de `_reconcile_ecoflow_ble_addresses` en la otra direccion: una
    bateria Hibrida dada de alta solo por Bluetooth (antes de que el
    usuario cambiara a Hibrido, o simplemente sin haber pasado nunca por
    el descubrimiento de Cloud) tiene direccion BLE pero NO `ecoflow_sn`
    -- sin el, el fallback a Cloud (`_read_ecoflow_soc_pct_via_cloud` en
    battery_exec.py) no tiene con que identificar el dispositivo y se
    queda sin datos en cuanto Bluetooth falla, aunque Cloud funcione
    perfectamente. El propio estado BLE ya trae el SN del dispositivo
    (`state["sn"]`, ver adapter.py del puente) -- en cuanto se tenga una
    lectura conocida (de la cache, sin forzar una conexion nueva solo
    para esto) se usa para completar el hueco solo, sin que el usuario
    tenga que volver a pasar por el descubrimiento a mano.
    """
    pending = [
        b for b in cfg["batteries"]
        if b.get("source") == "ecoflow" and b.get("ecoflow_mode") == "hybrid"
        and b.get("ecoflow_ble_address") and not b.get("ecoflow_sn")
    ]
    if not pending:
        return

    user_id = cfg.get("ecoflow_user_id")
    if not user_id:
        return

    for b in pending:
        state = ecoflow_ble.get_state(b["ecoflow_ble_address"], user_id)  # cache, no fuerza conexion
        sn = state.get("sn") if state else None
        if sn:
            updates = {"ecoflow_sn": sn}
            if "ecoflow_main_sn" not in b:
                updates["ecoflow_main_sn"] = sn
            config_store.update_battery(cfg, b["id"], updates)
            log.info(f"[{b.get('name')}] SN vinculado automaticamente desde BLE ({sn}) — ya puede caer a Cloud si Bluetooth falla")


_ecoflow_main_sn_last_try: dict[str, datetime] = {}
ECOFLOW_MAIN_SN_RETRY_SECONDS = 600


def _reconcile_ecoflow_main_sn(cfg: dict) -> None:
    """Completa `ecoflow_main_sn` (la unidad principal del grupo) en las
    baterias EcoFlow cloud/hibridas que se quedaron sin el.

    BUG REAL, visto en produccion: dos de cuatro unidades de un mismo grupo
    estaban dadas de alta sin `ecoflow_main_sn` (alta por Bluetooth, o la API no
    respondio en ese momento). Sin el, (1) su respaldo por Cloud no puede mandar
    ninguna orden -- si Bluetooth falla se quedan sin control -- y (2) no se
    sabe que pertenecen al mismo grupo que las demas (ver
    `battery_exec._ecoflow_group_plan`). Antes solo se avisaba en el log; la API
    lo resuelve a partir del numero de serie de cualquier unidad, asi que se
    pregunta y se guarda. Como mucho un intento cada 10 minutos por bateria.
    """
    access_key, secret_key = cfg.get("ecoflow_access_key"), cfg.get("ecoflow_secret_key")
    if not (access_key and secret_key):
        return
    now = datetime.now()
    # Tambien las que YA tienen principal: los grupos cambian (1-nov: la Ultra X
    # salio a un grupo propio y Energy siguio tratando las cuatro como un grupo
    # con ella de principal). Se vuelve a preguntar cada 10 minutos y se corrige.
    pending = [
        b for b in cfg["batteries"]
        if b.get("source") == "ecoflow" and b.get("ecoflow_mode") in ("cloud", "hybrid")
        and b.get("ecoflow_sn")
        and now - _ecoflow_main_sn_last_try.get(b["id"], datetime.min)
        >= timedelta(seconds=ECOFLOW_MAIN_SN_RETRY_SECONDS)
    ]
    for b in pending:
        _ecoflow_main_sn_last_try[b["id"]] = now
        main_sn = ecoflow_cloud.get_main_sn(access_key, secret_key, b["ecoflow_sn"])
        if main_sn and main_sn != b.get("ecoflow_main_sn"):
            config_store.update_battery(cfg, b["id"], {"ecoflow_main_sn": main_sn})
            if b.get("ecoflow_main_sn"):
                log.info(f"[{b.get('name')}] ha cambiado de grupo: principal {b['ecoflow_main_sn']} -> {main_sn}")
            else:
                log.info(f"[{b.get('name')}] unidad principal del grupo resuelta por la API de EcoFlow — ya puede recibir ordenes por Cloud")
    # Suscripcion al MQTT de la nube de TODAS las unidades cloud/hibridas desde el
    # arranque. La lista de tareas (`allTimerTask`) solo llega en el estado
    # completo que la nube manda ~cada minuto a quien este suscrito; antes la
    # suscripcion del grupo se hacia al intentar la primera orden por la nube (el
    # respaldo cuando falla Bluetooth), justo cuando ya hacia falta, y la orden se
    # descartaba. 1-nov: el grupo del Despacho nunca la tuvo.
    client = ecoflow_cloud.get_client(access_key, secret_key)
    if client is not None:
        for b in cfg["batteries"]:
            if b.get("source") == "ecoflow" and b.get("ecoflow_mode") in ("cloud", "hybrid"):
                for sn in {b.get("ecoflow_sn"), b.get("ecoflow_main_sn")} - {None, ""}:
                    client.ensure_subscribed(sn)


def _stable_battery_key(b) -> str:
    """
    Identidad ESTABLE de una bateria para los acumulados "de por vida"
    (`lifetime_store`: energia cargada/descargada, ciclos equivalentes;
    `capacity_store`: capacidad real estimada / salud) — el id de
    configuracion (`b.id`) es un uuid NUEVO cada vez que se borra y se
    vuelve a dar de alta la misma bateria fisica (p.ej. al pasarla de
    Home Assistant a EcoFlow, o al reconfigurarla desde cero durante unas
    pruebas), lo que hacia que estos contadores parecieran "reiniciarse"
    sin haber pasado nada de verdad. Aqui se usa el identificador mas
    estable disponible: el SN/direccion BLE en EcoFlow (el dispositivo
    fisico, no cambia aunque se borre y se vuelva a añadir), o el sensor
    de SOC declarado en Home Assistant (la entidad real, tampoco cambia).
    Solo si no hay ninguno de los dos (bateria recien creada, sin acabar
    de configurar) se cae al id de configuracion como ultimo recurso.
    """
    if b.source == "ecoflow":
        ident = b.ecoflow_sn or b.ecoflow_ble_address
        if ident:
            return f"ecoflow:{ident}"
    elif b.soc_sensor:
        return f"ha:{b.soc_sensor}"
    return b.id


def _ecoflow_pv_channels_state(cfg: dict, battery_id: str) -> dict[str, float]:
    """
    {"1": watts, "2": watts, ...} con TODOS los puertos MPPT que se hayan
    podido leer ahora mismo de una bateria EcoFlow, uno a uno. En Híbrido
    se intenta primero BLE (mas preciso, sabe de antemano si el puerto
    existe) y se completa con Cloud (MQTT) lo que falte — mismo criterio
    que el resto de lecturas EcoFlow de la app. Base para sumar varios
    puertos de la misma zona (ver `_ecoflow_pv_channels_now_w`) y para el
    menu de descubrimiento (`/api/ecoflow/pv_channels`).
    """
    b = next((x for x in cfg["batteries"] if x["id"] == battery_id), None)
    if not b or b.get("source") != "ecoflow":
        return {}
    ecoflow_mode = b.get("ecoflow_mode")
    result: dict[str, float] = {}

    if ecoflow_mode in ("bluetooth", "hybrid"):
        address, user_id = b.get("ecoflow_ble_address"), cfg.get("ecoflow_user_id")
        if address and user_id:
            state = ecoflow_ble.get_state(address, user_id)
            for ch, info in (state or {}).get("pv_channels", {}).items():
                if info.get("power_w") is not None:
                    result[ch] = float(info["power_w"])

    if ecoflow_mode in ("cloud", "hybrid"):
        access_key, secret_key = cfg.get("ecoflow_access_key"), cfg.get("ecoflow_secret_key")
        sn = b.get("ecoflow_sn")
        if access_key and secret_key and sn:
            client = ecoflow_cloud.get_client(access_key, secret_key)
            state = client.get_live_state(sn, required_fields=tuple(ecoflow_cloud.PV_CHANNEL_QUOTA_FIELDS.values())) if client else None
            if state:
                for ch, val in ecoflow_cloud.pv_channels_from_state(state).items():
                    result.setdefault(ch, val)  # BLE manda si ya lo trajo

    return result


def _ecoflow_pv_channels_now_w(cfg: dict, battery_id: str, channels: list[str]) -> float | None:
    """
    Suma la potencia AHORA MISMO de uno o varios puertos MPPT de la MISMA
    bateria (misma zona/orientacion, p.ej. dos entradas de un mismo
    tejado) — `None` solo si NINGUNO de los puertos pedidos ha reportado
    nada; si alguno si y otro no, se suma el que haya (nunca un cero
    inventado para el que falta, pero tampoco se descarta el dato bueno).
    """
    state = _ecoflow_pv_channels_state(cfg, battery_id)
    vals = [state[str(ch)] for ch in channels if str(ch) in state]
    return _plausible_power_w(sum(vals), f"canales MPPT {channels} de {battery_id}") if vals else None


def _ecoflow_pv_live_overrides(cfg: dict) -> dict[str, float]:
    """
    {array_id: watts_ahora_mismo} para cada array de Configuración → Solar
    vinculado a uno o varios puertos MPPT de una bateria EcoFlow — se pasa
    tal cual a `pv_source.get_pv_forecast_total` (ver `live_now_overrides`),
    que no sabe nada de EcoFlow a proposito.
    """
    overrides = {}
    for a in cfg["pv_arrays"]:
        battery_id, channels = a.get("ecoflow_battery_id"), a.get("ecoflow_pv_channels")
        if not (battery_id and channels):
            continue
        val = _ecoflow_pv_channels_now_w(cfg, battery_id, channels)
        if val is not None:
            overrides[a["id"]] = val
    return overrides


def _live_total_and_surplus(
    combined_mode: bool, base_load_w: float | None, pv_now_w: float | None,
    live_charge_w: float, live_discharge_w: float, battery_ok: bool, export_w: float | None,
) -> tuple[float | None, float | None]:
    """(consumo TOTAL de la casa, excedente solar) AHORA MISMO, o `None` en lo
    que no se pueda saber con medidas.

    En modo "un sensor unificado", `base_load_w` ya ES el consumo total
    reconstruido (sol + red neta + descarga - carga) y el excedente es
    sencillamente sol - consumo.

    En modo "dos sensores", `base_load_w` es SOLO la parte del consumo que
    viene de la red. Dos fallos reales salian de usarlo como si fuera el total:

    - Consumo: hay que sumarle lo que cubren el sol y la descarga de baterias
      (misma cuenta que `/api/live` y que la prevision historica).
    - Excedente: `sol - consumo_de_red` daba TODO el sol como "excedente" en
      cuanto no se importaba nada (600 W de sol con la casa gastando 500 W ->
      "600 W de excedente"). Ese numero es la señal que usa Climate para su
      confort oportunista y la que decide cortar una carga diferible
      interrumpible. Con este sensor el excedente no se puede deducir del
      consumo; lo que SI se mide es a donde va: lo que se vierte (si hay sensor
      de vertido) mas lo que las baterias estan absorbiendo mientras no se
      importa nada. Si se esta importando de red, no hay excedente.
    """
    if base_load_w is None:
        return None, None
    if combined_mode:
        surplus = max(0.0, pv_now_w - base_load_w) if pv_now_w is not None else None
        return base_load_w, surplus

    importing = base_load_w > _IMPORTING_THRESHOLD_W
    # Sol que NO esta alimentando la casa: lo que se vierte y, si no se importa
    # nada, lo que las baterias absorben (cargan con sol, no con red).
    solar_to_batt = min(pv_now_w or 0.0, live_charge_w) if (battery_ok and not importing) else 0.0
    solar_exported = min(max(0.0, (pv_now_w or 0.0) - solar_to_batt), export_w or 0.0)
    total = base_load_w + (pv_now_w or 0.0) - solar_to_batt - solar_exported + (live_discharge_w if battery_ok else 0.0)
    if pv_now_w is None:
        return max(0.0, total), None
    surplus = 0.0 if importing else solar_to_batt + solar_exported
    return max(0.0, total), max(0.0, min(pv_now_w, surplus))


# Por debajo de esto el sensor de consumo de red se considera "sin importar"
# (ruido del medidor alrededor de cero).
_IMPORTING_THRESHOLD_W = 50.0


def _solar_history_sensors(cfg: dict) -> list[str]:
    """Sensores de HA con el HISTORICO de generacion de cada array, para
    reconstruir el consumo de la casa (ver `ha_client.true_load_forecast`).

    BUG REAL, visto en el plan de la instalacion del usuario (consumo previsto
    de 16 W a las 13:00): aqui solo entraban los arrays con `current_sensor`
    de HA. Un array vinculado a un puerto MPPT de una bateria EcoFlow no tiene
    sensor de HA declarado -- su dato en vivo llega por BLE/Cloud -- asi que su
    produccion NO se sumaba al reconstruir el consumo: todo lo que el sol
    cubria directamente desaparecia de la prevision, que a mediodia se hundia
    a casi cero e inventaba un "excedente solar" que no existe.

    Ese dato SI tiene historico en HA: este mismo plugin publica un sensor por
    array (`sensor.battery_orchestrator_solar_<id>`, ver `_live_sensor_loop`).
    Se usa ese, igual que la potencia de bateria ya se lee de
    `sensor.battery_orchestrator_power` en vez de pedir un sensor por equipo.
    """
    sensors: list[str] = []
    for a in cfg.get("pv_arrays") or []:
        if a.get("current_sensor"):
            sensors.append(a["current_sensor"])
        elif a.get("ecoflow_battery_id") and a.get("ecoflow_pv_channels") and a.get("id"):
            sensors.append(f"sensor.battery_orchestrator_solar_{a['id']}")
    return sensors


# Tope de cuanto tiempo "de golpe" se deja integrar en una sola vuelta de
# la acumulacion de energia de baterias (ver mas abajo) — si run_cycle
# estuvo sin ejecutarse un rato (reinicio, fallo...) no se quiere sumar
# ese hueco entero como si hubiera habido la misma potencia todo ese
# tiempo; se descarta ese hueco, igual criterio que SOLAR_ENERGY_MAX_GAP_
# SECONDS.
ENERGY_ACCUMULATE_MAX_GAP_SECONDS = 300
_energy_accumulate_last_ts: float | None = None
# Ultima vez que se aviso de que la energia de bateria no avanzaba. Se avisa de
# tanto en tanto, no en cada ciclo: seria ruido en el log.
_sin_acumular_avisado_ts: float | None = None
SIN_ACUMULAR_AVISO_SEGUNDOS = 900


def run_cycle():
    """Un ciclo completo: leer estado, planificar, repartir, ejecutar."""
    global _energy_budget
    cfg = config_store.load_config()
    # Cada vuelta (periodica o reactiva) refresca que sensores le interesa
    # escuchar al WebSocket -- baterias/sensores pueden cambiar en caliente
    # desde la interfaz, sin reiniciar el add-on.
    _ha_ws_client.set_watched_entities(_watched_entities_from_cfg(cfg), key="battery")
    _reconcile_ecoflow_ble_addresses(cfg)
    _reconcile_ecoflow_sn_from_ble(cfg)
    _reconcile_ecoflow_main_sn(cfg)
    batteries_cfg = cfg["batteries"]
    dry_run = bool(cfg["general"]["dry_run"])
    # (ya no se calcula `cycle_hours`: era el intervalo NOMINAL y su ultimo uso
    # -- el coste para savings_store -- se sustituyo por integracion con el
    # tiempo REAL transcurrido dentro del propio store)

    if not batteries_cfg:
        with _state_lock:
            _last_status.update(last_run=datetime.now().isoformat(),
                                 error="No hay baterias configuradas todavia.")
        return

    batteries = [_battery_from_cfg(b, cfg) for b in batteries_cfg]
    # BUG REAL, confirmado por fuzzing adversarial: dos baterias EcoFlow
    # declaradas por error con el MISMO `ecoflow_sn` (copiar/pegar al darlas
    # de alta) producen la MISMA `_stable_battery_key` -- `lifetime_store`/
    # `capacity_store` fusionan en silencio los acumulados de por vida y la
    # salud estimada de dos baterias FISICAS distintas bajo una unica clave,
    # sin ningun aviso. Como no hay forma de saber cual de las dos declaraciones
    # tiene el SN real (son datos de configuracion, no algo que se pueda
    # verificar contra hardware desde aqui), lo unico honesto es avisar alto
    # y claro para que el usuario lo corrija -- silenciarlo seria dejar que
    # el historico de dos baterias reales se siga mezclando ciclo tras ciclo.
    _seen_stable_keys: dict[str, str] = {}
    for b in batteries:
        key = _stable_battery_key(b)
        if key in _seen_stable_keys:
            log.warning(
                "Baterias '%s' y '%s' comparten el mismo identificador estable (%s) -- "
                "probablemente el mismo ecoflow_sn/soc_sensor declarado dos veces por error. "
                "Sus acumulados de por vida y su salud estimada se estan MEZCLANDO como si "
                "fueran una sola bateria fisica. Revisa la configuracion de baterias.",
                _seen_stable_keys[key], b.name, key,
            )
        else:
            _seen_stable_keys[key] = b.name
    # Suma de potencia MAXIMA declarada de descarga de todas las baterias --
    # un RATING de configuracion, no depende de leer nada a HA, asi que se
    # puede calcular aqui, pronto. Se usa mas abajo para el hueco de
    # descarga disponible AHORA MISMO en la señal de red publicada para
    # Climate Orchestrator ("battery_discharge_headroom_now_w"), SIN tener
    # que esperar a la comprobacion de baterias con SOC disponible que viene
    # despues -- esa señal debe seguir publicandose aunque las baterias no
    # respondan (ver el comentario extenso junto a la publicacion).
    max_discharge_w_all = battery_exec.effective_max_discharge_w(batteries)
    horizon = _int_setting(cfg["general"], "horizon_hours", 48, 1, 168)

    now = datetime.now()
    prices_tiers = tariff_source.get_prices_tiers(cfg["tariff"], now, horizon)

    # Previsión solar: se suman todos los arrays declarados, y la hora
    # ACTUAL (indice 0) se corrige con la generación real medida en cada
    # array que tenga su propio sensor instantáneo declarado — asi no hace
    # falta un sensor agregado en HA para tener varios strings/tejados.
    pv_forecast, pv_now_actual, hybrid_pv_now_w = pv_source.get_pv_forecast_total(
        cfg["pv_arrays"], horizon,
        refresh_seconds=_int_setting(cfg["general"], "pv_refresh_seconds", 1800, 60, 86400),
        live_now_overrides=_ecoflow_pv_live_overrides(cfg), now=now,
    )

    # Consumo real = consumo base (ya sin carga de baterias) + solar (de
    # cada array con sensor instantáneo) + descarga de baterias. Si no hay
    # ningun sensor de baterias/solar declarado, es simplemente el consumo
    # base (funciona igual, solo menos preciso en las horas en que la
    # bateria o el sol cubren gran parte del consumo).
    #
    # Modo "combined" (ver "Consumo de la casa" en Configuración): en vez
    # de un sensor ya neteado, se parte del medidor de red EN BRUTO con
    # signo (`net_grid_sensor`) y se reconstruye el consumo con el balance
    # fisico del panel (sol + red neta + descarga − carga) — mismo criterio
    # tanto para la previsión historica (`true_load_forecast_from_grid`)
    # como para la lectura en vivo, ver mas abajo. La carga/descarga en
    # vivo de baterias se necesita para ese balance, asi que se calcula
    # AQUI (antes de lo habitual) y se reutiliza mas abajo en el flujo de
    # energia "ahora mismo" en vez de volver a pedirla a HA.
    load_sensor = cfg.get("load_sensor")
    load_sensor_mode = cfg.get("load_sensor_mode") or "separate"
    net_grid_sensor = cfg.get("net_grid_sensor")
    history_days = _int_setting(cfg["general"], "history_days_for_load", 10, 1, 60)
    solar_sensors_for_load = _solar_history_sensors(cfg)
    live_charge_w, live_discharge_w, live_battery_data_ok = _live_battery_charge_discharge_w(batteries_cfg, cfg)
    net_grid_now_w = None  # solo se rellena en modo "combined"; se reutiliza mas abajo para el vertido

    # Sensor unico con signo para TODO el sistema (positivo = descargando,
    # negativo = cargando), agnostico de cuantas baterias haya ni de que
    # fabricante sean — ya lo publica `_live_sensor_loop` para el dashboard,
    # asi que la reconstruccion del historico lo reusa en vez de declarar
    # nada nuevo hacia HA. Solo se pasa si hay al menos una bateria; si no,
    # el sensor nunca se llega a publicar y no tendria historico que leer.
    battery_power_sensor = "sensor.battery_orchestrator_power" if batteries_cfg else None

    if load_sensor_mode == "combined" and net_grid_sensor:
        _forecast_fn, _forecast_sensor = ha_client.true_load_forecast_from_grid, net_grid_sensor
        load_forecast = _forecast_fn(
            _forecast_sensor, solar_sensors_for_load, horizon, days=history_days,
            battery_power_sensor=battery_power_sensor,
        )
        net_grid_now_w = _net_grid_now_w(cfg)
        if net_grid_now_w is not None and pv_now_actual is not None and live_battery_data_ok:
            live_base_load_w = max(0.0, pv_now_actual + net_grid_now_w + live_discharge_w - live_charge_w)
        else:
            live_base_load_w = None
    elif load_sensor:
        _forecast_fn, _forecast_sensor = ha_client.true_load_forecast, load_sensor
        load_forecast = _forecast_fn(
            _forecast_sensor, solar_sensors_for_load, horizon, days=history_days,
            battery_power_sensor=battery_power_sensor,
        )
        # Lectura en vivo del consumo base, UNA sola vez por ciclo — se
        # reutiliza tanto para decidir si cortar antes de tiempo una carga
        # diferible interrumpible como para la deteccion de anomalias mas
        # abajo, en vez de pedirsela dos veces a Home Assistant.
        live_base_load_w = ha_client.get_numeric_state(load_sensor, default=None)
    else:
        _forecast_fn = _forecast_sensor = None
        load_forecast = [300.0] * horizon
        live_base_load_w = None

    # Dos cosas que varias partes del ciclo necesitan y que antes cada una
    # calculaba a su manera (y mal, ver `_live_total_and_surplus`): el consumo
    # TOTAL de la casa ahora mismo y el excedente solar real.
    combined_mode = load_sensor_mode == "combined" and bool(net_grid_sensor)
    vertido_now_w = _live_export_w(cfg, known_net_grid_w=net_grid_now_w)
    live_total_load_w, live_surplus_now_w = _live_total_and_surplus(
        combined_mode, live_base_load_w, pv_now_actual,
        live_charge_w, live_discharge_w, live_battery_data_ok, vertido_now_w,
    )

    # Climate Orchestrator, si esta instalado: la lista de zonas NUNCA se
    # descubre sola aqui (ver climate_link.py) — se guarda en config.json
    # cuando el usuario pulsa "Buscar zonas" en la configuracion
    # (`/api/climate/discover`), y este ciclo solo lee su potencia
    # AHORA MISMO a partir de esa lista ya conocida. Sin zonas guardadas
    # (Climate Orchestrator no instalado, o boton nunca pulsado), esto
    # devuelve {"total_w": 0.0, "zones": []} sin pedir nada a HA.
    climate_live = climate_link.read_live_power_w(cfg.get("climate_orchestrator_zones") or [])
    if cfg.get("climate_orchestrator_zones"):
        _publish_heat_pump_sensors(climate_live.get("unmetered_w") or 0.0)
    # Calefaccion/frio: lo que Climate PREVE gastar en vez de la media de otros
    # dias (ver `_apply_climate_forecast`). `base_load_forecast` = la casa SIN
    # climatizacion (para el detector de anomalias, que ya suma la de ahora).
    load_forecast, base_load_forecast = _apply_climate_forecast(
        cfg, load_forecast, climate_live, horizon, history_days, now,
        base_forecast=None if _forecast_fn is None else lambda: _forecast_fn(
            _forecast_sensor, solar_sensors_for_load, horizon, days=history_days,
            battery_power_sensor=battery_power_sensor, subtract_sensor=CLIMATE_POWER_SENSOR))

    # Señal para quien quiera coordinarse con el precio/sol de la casa (hoy,
    # Climate Orchestrator) SIN que haga falta declarar nada a mano en
    # ningun lado: entity_id fijo, siempre el mismo, para que se pueda
    # encontrar sola. DELIBERADAMENTE aqui, ANTES de la comprobacion de
    # baterias que sigue: precio/sol no dependen de que las baterias
    # respondan, y esta señal se queda "pegada" (nadie la vuelve a publicar)
    # si se calcula despues de un `return` anticipado por baterias caidas —
    # justo el caso mas tipico de que haga falta (un hipo de conectividad
    # tras reiniciar HA, por ejemplo), asi que no puede depender de ellas.
    try:
        contracted_power_w = float(cfg["general"].get("contracted_power_w") or 0)
        price_now, tier_now = prices_tiers[0]
        # AHORA MISMO ("solar_surplus_now_w", lo que Climate Orchestrator usa
        # para su banco de confort oportunista) tiene que ser lo mas fresco
        # posible -- ANTES esto usaba pv_forecast[0]/load_forecast[0] (la
        # MEDIA prevista de toda la hora), el mismo criterio "forecast en vez
        # de en vivo" que ya se corrigio para energia de cargas diferibles
        # (ver CHANGELOG v0.54.0). Un nublado pasajero (sol real momentaneo
        # muy por debajo de la media horaria) haria que Climate creyera que
        # hay excedente "ahora mismo" cuando no lo hay; al reves, un pico
        # real de sol por encima de la media se perderia. Mismo patron ya
        # usado en el resto de este fichero (`live_pv_for_deferrable`,
        # `flow_pv_w`): en vivo si hay dato, la media prevista de la hora
        # como fallback si no.
        load_now_for_signal = live_base_load_w if live_base_load_w is not None else load_forecast[0]
        solar_surplus_now = (
            live_surplus_now_w if live_surplus_now_w is not None
            else max(0.0, pv_forecast[0] - load_forecast[0])
        )
        headroom_w = max(0.0, contracted_power_w - load_now_for_signal) if contracted_power_w else None
        forecast = [
            {
                "dt": (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=i)).isoformat(),
                "price": prices_tiers[i][0], "tier": prices_tiers[i][1],
                "solar_surplus_w": round(max(0.0, pv_forecast[i] - load_forecast[i])),
                # Lo que esa hora saldra de la red segun el plan (None = aun sin plan).
                "uncovered_w": _energy_budget["uncovered"].get(
                    now.replace(minute=0, second=0, microsecond=0, tzinfo=None) + timedelta(hours=i)),
            }
            for i in range(horizon)
        ]

        # A peticion expresa del usuario: el dashboard de Grafana mostraba la
        # previsión solar de hoy/mañana desde una integración de HA ajena a
        # este plugin (p.ej. Forecast.Solar nativo) -- inconsistente con el
        # resto del panel, que se alimenta entero de sensores propios. Aqui
        # ya se tiene la MISMA previsión horaria (`pv_forecast`, ya corregida
        # con el historico real de cada array, ver pv_source.py) que decide
        # las cargas/descargas -- se publica tal cual, sin volver a pedir
        # nada a ningun sitio externo.
        #
        # OJO con la semantica: `pv_forecast[0]` es la hora ACTUAL en curso,
        # nunca el principio del dia -- "resto de hoy" (no "hoy completo",
        # que exigiria inventar lo que ya paso) y "mañana completo" (solo si
        # el horizonte llega a cubrir sus 24h enteras; si no, no se publica
        # ESTE ciclo -- mismo criterio de "nunca un dato a medias sin avisar"
        # que el resto del modulo, `_publish_sensor_throttled` conserva el
        # ultimo valor bueno en vez de pisarlo con uno parcial).
        hours_left_today = 24 - now.hour
        solar_forecast_today_wh = sum(pv_forecast[:min(hours_left_today, horizon)])
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_solar_forecast_today",
            round(solar_forecast_today_wh / 1000, 2),
            {
                "unit_of_measurement": "kWh",
                "friendly_name": "Battery Orchestrator Previsión solar (resto de hoy)",
            },
        )
        tomorrow_end = hours_left_today + 24
        if horizon >= tomorrow_end:
            solar_forecast_tomorrow_wh = sum(pv_forecast[hours_left_today:tomorrow_end])
            _publish_sensor_throttled(
                "sensor.battery_orchestrator_solar_forecast_tomorrow",
                round(solar_forecast_tomorrow_wh / 1000, 2),
                {
                    "unit_of_measurement": "kWh",
                    "friendly_name": "Battery Orchestrator Previsión solar (mañana)",
                },
            )
        # Hueco de descarga de bateria DISPONIBLE AHORA MISMO (rating maximo
        # declarado menos lo que ya estan descargando de verdad, medido en
        # vivo, nunca la previsión del planificador) -- para que Climate
        # Orchestrator pueda tratar "las baterias tienen margen para cubrir
        # mas consumo sin tirar de red" igual que trata el excedente solar
        # (ver `_economic_factor` en climate/scheduler.py). Es un TECHO por
        # rating, no ajustado por SOC restante: una bateria casi vacia deja
        # de poder sostener ese hueco y `live_discharge_w` lo refleja solo
        # en el siguiente ciclo (bajando), nunca se inventa cuanto le queda
        # de verdad. None si no hay dato en vivo de ninguna bateria (mismo
        # criterio de "nunca un cero inventado" que el resto de este
        # fichero) -- Climate Orchestrator ya sabe caer a comportamiento
        # solo-solar sin esto.
        battery_discharge_headroom_now_w = (
            max(0.0, max_discharge_w_all - live_discharge_w) if live_battery_data_ok else None
        )
        # Cargando o en reserva las baterias NO cubren nada, por mucha potencia
        # que tengan (12-dic: Climate creia cubiertas las zonas a las 2 de la
        # mañana, con las cuatro cargando de la red).
        if battery_discharge_headroom_now_w is not None and _energy_budget["discharging"] is False and live_discharge_w < 50:
            battery_discharge_headroom_now_w = 0.0
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_grid_signal",
            price_now,
            {
                "unit_of_measurement": "EUR/kWh",
                "tier": tier_now,
                "solar_surplus_now_w": round(solar_surplus_now),
                "battery_discharge_headroom_now_w": (
                    round(battery_discharge_headroom_now_w) if battery_discharge_headroom_now_w is not None else None
                ),
                "contracted_headroom_w": round(headroom_w) if headroom_w is not None else None,
                "energy_budget_severity": _energy_budget["severity"],
                "energy_budget_level": _energy_budget["level"],
                "energy_budget_until": _energy_budget["until"],
                "forecast": forecast,
                # Sensor general de consumo de la casa YA declarado aqui
                # (ver "Consumo de la casa" en Configuración) — se publica
                # para que Climate Orchestrator, si esta instalado, pueda
                # APRENDER solo el consumo de sus actuadores (correlacion
                # contra este mismo sensor, ver su power_model.py) sin que
                # el usuario tenga que declarar el mismo sensor otra vez en
                # ese otro proyecto. Nunca una estimacion inventada por
                # ningun lado: si no hay load_sensor declarado aqui
                # tampoco, esto va vacio y Climate Orchestrator sigue
                # pidiendo su propio sensor a mano, como hoy.
                # En modo "combined" no hay sensor de consumo de HA: el consumo
                # real es el que reconstruye y publica el propio Energy.
                "home_power_sensor": ("sensor.battery_orchestrator_load" if combined_mode else load_sensor) or None,
                "friendly_name": "Battery Orchestrator Grid Signal",
            },
        )
    except Exception as e:  # no tumbar el ciclo si HA no responde
        log.warning(f"No se pudo publicar la señal de red: {e}")

    # Baterias con sensor de SOC caido no cuentan para la planificacion
    # agregada de esta pasada (se excluyen tambien de la ejecucion real
    # en battery_exec.plan_distribution).
    socs = {b.id: b.read_soc_pct() for b in batteries}
    usable_batteries = [b for b in batteries if socs[b.id] is not None]
    skipped = [b.name for b in batteries if socs[b.id] is None]
    if skipped:
        # Nada mas arrancar la cache BLE aun se esta llenando: 13 avisos en 8 s
        # tras cada reinicio (3-nov). Pasado el primer minuto si es un aviso.
        log_fn = log.info if time.monotonic() - _PROCESS_START_MONOTONIC < SKIPPED_BATTERY_GRACE_SECONDS else log.warning
        log_fn(f"Baterias omitidas este ciclo (sensor SOC no disponible): {', '.join(skipped)}")

    if not usable_batteries:
        with _state_lock:
            _last_status.update(last_run=datetime.now().isoformat(),
                                 error="Ninguna bateria tiene el sensor de SOC disponible ahora mismo.")
        return

    # Planificacion con el ultimo SOC conocido de las omitidas (ver
    # PLANNING_SOC_MAX_AGE_SECONDS). La EJECUCION sigue usando `socs` (solo las
    # que responden ahora): a una bateria sin dato no se le manda nada.
    _now_mono = time.monotonic()
    for b in usable_batteries:
        _last_good_soc[b.id] = (socs[b.id], _now_mono)
    planning_socs = dict(socs)
    planning_from_cache = []
    for b in batteries:
        if socs[b.id] is None and b.id in _last_good_soc:
            soc_prev, ts_prev = _last_good_soc[b.id]
            if _now_mono - ts_prev <= PLANNING_SOC_MAX_AGE_SECONDS:
                planning_socs[b.id] = soc_prev
                planning_from_cache.append(f"{b.name} ({soc_prev:.0f}% de hace {int(_now_mono - ts_prev)} s)")
    planning_batteries = [b for b in batteries if planning_socs[b.id] is not None]
    global _last_cache_soc_log
    if planning_from_cache and _now_mono - _last_cache_soc_log >= 60:
        _last_cache_soc_log = _now_mono
        log.info("Plan con el ultimo SOC conocido (sin ordenes este ciclo): %s", ", ".join(planning_from_cache))

    # La decision en si (agregados de capacidad/SOC, modo de prioridad,
    # colchon de reserva y `scheduler.build_plan`) vive en cycle_planner.py
    # como funcion pura, para ejecutar el MISMO codigo en las simulaciones.
    # `load_forecast` sigue siendo la prevision historica para la deteccion de
    # anomalias (compara precisamente lo medido con lo previsto).
    planning_load = cycle_planner.load_with_live_now(
        load_forecast, _live_load_smoother.update(time.time(), live_total_load_w))
    # Eficiencia de ida y vuelta APRENDIDA (efficiency_store), no el 88 % fijo.
    _general_plan = dict(cfg["general"])
    _general_plan["_roundtrip_eff"] = efficiency_store.system_roundtrip(
        [(_stable_battery_key(b), b.capacity_wh) for b in planning_batteries])
    _dec = cycle_planner.decide(now, _general_plan, planning_batteries, planning_socs, pv_forecast, planning_load, prices_tiers)
    plan, reserve_wh = _dec.plan, _dec.reserve_wh
    total_capacity_wh, current_soc_wh, current_soc_pct = _dec.total_capacity_wh, _dec.current_soc_wh, _dec.current_soc_pct

    # Cargas diferibles: se planifican con el mismo plan hora a hora que
    # acaba de calcular el motor de baterias (asi saben en que horas la
    # bateria ya se va a quedar con el excedente solar), y se aplican ya
    # mismo si "ahora" cae dentro de alguna ventana decidida.
    deferrable_loads_cfg = cfg.get("deferrable_loads", [])
    deferrable_log_lines: list[str] = []
    deferrable_live_power: dict[str, float] = {}
    deferrable_expected_now_w = 0.0
    deferrable_schedules: dict[str, dict] = {}
    if deferrable_loads_cfg:
        plan_hours = [hp.dt for hp in plan]
        charge_w_by_hour = [hp.charge_w for hp in plan]
        charge_source_by_hour = [hp.charge_source for hp in plan]
        prices_by_hour = [hp.price for hp in plan]

        for load in deferrable_loads_cfg:
            if not load.get("enabled", True):
                continue
            try:
                schedule = deferrable_scheduler.plan_for_load(
                    load, now, plan_hours, pv_forecast, load_forecast,
                    charge_w_by_hour, charge_source_by_hour, prices_by_hour,
                )
            except Exception:
                # Un fallo al planificar UNA carga diferible no debe tumbar
                # el resto del ciclo: la decision de carga/descarga de las
                # baterias (lo importante) va DESPUES de este bloque y tiene
                # que seguir ejecutandose pase lo que pase aqui.
                log.exception(f"Fallo al planificar la carga diferible '{load.get('name', load.get('id'))}'")
                schedule = None
            if schedule:
                deferrable_schedules[load["id"]] = schedule

        live_surplus_w = (
            live_surplus_now_w if live_surplus_now_w is not None
            else max(0.0, plan[0].pv_w - plan[0].load_w)
        )

        deferrable_log_lines, deferrable_live_power, deferrable_expected_now_w, just_done_once = deferrable_exec.execute(
            deferrable_loads_cfg, deferrable_schedules, now,
            live_surplus_w=live_surplus_w, dry_run=dry_run, room_ready=_power_reserve.ready,
        )
        _log_lines_if_changed("deferrable", deferrable_log_lines)
        for load_id in just_done_once:
            config_store.update_deferrable_load(cfg, load_id, {"done": True})

    now_hp = plan[0]
    budget = energy_budget.compute(plan)
    if budget["level"] != _energy_budget["level"]:
        log.info("Energia hasta la proxima hora barata: %s (falta el %.0f %%) -- Climate se adapta",
                 budget["level"], budget["severity"] * 100)
    _energy_budget = {**budget, "discharging": now_hp.discharge_w > 0,
                      "uncovered": {hp.dt.replace(minute=0, second=0, microsecond=0, tzinfo=None): round(energy_budget.uncovered_w(hp), -1)
                                    for hp in plan}}
    global _charge_source_now
    _charge_source_now = now_hp.charge_source if now_hp.charge_w > 0 else None

    # Precision de la previsión: la primera vez que se ve esta hora se
    # guarda que SOC agregado predice el plan para el final de la misma;
    # cuando la hora cambie, se compara esa prediccion contra el SOC real
    # medido — asi se puede saber si lo que ha pasado se parece a lo
    # previsto o no (p.ej. un consumo inesperado que dispare muy por
    # encima de la previsión de esa hora), en vez de solo mirar cuanta
    # reserva hay acumulada. Ver forecast_store.py.
    predicted_end_of_hour_pct = round(100 * now_hp.soc_wh / total_capacity_wh, 1) if total_capacity_wh else current_soc_pct
    try:
        soc_forecast = forecast_store.record_and_compare(now, predicted_end_of_hour_pct, current_soc_pct)
    except Exception as e:
        log.warning(f"No se pudo actualizar la precision de la previsión: {e}")
        soc_forecast = None

    pv_surplus_now = max(0.0, now_hp.pv_w - now_hp.load_w)
    # Lo que ya se esta autoconsumiendo directo (paneles "hybrid" conectados
    # a una bateria con inversor integrado) no hace falta volver a mandarlo
    # por AC — se descuenta de la carga que SI hay que ordenar por AC.
    ac_charge_w = cycle_planner.ac_charge_for_now(now_hp, hybrid_pv_now_w)
    # Con carga desde red, la importacion total no debe pasar de la potencia
    # contratada aunque el consumo REAL (no el previsto) suba de golpe.
    # Mas lo reservado por quien esta a punto de encender algo (power_reserve.py).
    grid_for_cap_w = net_grid_now_w if net_grid_now_w is not None else live_base_load_w
    if grid_for_cap_w is not None:
        grid_for_cap_w += _power_reserve.pending_w(
            grid_for_cap_w - (live_charge_w if live_battery_data_ok else 0.0))
    ac_charge_w = cycle_planner.cap_grid_charge_for_contract(
        ac_charge_w, now_hp.charge_source, float(cfg["general"].get("contracted_power_w") or 0),
        grid_for_cap_w,
        live_charge_w if live_battery_data_ok else None,
    )
    distribution = battery_exec.plan_distribution(
        batteries, ac_charge_w, now_hp.discharge_w, pv_surplus_w=pv_surplus_now, socs=socs,
        grid_charge=now_hp.charge_source == "grid",
        hours_left=next((i - now.minute / 60 for i, hp in enumerate(plan) if i and hp.tier != now_hp.tier), None),
    )
    # Bateria en prueba de seguimiento de carga: el ciclo no le manda nada (sus
    # tareas y su carga base las gestiona load_follower mientras dure).
    following = _load_follow_test_ids(cfg)
    if following:
        test = (cfg.get("general") or {}).get("load_follow_test") or {}
        rest = []
        for e in distribution["per_battery"]:
            if e["id"] in following:
                continue
            if test.get("hold_others"):
                # El resto, en reposo mientras dure la prueba (ni cargan ni
                # descargan): la bateria en prueba cubre sola la casa y nadie
                # mas tira del mismo contador.
                e = {**e, "enabled": False, "power_w": 0, "note": "en reposo durante la prueba de seguimiento"}
            rest.append(e)
        distribution = {**distribution, "per_battery": rest}
    # Las que estan cargando con excedente las lleva el seguimiento (su limite
    # de carga sigue al contador): el plan no les manda nada mientras tanto.
    solar_charging = _load_follower.solar_charging_ids() if "_load_follower" in globals() else set()
    if solar_charging:
        distribution = {**distribution, "per_battery": [e for e in distribution["per_battery"]
                                                        if e["id"] not in solar_charging]}
    # Las que estan cubriendo un pico por encima del contratado (fuera de la
    # descarga planificada) tampoco: "sin accion" o una carga minima les pondria
    # el limite de descarga a 0 W a media cobertura (22-dic: 220 s a 5-6 kW).
    # (Al acabar una descarga planificada no: ahi manda ya el plan.)
    with _state_lock:
        previous_action = (_last_status.get("distribution") or {}).get("action")
    covering = _load_follow_covering_ids(cfg) if "discharge" not in (distribution["action"], previous_action) else set()
    if covering:
        distribution = {**distribution, "per_battery": [e for e in distribution["per_battery"]
                                                        if e["id"] not in covering]}
    # Ni la que el seguimiento ha cortado porque no acepta ordenes y vertia: repetirle
    # la descarga le devolvia el limite y volvia a verter.
    muted = _load_follow_muted_ids(cfg) if distribution["action"] == "discharge" else set()
    if muted:
        # En standby (carga fuera, descarga a 0 W) y no sin orden: puede haberse
        # quedado cargando con excedente, y solo se la para por la nube.
        distribution = {**distribution, "per_battery": [
            {**e, "enabled": False, "power_w": 0, "note": "no acepta ordenes"} if e["id"] in muted else e
            for e in distribution["per_battery"]]}
    log_lines = battery_exec.execute(batteries, distribution, dry_run=dry_run,
                                     semi_hold_ids=_semi_hold_ids(cfg),
                                     bypass_ids=_outlet_bypass_ids(cfg) if now_hp.tier != "punta" else frozenset())
    if not dry_run:
        _load_follow_forget_prepared(cfg, distribution["per_battery"])
    for b in batteries:
        if b.id in covering:
            log_lines.append(f"[{b.name}] cubriendo un pico por encima de la potencia contratada (la lleva el seguimiento, no el plan)")
    for b in batteries:
        if b.id in muted:
            log_lines.append(f"[{b.name}] no acepta ordenes por Bluetooth: en standby hasta que responda")
    for b in batteries:
        if b.id in solar_charging:
            log_lines.append(f"[{b.name}] cargando con excedente solar (la lleva el seguimiento, no el plan)")
    for b in batteries:
        if b.id in following:
            log_lines.append(f"[{b.name}] en prueba de seguimiento de carga (la controla el seguimiento, no el plan)")

    # Backstop AUTOMATICO de limite de importacion de red para baterias
    # EcoFlow con `ecoflow_allow_grid_import_limit` -- a peticion expresa
    # del usuario, para que aunque haya varias baterias cargando de red a
    # la vez, la importacion total nunca haga que el consumo de la
    # vivienda supere la potencia contratada (margen del 10%). Reutiliza
    # `contracted_power_w`/el consumo en vivo ya calculados mas arriba
    # para la señal de red, y `_round_preserving_sum` (mismo reparto de
    # mayor resto que usa `plan_distribution`). No es dry_run-aware a
    # proposito: si `dry_run` esta activo el usuario esta simulando el
    # PLAN de carga/descarga, no las salvaguardas de seguridad del
    # equipo real -- pero como estas nunca se activan si no hay baterias
    # con el flag puesto, en la practica no manda nada mientras nadie lo
    # autorice.
    if not dry_run:
        try:
            contracted_power_w_limit = float(cfg["general"].get("contracted_power_w") or 0)
            if contracted_power_w_limit > 0:
                current_load_for_limit_w = live_base_load_w if live_base_load_w is not None else load_forecast[0]
                budget_w = max(0.0, contracted_power_w_limit * 0.9 - current_load_for_limit_w)
                b_cfg_by_id = {x["id"]: x for x in cfg["batteries"]}
                eligible = [
                    b for b in batteries
                    if b.source == "ecoflow" and b_cfg_by_id.get(b.id, {}).get("ecoflow_allow_grid_import_limit")
                ]
                if eligible:
                    shares = battery_exec._round_preserving_sum(
                        {b.id: budget_w / len(eligible) for b in eligible}, budget_w
                    )
                    now_ts = datetime.now(timezone.utc)
                    for b in eligible:
                        debounce_key = f"{b.id}:grid_import_limit"
                        signature = ("grid_import_limit", shares[b.id])
                        if battery_exec._command_send_allowed(debounce_key, signature, now_ts):
                            if b.ecoflow_set_grid_import_limit(shares[b.id]):
                                battery_exec._note_command(debounce_key, signature, now_ts)
                            else:
                                log.warning(f"No se pudo aplicar el limite de importacion de red a {b.name}")
        except Exception as e:  # nunca tumbar el ciclo por este backstop
            log.warning(f"No se pudo aplicar el backstop de limite de importacion de red: {e}")

    _log_lines_if_changed(
        "batteries",
        log_lines + [f"Hora actual: {now_hp.tier} ({now_hp.price} EUR/kWh) - {now_hp.reason}"],
    )

    # Cuenta atras a la proxima punta: reserve_wh ya es el objetivo real
    # que usa el planificador ahora mismo (cortado en el proximo valle,
    # punta + llano), el mismo numero que decide cuanto cargar de verdad
    # — ya no hace falta duplicar la cuenta con una version aparte "para
    # mostrar".
    next_punta = None
    next_punta_idx = next((i for i, hp in enumerate(plan) if hp.tier == "punta"), None)
    if next_punta_idx is not None:
        next_punta = {
            "hours_until": next_punta_idx,
            "dt": plan[next_punta_idx].dt.isoformat(),
            "reserve_target_wh": round(reserve_wh),
            "current_soc_wh": round(current_soc_wh),
            "reserve_pct": round(min(100.0, 100 * current_soc_wh / reserve_wh), 1) if reserve_wh else 100.0,
        }

    # Cuenta atras al proximo CAMBIO DE TRAMO (sea cual sea, no solo a
    # punta) — util para saber cuanto queda del precio actual.
    next_tariff_change = None
    for i in range(1, len(plan)):
        if plan[i].tier != now_hp.tier:
            next_tariff_change = {"hours_until": i, "dt": plan[i].dt.isoformat(), "tier": plan[i].tier}
            break

    # Flujo de energia AHORA MISMO, para el diagrama de "Estado actual" Y
    # el medidor de potencia contratada — CRITICO que sean datos EN VIVO,
    # no la previsión del planificador (`now_hp` es la media histórica de
    # esta hora, no lo que está pasando de verdad este segundo): si el
    # margen de potencia contratada se calculase con la previsión en vez
    # de con la carga real (p.ej. una lavadora encendida a mano que la
    # previsión no podía saber), puede parecer que sobra margen cuando en
    # realidad no lo hay — justo el caso que este medidor existe para
    # evitar. Se usa el dato en vivo siempre que existe, con la previsión
    # como red de seguridad SOLO si el sensor no responde ahora mismo
    # (mismo patrón "vivo con fallback a previsión" que ya usa pv_source.py
    # para la hora actual) — nunca al revés. `live_charge_w`/
    # `live_discharge_w`/`live_battery_data_ok` ya se calcularon mas arriba
    # (los necesitaba el modo "combined" del consumo), se reutilizan tal
    # cual en vez de volver a pedirlos a HA.
    flow_pv_w = pv_now_actual if pv_now_actual is not None else now_hp.pv_w
    # Consumo TOTAL de la casa (ver `_live_total_and_surplus`), no el sensor de
    # consumo de red a secas: en modo "dos sensores" ese sensor es solo la parte
    # que viene de red. Con la bateria cubriendo 450 W de la casa marcaba 0 W --
    # y ese 0 era el que iba al historico horario, a la comparativa de consumo y
    # al flujo de `/api/status` (`/api/live` ya lo reconstruia bien).
    flow_load_w = live_total_load_w if live_total_load_w is not None else now_hp.load_w
    flow_charge_w = live_charge_w if live_battery_data_ok else now_hp.charge_w
    flow_discharge_w = live_discharge_w if live_battery_data_ok else now_hp.discharge_w
    # BUG REAL de sobrecontabilizacion en el Panel de Energia: la atribucion
    # solar/red de la carga se hacia con la ETIQUETA del planificador
    # (`now_hp.charge_source`), todo o nada -- si decia "grid", la carga ENTERA
    # se contaba como importada de red aunque el sol la estuviera cubriendo en
    # ese momento. Y este numero es el que alimenta el acumulado
    # `grid_imported_energy`, asi que el error no se quedaba en el diagrama: se
    # integraba para siempre en un sensor `total_increasing`.
    #
    # `/api/live` ya lo calculaba BIEN (fisicamente: lo que el excedente solar
    # cubre va a solar, el resto a red) y su propio comentario lo dice: "mas
    # preciso y sin ninguna dependencia del ciclo". Se arreglo alli y el
    # acumulado se quedo con el metodo viejo. Aqui se usa la misma formula.
    # Formula compartida con `/api/live` y con las simulaciones (grid_flow.py).
    # Con un medidor de red REAL (modo "combined") la importacion es esa
    # lectura tal cual -- no se reconstruye a partir de consumo/solar/bateria.
    _fl = grid_flow.flows(flow_load_w, flow_pv_w, flow_charge_w, flow_discharge_w, net_grid_now_w)
    solar_to_casa_w, solar_to_batt_w = _fl["solar_to_casa_w"], _fl["solar_to_batt_w"]
    batt_to_casa_w, grid_total_w = _fl["batt_to_casa_w"], _fl["grid_total_w"]
    # Lo que puede ENTRAR en el contador acumulado: solo con datos medidos.
    # Los valores de arriba pueden ser la PREVISION del planificador (sirven
    # para pintar el diagrama, no para acumular energia).
    grid_total_w_for_counter = grid_flow.import_for_accumulation(
        net_grid_w=net_grid_now_w, flow_grid_total_w=grid_total_w,
        load_measured=live_base_load_w is not None,
        pv_measured=(pv_now_actual is not None) or not cfg["pv_arrays"],
        battery_measured=live_battery_data_ok,
    )
    energy_needed_now_w = flow_load_w + flow_charge_w
    autoconsumo_pct = 100.0
    if energy_needed_now_w > 0:
        autoconsumo_pct = max(0.0, min(100.0, 100.0 * (1 - grid_total_w / energy_needed_now_w)))
    # Vertido a red: `vertido_now_w` ya se leyo mas arriba (una sola lectura por
    # ciclo), se integra en el acumulado mas abajo (ver grid_energy_store.py).
    # Estimacion del excedente para el DIAGRAMA de flujo, cuando no hay sensor
    # de vertido. Sirve para pintar "esto se esta yendo a la red" en una
    # instalacion de autoconsumo compartido, donde el excedente ni pasa por tu
    # contador. Pero es una ESTIMACION, y por eso no entra en el acumulado.
    vertido_estimado_w = max(0.0, flow_pv_w - flow_load_w - solar_to_batt_w)

    # BUG REAL, medido contra un Shelly Pro 3EM: sin sensor de vertido, esa
    # estimacion se estaba integrando en el contador de energia vertida como
    # si fuera una medida. Resultado del dia 27: 1.54 kWh nuestros contra
    # 0.16 medidos por el Shelly -- un orden de magnitud, en un numero que se
    # presenta al lado de los medidos y no se distingue de ellos.
    #
    # El modo lo eliges tu: "combinado" (un sensor con signo da las dos
    # direcciones) o "separados" (un sensor por direccion). Si no has
    # declarado vertido es que no lo quieres contabilizar -- no que quieras
    # que lo adivinemos. Sin sensor, el acumulado de vertido no avanza.
    # Unica excepcion legitima a "importado = lo que mide el medidor": el
    # AUTOCONSUMO COMPARTIDO (cuota < 100 %), donde el medidor ve tu consumo
    # bruto como si viniera de red aunque en parte lo cubra tu cuota de la
    # planta, y esta app la resta. Ahi el contador no sirve para importar.
    _shared_solar = grid_flow.shared_solar(cfg)
    # "Declarado" no es "leido": con el contador declarado pero sin respuesta
    # este ciclo NO se integra potencia (el contador recupera el hueco solo
    # al volver; integrar tambien lo contaria dos veces).
    imp_declared = bool(cfg.get("grid_import_energy_sensor")) and not _shared_solar
    exp_declared = bool(cfg.get("grid_export_energy_sensor"))
    imp_counter_kwh = _energy_counter_kwh(cfg.get("grid_import_energy_sensor")) if imp_declared else None
    exp_counter_kwh = _energy_counter_kwh(cfg.get("grid_export_energy_sensor")) if exp_declared else None
    # Lo que tiene contador de energia sale de sus incrementos (exacto); lo
    # que no, se sigue integrando por potencia (primero esto: `accumulate`
    # integra el tiempo desde la ultima marca, `from_counters` la reposiciona).
    grid_totals = grid_flow.accumulate_grid(
        grid_energy_store, now,
        imp_declared=imp_declared, exp_declared=exp_declared,
        imp_counter_kwh=imp_counter_kwh, exp_counter_kwh=exp_counter_kwh,
        imp_power_w=grid_total_w_for_counter, exp_power_w=vertido_now_w,
    )
    # Mismo mecanismo YA PROBADO que sensor.battery_orchestrator_solar_energy
    # (ver _live_sensor_loop mas abajo) -- REST directo a HA
    # (ha_client.publish_sensor), no MQTT: mas simple, sin conexion nueva
    # que mantener, mismo patron de nombres "battery_orchestrator_*".
    # Con contador de energia el acumulado solo cambia cuando cambia el del
    # medidor: se publica al momento (antes hasta 120 s de retraso respecto
    # al medidor). Por potencia integrada cambia en cada ciclo, y ahi se
    # mantiene el ritmo de siempre para no llenar el recorder.
    _imp_pub_s = _exp_pub_s = PUBLISH_MIN_INTERVAL_SECONDS
    try:
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_grid_imported_energy",
            round(monotonic_sensor.publishable(
                "sensor.battery_orchestrator_grid_imported_energy", grid_totals["imported_kwh"],
                get_known_ha_state=lambda: ha_client.get_numeric_state(
                    "sensor.battery_orchestrator_grid_imported_energy", default=None),
                max_delta_kwh=monotonic_sensor.COUNTER_MAX_DELTA_KWH if imp_declared else None,
            ), 3),
            {
                "device_class": "energy", "state_class": "total_increasing",
                "unit_of_measurement": "kWh", "friendly_name": "Battery Orchestrator Energía importada de red",
            },
            min_interval=_imp_pub_s,
        )
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_grid_exported_energy",
            round(monotonic_sensor.publishable(
                "sensor.battery_orchestrator_grid_exported_energy", grid_totals["exported_kwh"],
                get_known_ha_state=lambda: ha_client.get_numeric_state(
                    "sensor.battery_orchestrator_grid_exported_energy", default=None),
                max_delta_kwh=monotonic_sensor.COUNTER_MAX_DELTA_KWH if exp_declared else None,
            ), 3),
            {
                "device_class": "energy", "state_class": "total_increasing",
                "unit_of_measurement": "kWh", "friendly_name": "Battery Orchestrator Energía vertida a red",
            },
            min_interval=_exp_pub_s,
        )
        # Contrapartida INSTANTANEA (W) de los dos sensores de arriba --
        # a peticion expresa del usuario, mismo patron que ya existe para
        # solar (sensor.battery_orchestrator_solar_power junto a
        # ..._solar_energy): el acumulado (kWh) sirve para el Panel de
        # Energia, la potencia (W) para ver "cuanto estoy importando/
        # vertiendo AHORA MISMO" en cualquier tarjeta normal de HA.
        # Throttle mas corto que el resto de _publish_sensor_throttled de
        # esta funcion (120s por defecto) -- una potencia instantanea que
        # solo se refresca cada 2 minutos no es "instantanea" de verdad;
        # 15s es mas que de sobra sin llegar al ritmo de _live_sensor_loop
        # (10s, ver mas abajo), que no tiene aqui el resto de variables de
        # flujo (solar_to_batt_w, etc.) que hacen falta para este calculo.
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_grid_imported_power", round(grid_total_w),
            {
                "device_class": "power", "state_class": "measurement",
                "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Potencia importada de red",
            },
        )
        _publish_sensor_throttled(
            # Sin sensor de vertido no se publica nada: publicar la
            # estimacion la dejaria en HA indistinguible de una medida.
            # `_publish_sensor_throttled` ignora un None.
            "sensor.battery_orchestrator_grid_exported_power",
            round(vertido_now_w) if vertido_now_w is not None else None,
            {
                "device_class": "power", "state_class": "measurement",
                "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Potencia vertida a red",
            },
        )
    except Exception:
        log.exception("Fallo publicando potencia/energia importada/vertida")
    energy_flow = {
        # TODOS estos en vivo (ver flow_pv_w/flow_load_w/flow_charge_w/
        # flow_discharge_w mas arriba) — antes usaban `now_hp` (la
        # previsión del planificador para esta hora), que no es lo mismo
        # que "ahora mismo" de verdad.
        "solar_w": round(flow_pv_w),
        "load_w": round(flow_load_w),
        "solar_to_casa_w": round(solar_to_casa_w),
        "solar_to_batt_w": round(solar_to_batt_w),
        "batt_to_casa_w": round(batt_to_casa_w),
        "battery_net_w": round(flow_charge_w - flow_discharge_w),
        "grid_w": round(grid_total_w),
        "autoconsumo_pct": round(autoconsumo_pct, 1),
        # Va aqui (y no solo en /api/config) para que el medidor de potencia
        # contratada funcione tambien desde el puerto wallpanel, que no
        # tiene acceso a la configuracion completa.
        "contracted_power_w": float(cfg["general"].get("contracted_power_w") or 0),
        # Vertido a red — puramente informativo, ver `_live_export_w`: NO
        # cuenta en `load_w`/`grid_w` ni en el margen de potencia contratada,
        # justo porque el excedente vertido no pasa por esa linea. `None`
        # si no hay sensor de vertido declarado (no un 0 inventado).
        "vertido_w": round(vertido_now_w) if vertido_now_w is not None
                     else round(vertido_estimado_w),
        # El diagrama pinta el excedente aunque no haya sensor -- pero dice
        # que es una estimacion, para no confundirlo con una medida.
        "vertido_estimado": vertido_now_w is None,
        # Acumulados desde que el addon lleva funcionando (o desde que se
        # reinicio, ver grid_energy_store.py) -- lo mismo que se publica
        # por MQTT como sensor.*_grid_imported/_grid_exported.
        "grid_imported_kwh": round(grid_totals["imported_kwh"], 3),
        "grid_exported_kwh": round(grid_totals["exported_kwh"], 3),
    }

    # Energia (Wh) movida desde el ultimo ciclo, por bateria — potencia
    # REAL MEDIDA (misma fuente que sensor.battery_orchestrator_power, ver
    # _live_battery_totals/battery_live) integrada sobre el tiempo REAL
    # transcurrido, igual criterio que solar_energy_store.py.
    #
    # ANTES esto usaba la potencia PLANIFICADA (lo que el ciclo decidio
    # mandar, `distribution["per_battery"]`) multiplicada por el
    # `cycle_seconds` NOMINAL de la config — dos fallos reales a la vez:
    # 1) lo planificado no es lo que la bateria hace de verdad (EcoFlow
    #    tiene su propia gestion interna de potencia, puede no cumplir el
    #    numero exacto que se le pidio), y en descarga ni siquiera se
    #    repartia de verdad entre baterias, solo se ESTIMABA proporcional
    #    a la potencia maxima declarada de cada una — el propio comentario
    #    ya lo admitia ("una estimacion, no una medicion exacta").
    # 2) con el ciclo reactivo (ver ha_websocket.py), `run_cycle` puede
    #    ejecutarse mucho mas a menudo que `cycle_seconds` — multiplicar
    #    por el nominal completo en CADA ejecucion reactiva contaba de mas
    #    cada vez que el reactivo disparaba antes de tiempo.
    #
    # Si no hay dato en vivo para una bateria concreta en este instante
    # (BLE/Cloud momentaneamente sin respuesta), sencillamente no se
    # acumula nada para ella este tick — mejor perder un incremento
    # pequeño (se recupera solo en el siguiente ciclo) que acumular un
    # numero inventado.
    global _energy_accumulate_last_ts
    now_ts = time.time()
    if _energy_accumulate_last_ts is not None:
        data_gap = (now_ts - _energy_accumulate_last_ts) > ENERGY_ACCUMULATE_MAX_GAP_SECONDS
        elapsed_h = min(now_ts - _energy_accumulate_last_ts, ENERGY_ACCUMULATE_MAX_GAP_SECONDS) / 3600
        if elapsed_h > 0:
            live_now = _live_battery_totals(cfg)
            live_by_id = {entry["id"]: entry for entry in live_now["battery_live"]}
            acumulado_algo = False
            for b in batteries:
                entry = live_by_id.get(b.id)
                # Eficiencia real por el lado de alterna (ver efficiency_store):
                # tambien en reposo, que es donde se ve su consumo propio.
                if b.source == "ecoflow":
                    try:
                        grid_w = entry.get("grid_w") if entry else None
                        ac_flow = None if grid_w is None else float(grid_w) + float(entry.get("outlets_w") or 0.0)
                        pv_in = sum(_ecoflow_pv_channels_state(cfg, b.id).values()) if ac_flow is not None else 0.0
                        efficiency_store.update(_stable_battery_key(b), b.name, socs.get(b.id), ac_flow,
                                                pv_in, elapsed_h, b.capacity_wh, data_gap, now_ts=now_ts)
                    except Exception:
                        log.exception("Eficiencia: fallo al medir %s", b.name)
                net_power = entry.get("net_power_w") if entry else None
                if net_power is None:
                    continue
                # Una lectura de 0 W es un dato (bateria en reposo), no su falta:
                # cuenta para no avisar de "contador congelado" con todas paradas.
                # 2-nov: con `battery_power` las paradas leen 0 exacto y saltaba
                # el aviso cada 15 min durante la noche.
                acumulado_algo = True
                wh = abs(net_power) * elapsed_h
                key = _stable_battery_key(b)
                if wh <= 0:
                    capacity_store.seen(key, now_ts)
                    continue
                action = "charge" if net_power > 0 else "discharge"
                if action == "charge":
                    lifetime_store.accumulate(key, b.name, charged_wh=wh, discharged_wh=0, legacy_id=b.id)
                else:
                    lifetime_store.accumulate(key, b.name, charged_wh=0, discharged_wh=wh, legacy_id=b.id)
                capacity_store.update(key, b.name, socs.get(b.id), action, wh, declared_capacity_wh=b.capacity_wh, legacy_id=b.id, now_ts=now_ts)
            # BUG REAL, confirmado contra la instalacion del usuario: si NINGUNA
            # bateria aporta potencia, este bucle no acumula nada y se va sin
            # decir ni pio. Los sensores de energia cargada/descargada se
            # quedaron congelados durante dias mientras la potencia agregada si
            # se publicaba -- y desde fuera parecia que todo iba bien.
            #
            # Un contador que no avanza cuando deberia es un fallo, no un
            # estado normal: se avisa (una vez cada tanto, no en cada ciclo).
            if not acumulado_algo:
                global _sin_acumular_avisado_ts
                if (_sin_acumular_avisado_ts is None
                        or now_ts - _sin_acumular_avisado_ts > SIN_ACUMULAR_AVISO_SEGUNDOS):
                    _sin_acumular_avisado_ts = now_ts
                    log.warning(
                        "Ninguna bateria ha reportado potencia en este ciclo: la energia "
                        "cargada/descargada NO avanza. Potencias leidas: %s. Si esto se "
                        "repite, los sensores de energia se quedaran congelados.",
                        {e["id"]: e.get("net_power_w") for e in live_now["battery_live"]},
                    )
    _energy_accumulate_last_ts = now_ts

    # Registrar la decision REAL de esta hora en el historico (se
    # sobreescribe con cada ciclo hasta que la hora termine, quedando la
    # ultima decision tomada como "lo que paso" esa hora).
    #
    # BUG REAL, confirmado en produccion (dia 29: 25,4 kWh de importacion
    # "reconstruidos" por /api/energy/backfill_history contra 13,2 kWh
    # reales de un Shelly Pro3EM -- ratio ~1.9x, y se repetia todos los
    # dias). `pv_w`/`load_w` se guardaban como `now_hp.pv_w`/`now_hp.load_w`
    # -- la PREVISION que usa el planificador para decidir, no una medida.
    # De madrugada esa prevision se quedaba clavada en ~2.2-2.4 kW (muy por
    # encima del consumo real) y el backfill la trataba como si fuera "lo
    # que paso de verdad", inflando el importe reconstruido. `charge_w`/
    # `discharge_w` no tienen este problema (SI es lo que se manda de
    # verdad a las baterias), pero pv/load son solo entrada de la
    # planificacion, nunca una salida controlada -- aqui hace falta el dato
    # EN VIVO (`flow_pv_w`/`flow_load_w`, ya calculados mas arriba para el
    # diagrama de "Estado actual"), que solo cae a la prevision cuando de
    # verdad no hay lectura en vivo disponible.
    try:
        # Con lectura en vivo de baterias, carga/descarga son lo MEDIDO (la
        # descarga del plan es el deficit previsto, no lo que la bateria
        # entrega). Las cuatro potencias se guardan como MEDIA de la hora, no
        # como la ultima lectura (ver history_store.record).
        history_store.record(now, {
            "dt": now.replace(minute=0, second=0, microsecond=0).isoformat(),
            "price": now_hp.price, "tier": now_hp.tier,
            "pv_w": round(flow_pv_w), "load_w": round(flow_load_w),
            "charge_w": round(flow_charge_w), "discharge_w": round(flow_discharge_w),
            "soc_pct": current_soc_pct,
            "reason": now_hp.reason,
        }, averaged_fields=("pv_w", "load_w", "charge_w", "discharge_w"))
    except Exception as e:
        log.warning(f"No se pudo guardar el historico: {e}")

    consumption_comparison = None
    try:
        consumption_comparison = history_store.get_recent_days_consumption(now, days=7)
    except Exception as e:
        log.warning(f"No se pudo calcular la comparativa de consumo: {e}")

    # Ahorro real: coste de lo que se ha comprado de verdad a red (consumo
    # directo que el solar no cubre, mas lo que se cargue de red en la
    # bateria) frente al coste SIN bateria (comprar directamente a red lo
    # que el solar no cubra). Mismos numeros que usa el planificador, sin
    # inventar nada nuevo.
    try:
        # Con medidas de este instante, el ahorro sale de lo MEDIDO: lo que se
        # esta importando de verdad frente a lo que se importaria sin bateria
        # (consumo menos sol). Antes salia siempre de la PREVISION del plan --
        # la descarga "planificada" es el deficit previsto, no lo que la bateria
        # entrega--, asi que el ahorro acumulado era una estimacion presentada
        # como dato. Sin medidas completas se cae a la prevision, como antes.
        measured = (
            live_total_load_w is not None and live_battery_data_ok
            and (pv_now_actual is not None or not cfg["pv_arrays"])
        )
        if measured:
            grid_bought_w = max(0.0, grid_total_w)
            baseline_deficit_w = max(0.0, flow_load_w - flow_pv_w)
        else:
            grid_bought_w = max(0.0, now_hp.load_w - now_hp.pv_w - now_hp.discharge_w)
            if now_hp.charge_source == "grid":
                grid_bought_w += now_hp.charge_w
            baseline_deficit_w = max(0.0, now_hp.load_w - now_hp.pv_w)
        # Se pasan POTENCIAS (W) y precio, no costes ya multiplicados por
        # `cycle_hours`: ese `cycle_seconds` es el intervalo NOMINAL, pero
        # `run_cycle` tambien lo dispara el ciclo reactivo, asi que multiplicar
        # aqui inflaba el ahorro acumulado hasta ~12x. La integracion la hace
        # ahora `savings_store.record` con el tiempo REAL transcurrido -- mismo
        # patron ya usado para baterias, diferibles, red y solar.
        savings_store.record(now, grid_bought_w, baseline_deficit_w, now_hp.price)
    except Exception as e:
        log.warning(f"No se pudo actualizar el ahorro acumulado: {e}")

    # Deteccion de anomalias de consumo: compara el consumo real medido
    # AHORA MISMO (no la previsión) contra lo que la previsión historica
    # esperaba para esta hora. Solo se puede calcular si hay sensor de
    # consumo configurado. A lo esperado se le suma el consumo estimado de
    # las cargas diferibles que la propia app tiene encendidas ahora mismo
    # (deferrable_expected_now_w) y el de las zonas de Climate Orchestrator
    # activas (climate_live) — asi no se confunde una lavadora que ACABAMOS
    # de encender nosotros mismos, o la calefaccion trabajando de verdad un
    # dia atipico de frio, con un consumo fuera de lo normal.
    anomaly = None
    has_live_load_data = live_base_load_w is not None and (load_sensor_mode == "combined" or load_sensor)
    if has_live_load_data:
        try:
            # BUG REAL, confirmado por fuzzing adversarial: esta rama
            # miraba SOLO `load_sensor_mode` para decidir si `live_base_load_w`
            # ya viene reconstruido del todo -- pero mas arriba (donde se
            # calcula esa variable) la condicion real es
            # `load_sensor_mode == "combined" AND net_grid_sensor`, no el
            # modo a secas. Con el modo ya cambiado a "combined" en la
            # config pero `net_grid_sensor` todavia vacio (usuario a medio
            # configurar el cambio), `live_base_load_w` cae al `elif
            # load_sensor:` de mas arriba y llega aqui SIN sol/descarga
            # sumados -- tratarlo como si ya viniera completo infravalora
            # el consumo real y sesga la deteccion de anomalias hacia
            # falsos negativos, en silencio. Repetir aqui la MISMA
            # condicion que decidio la formula evita que las dos ramas se
            # desincronicen.
            # El consumo TOTAL ya viene reconstruido (ver
            # `_live_total_and_surplus`), la misma cifra que el flujo en vivo y
            # el sensor publicado -- antes esta rama tenia su propia copia de
            # la cuenta.
            live_load_w = live_total_load_w if live_total_load_w is not None else live_base_load_w
            expected_load_w = base_load_forecast[0] + deferrable_expected_now_w + climate_live["total_w"]
            anomaly = anomaly_store.update(now, live_load_w, expected_load_w)
            if anomaly["changed"]:
                if anomaly["status"] == "anomaly":
                    ha_client.call_service("persistent_notification", "create", extra={
                        "notification_id": ANOMALY_NOTIFICATION_ID,
                        "title": "Battery Orchestrator: consumo anómalo",
                        "message": (
                            f"Consumo real ~{anomaly['live_load_w']}W, muy por encima de lo "
                            f"esperado para esta hora (~{anomaly['expected_load_w']}W)."
                        ),
                    })
                    log.warning(f"Anomalia de consumo detectada: {anomaly['live_load_w']}W vs {anomaly['expected_load_w']}W esperados")
                else:
                    ha_client.call_service("persistent_notification", "dismiss", extra={
                        "notification_id": ANOMALY_NOTIFICATION_ID,
                    })
                    log.info("Anomalia de consumo resuelta")
        except Exception as e:
            log.warning(f"No se pudo comprobar la anomalia de consumo: {e}")
    if anomaly is None:
        anomaly = anomaly_store.get_status()

    try:
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_status",
            now_hp.reason,
            {
                "tramo": now_hp.tier,
                "precio": now_hp.price,
                "carga_w": now_hp.charge_w,
                "descarga_w": now_hp.discharge_w,
                "soc_total_pct": current_soc_pct,
                "dry_run": dry_run,
                "pv_actual_w": pv_now_actual,
                "baterias_omitidas": skipped,
                "friendly_name": "Battery Orchestrator",
            },
        )
    except Exception as e:  # no tumbar el ciclo si HA no responde
        log.warning(f"No se pudo publicar el sensor de estado: {e}")

    # Sensores de energia ACUMULADA (todas las baterias juntas, no una por
    # una) — pensados especificamente para poder darlos de alta en el
    # Panel de Energia oficial de HA (Ajustes -> Paneles -> Energia ->
    # Baterias): ese panel pide UN sensor de energia entrante y UN sensor
    # de energia saliente para "la bateria" en conjunto, con device_class
    # "energy" y state_class "total_increasing" (nunca decrece) — justo lo
    # que ya llevaba la cuenta `lifetime_store` para "ciclos
    # equivalentes", aqui solo sumado entre baterias y expuesto en kWh.
    # SOC y potencia se publican aparte, en `_live_sensor_loop` (mucho mas
    # a menudo que este ciclo — ver ahi el porque).
    try:
        totals = lifetime_store.get_aggregate_totals([_stable_battery_key(b) for b in batteries])
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_energy_charged",
            round(monotonic_sensor.publishable(
                "sensor.battery_orchestrator_energy_charged", totals["charged_wh"] / 1000,
                get_known_ha_state=lambda: ha_client.get_numeric_state(
                    "sensor.battery_orchestrator_energy_charged", default=None),
            ), 3),
            {
                "device_class": "energy", "state_class": "total_increasing",
                "unit_of_measurement": "kWh", "since": totals["since"],
                "friendly_name": "Battery Orchestrator Energía cargada",
            },
        )
        _publish_sensor_throttled(
            "sensor.battery_orchestrator_energy_discharged",
            round(monotonic_sensor.publishable(
                "sensor.battery_orchestrator_energy_discharged", totals["discharged_wh"] / 1000,
                get_known_ha_state=lambda: ha_client.get_numeric_state(
                    "sensor.battery_orchestrator_energy_discharged", default=None),
            ), 3),
            {
                "device_class": "energy", "state_class": "total_increasing",
                "unit_of_measurement": "kWh", "since": totals["since"],
                "friendly_name": "Battery Orchestrator Energía descargada",
            },
        )
    except Exception as e:
        log.warning(f"No se pudieron publicar los sensores agregados: {e}")

    # Tabla completa del dia: lo que YA paso hoy (del historico, real) +
    # lo previsto desde ahora en adelante (el plan recien calculado).
    today_history = [{**entry, "historical": True} for entry in history_store.get_today(now)]
    future_plan = [
        {
            "dt": hp.dt.isoformat(), "price": hp.price, "tier": hp.tier,
            "pv_w": round(hp.pv_w), "load_w": round(hp.load_w),
            "charge_w": round(hp.charge_w), "discharge_w": round(hp.discharge_w),
            "soc_pct": round(100 * hp.soc_wh / total_capacity_wh, 1) if total_capacity_wh else 0,
            "reason": hp.reason, "historical": False,
        }
        for hp in plan
    ]

    # Estado de cada carga diferible para el dashboard: lo REAL (potencia
    # que esta consumiendo ahora, si tiene sensor) junto con lo PROGRAMADO
    # (la ventana decidida, y por que). SIN el entity_id del switch: este
    # endpoint (/api/status) es uno de los accesibles desde el wallpanel
    # de solo lectura (sin autenticacion de HA delante), y el frontend no
    # lo necesita de aqui - la ficha de configuracion (que si lo muestra)
    # lee de /api/config, que el wallpanel tiene bloqueado.
    deferrable_status = [
        {
            "id": load["id"], "name": load["name"], "enabled": load.get("enabled", True),
            "interruptible": load.get("interruptible", False),
            "frequency": load.get("frequency", "daily"),
            "schedule": deferrable_schedules.get(load["id"]),
            "live_power_w": deferrable_live_power.get(load["id"]),
            "auto_estimated_energy_wh": deferrable_store.get_estimated_energy_wh(load["id"]),
            "auto_estimated_duration_hours": deferrable_store.get_estimated_duration_hours(load["id"]),
        }
        for load in deferrable_loads_cfg
    ]

    with _state_lock:
        _last_status.update(
            last_run=datetime.now().isoformat(),
            plan=today_history + future_plan,
            distribution=distribution,
            log_lines=log_lines + deferrable_log_lines,
            skipped_batteries=skipped,
            pv_now_actual=pv_now_actual,
            current_soc_pct=current_soc_pct,
            next_punta=next_punta,
            next_tariff_change=next_tariff_change,
            energy_flow=energy_flow,
            consumption_comparison=consumption_comparison,
            anomaly=anomaly,
            deferrable_loads=deferrable_status,
            soc_forecast=soc_forecast,
            climate_orchestrator=climate_live,
            lighting=_read_lighting_power(),
            error=None,
        )


# Protege `run_cycle()` de ejecutarse dos veces a la vez -- el disparo
# PERIODICO (este bucle) y el REACTIVO (ver ha_websocket.ReactiveTrigger,
# arrancado mas abajo) son dos hilos distintos que pueden coincidir en el
# tiempo si un sensor cambia justo cuando toca el ciclo periodico. Nunca se
# pierde una vuelta por esto: el que llega segundo simplemente espera a que
# termine el primero (los dos hacen exactamente lo mismo, config recien
# recargada), no hace falta descartar nada.
_run_cycle_lock = threading.Lock()


def _run_cycle_locked() -> None:
    with _run_cycle_lock:
        run_cycle()


def background_loop():
    while True:
        try:
            _run_cycle_locked()
        except Exception:
            log.exception("Fallo en el ciclo de planificacion")
            with _state_lock:
                _last_status["error"] = "Error en el ultimo ciclo, revisa los logs del addon."
        cfg = config_store.load_config()
        time.sleep(_int_setting(cfg["general"], "cycle_seconds", 60, 15, 3600))


LIVE_SENSOR_PUBLISH_INTERVAL_SECONDS = 1   # el contador se lee 1/s: se publica al ritmo de los datos
# Tope de cuanto tiempo "de golpe" se deja integrar en una sola vuelta del
# bucle -- si el add-on estuvo parado un rato (reinicio, fallo...) no se
# quiere sumar esas horas enteras como si hubiera habido sol todo ese
# tiempo a la ultima potencia conocida; se descarta ese hueco.
# Una vuelta del bucle puede tardar bastante mas que el intervalo nominal: la
# lectura BLE "fresca" de una bateria fuera de alcance espera hasta 40 s. Con el
# tope en 30 s, cada vuelta lenta integraba 30 s aunque hubieran pasado 50 -- la
# energia solar se quedaba corta de forma sistematica. El tope cubre esa vuelta
# lenta y sigue descartando un hueco de verdad (reinicio, addon parado).
SOLAR_ENERGY_MAX_GAP_SECONDS = 120

_solar_energy_last_ts: float | None = None


_outlet_last_ts: dict[str, float] = {}


_meter_reader_cache: dict = {"at": 0.0, "host": None, "reader": None}
METER_READER_REFRESH_SECONDS = 60


def _shelly_meter_reader(host: str | None):
    """Igual que _find_shelly_meter_reader, cacheado METER_READER_REFRESH_SECONDS
    (el contexto del seguidor se rehace cada segundo)."""
    c = _meter_reader_cache
    if c["reader"] is not None and c["host"] == host and time.monotonic() - c["at"] < METER_READER_REFRESH_SECONDS:
        return c["reader"]
    c.update(at=time.monotonic(), host=host, reader=_find_shelly_meter_reader(host))
    return c["reader"]


def _find_shelly_meter_reader(host: str | None):
    """Lectura del contador de la casa A TRAVES del plugin de Shelly (6-nov,
    decision del usuario: todo lo de Shelly lo hace ese plugin). El contador
    con el mismo host que el configurado aqui, o el unico que haya. None si el
    plugin de Shelly no tiene ningun contador (el seguidor cae a la lectura
    directa de siempre y lo avisa)."""
    try:
        import device_registry
        meters = device_registry.list_actuators("meter")
    except Exception:
        return None
    pick = next((m for m in meters if host and m.get("host") == host), None) or (meters[0] if len(meters) == 1 else None)
    if pick is None:
        return None
    handle = device_registry.resolve(pick["ref"], "meter")
    return handle.read_now if handle is not None else None

HEAT_PUMP_ENERGY_KEY = "aires"
HEAT_PUMP_MAX_GAP_SECONDS = 600   # el ciclo de planificacion puede tardar minutos
_heat_pump_last: tuple[float, float] | None = None   # (ts, vatios) de la lectura anterior


def _read_lighting_power() -> dict:
    """Consumo de las luces por zona, directo del plugin Lighting (sin HA)."""
    try:
        reader = getattr(device_registry.get_provider("lighting"), "lighting_power", None)
        return reader() if reader else {"total_w": 0.0, "zones": []}
    except Exception:
        log.debug("Sin consumo de iluminacion", exc_info=True)
        return {"total_w": 0.0, "zones": []}


def _publish_heat_pump_sensors(watts: float, now_ts: float | None = None) -> None:
    """"Aires (estimado)": lo que gastan los aires sin medidor propio, segun lo
    que Climate APRENDE comparando el consumo de la casa al arrancar, entrar y
    salir de mantener (peticion del usuario, 5-nov: aprendido, no restando
    aparatos ni con valores fijos). W y kWh (total_increasing, para el Panel
    de Energia de HA). La energia se integra con la potencia de la lectura
    ANTERIOR (es la que ha estado vigente hasta ahora)."""
    global _heat_pump_last
    now_ts = time.time() if now_ts is None else now_ts
    _publish_sensor_throttled(
        "sensor.battery_orchestrator_heat_pump_power", round(watts),
        {"device_class": "power", "state_class": "measurement", "unit_of_measurement": "W",
         "friendly_name": "Battery Orchestrator Aires (estimado)"},
        mqtt=True,
    )
    wh = 0.0
    if _heat_pump_last is not None and now_ts > _heat_pump_last[0]:
        wh = _heat_pump_last[1] * min(now_ts - _heat_pump_last[0], HEAT_PUMP_MAX_GAP_SECONDS) / 3600
    _heat_pump_last = (now_ts, float(watts))
    total = outlet_energy_store.accumulate(HEAT_PUMP_ENERGY_KEY, wh)
    if total.get("since") is None:
        return
    energy_id = "sensor.battery_orchestrator_heat_pump_energy"
    _publish_sensor_throttled(
        energy_id,
        round(monotonic_sensor.publishable(
            energy_id, float(total["wh"]) / 1000,
            get_known_ha_state=lambda: ha_client.get_numeric_state(energy_id, default=None),
        ), 3),
        {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh",
         "since": total["since"], "friendly_name": "Battery Orchestrator Aires (estimado, energía)"},
        mqtt=True,
    )


def _outlet_slug(battery: dict, n: int) -> str:
    raw = f"{battery.get('id') or battery.get('name')}_{n}"
    return "".join(c if c.isalnum() else "_" for c in str(raw).lower())


def _publish_outlet_sensors(battery_live: list[dict], now_ts: float | None = None) -> None:
    """Un sensor de potencia (W) y otro de energia (kWh, total_increasing,
    para el Panel de Energia de HA) por cada enchufe de bateria que informa
    (peticion del usuario, 5-nov). La energia se integra aqui con el tiempo
    real transcurrido, como la solar (tope SOLAR_ENERGY_MAX_GAP_SECONDS)."""
    now_ts = time.time() if now_ts is None else now_ts
    for b in battery_live:
        for n, watts in sorted((b.get("outlets_each_w") or {}).items()):
            slug = _outlet_slug(b, n)
            name = f"Battery Orchestrator Enchufe {n} — {b.get('name') or b.get('id')}"
            _publish_sensor_throttled(
                f"sensor.battery_orchestrator_outlet_{slug}", round(watts),
                {"device_class": "power", "state_class": "measurement",
                 "unit_of_measurement": "W", "friendly_name": name},
                mqtt=True, min_change=OUTLET_MIN_CHANGE_W,
            )
            last = _outlet_last_ts.get(slug)
            _outlet_last_ts[slug] = now_ts
            wh = watts * min(now_ts - last, SOLAR_ENERGY_MAX_GAP_SECONDS) / 3600 if last is not None and now_ts > last else 0.0
            total = outlet_energy_store.accumulate(slug, wh)
            if total.get("since") is None:
                continue
            energy_id = f"sensor.battery_orchestrator_outlet_{slug}_energy"
            _publish_sensor_throttled(
                energy_id,
                round(monotonic_sensor.publishable(
                    energy_id, float(total["wh"]) / 1000,
                    get_known_ha_state=lambda eid=energy_id: ha_client.get_numeric_state(eid, default=None),
                ), 3),
                {"device_class": "energy", "state_class": "total_increasing",
                 "unit_of_measurement": "kWh", "since": total["since"],
                 "friendly_name": f"{name} (energía)"},
                mqtt=True,
            )


def _live_sensor_loop():
    """
    Publica SOC, potencia y solar en HA cada pocos segundos, INDEPENDIENTE
    del ciclo de planificacion (`background_loop`, que solo se relanza
    cada `cycle_seconds` — puede ser varios minutos) — es informacion en
    vivo (para el Panel de Energia, automatizaciones, tarjetas del
    dashboard...), no tiene sentido que espere al ciclo completo de
    decision para actualizarse. `energy_charged`/`energy_discharged` (los
    acumulados de bateria) siguen publicandose solo desde `run_cycle`,
    porque solo cambian cuando de verdad se manda una orden de
    carga/descarga -- la energia SOLAR en cambio se integra aqui mismo,
    multiplicando la potencia en vivo por el tiempo real transcurrido
    desde la ultima vuelta (ver solar_energy_store.py).
    """
    global _solar_energy_last_ts
    while True:
        try:
            cfg = config_store.load_config()
            # Defaults seguros para cuando no hay ninguna bateria declarada
            # -- el consumo total de mas abajo los necesita igual (la casa
            # puede tener consumo/sol sin tener ninguna bateria).
            live_charge_w, live_discharge_w, live_battery_data_ok = 0.0, 0.0, False
            if cfg["batteries"]:
                live = _live_battery_totals(cfg, fresh=True)
                live_charge_w = live["live_charge_w"]
                live_discharge_w = live["live_discharge_w"]
                live_battery_data_ok = live["live_battery_data_ok"]
                if live["current_soc_pct"] is not None:
                    _publish_sensor_throttled(
                        "sensor.battery_orchestrator_soc", live["current_soc_pct"],
                        {
                            "device_class": "battery", "state_class": "measurement",
                            "unit_of_measurement": "%", "friendly_name": "Battery Orchestrator SOC",
                        },
                                            )
                if live["live_battery_data_ok"]:
                    # Descargando = positivo, cargando = negativo (al
                    # reves del criterio anterior, a peticion expresa).
                    power_w = live["live_discharge_w"] - live["live_charge_w"]
                    _publish_sensor_throttled(
                        "sensor.battery_orchestrator_power", round(power_w),
                        {
                            "device_class": "power", "state_class": "measurement",
                            "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Potencia",
                        },
                                            )
                _publish_outlet_sensors(live["battery_live"])
            solar_w = _live_solar_now_w(cfg)
            now_ts = time.time()
            if solar_w is not None:
                _publish_sensor_throttled(
                    "sensor.battery_orchestrator_solar_power", solar_w,
                    {
                        "device_class": "power", "state_class": "measurement",
                        "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Potencia solar",
                    },
                                    )
                # Un sensor MAS por cada array/panel declarado en
                # Configuración → Solar, ademas del agregado de arriba --
                # a peticion expresa del usuario, para poder comparar
                # paneles/tejados entre si en vez de solo ver el total.
                for array_id, array_name, array_w in _live_solar_per_array_w(cfg):
                    _publish_sensor_throttled(
                        f"sensor.battery_orchestrator_solar_{array_id}", round(array_w),
                        {
                            "device_class": "power", "state_class": "measurement",
                            "unit_of_measurement": "W",
                            "friendly_name": f"Battery Orchestrator Potencia solar — {array_name}",
                        },
                                            )
                # Energia ACUMULADA (kWh, total_increasing) -- distinta del
                # sensor de potencia de arriba: la pide el Panel de Energia
                # oficial de HA para "Produccion de energia solar".
                if _solar_energy_last_ts is not None:
                    elapsed_s = min(now_ts - _solar_energy_last_ts, SOLAR_ENERGY_MAX_GAP_SECONDS)
                    if elapsed_s > 0:
                        solar_energy_store.accumulate(solar_w * elapsed_s / 3600)
                total = solar_energy_store.get_total_wh()
                _publish_sensor_throttled(
                    "sensor.battery_orchestrator_solar_energy",
                    round(monotonic_sensor.publishable(
                        "sensor.battery_orchestrator_solar_energy", total["wh"] / 1000,
                        get_known_ha_state=lambda: ha_client.get_numeric_state(
                            "sensor.battery_orchestrator_solar_energy", default=None),
                    ), 3),
                    {
                        "device_class": "energy", "state_class": "total_increasing",
                        "unit_of_measurement": "kWh", "since": total["since"],
                        "friendly_name": "Battery Orchestrator Energía de producción solar",
                    },
                                    )
            _solar_energy_last_ts = now_ts

            total_load_w = _live_total_load_w(cfg, solar_w, live_charge_w, live_discharge_w, live_battery_data_ok)
            # Potencia de red al ritmo del contador (antes solo desde el ciclo de
            # planificacion, cada 30 s): misma formula que run_cycle (grid_flow).
            net_grid_now = (_net_grid_now_w(cfg) if (cfg.get("load_sensor_mode") or "separate") == "combined"
                            and cfg.get("net_grid_sensor") else None)
            if total_load_w is not None and solar_w is not None and live_battery_data_ok \
                    and not grid_flow.shared_solar(cfg):
                _fl_live = grid_flow.flows(total_load_w, solar_w, live_charge_w, live_discharge_w, net_grid_now)
                _publish_sensor_throttled(
                    "sensor.battery_orchestrator_grid_imported_power", round(_fl_live["grid_total_w"]),
                    {
                        "device_class": "power", "state_class": "measurement",
                        "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Potencia importada de red",
                    },
                )
            vertido_live = _live_export_w(cfg, known_net_grid_w=net_grid_now)
            _publish_sensor_throttled(
                "sensor.battery_orchestrator_grid_exported_power",
                round(vertido_live) if vertido_live is not None else None,
                {
                    "device_class": "power", "state_class": "measurement",
                    "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Potencia vertida a red",
                },
            )
            if total_load_w is not None:
                _publish_sensor_throttled(
                    "sensor.battery_orchestrator_load", round(total_load_w),
                    {
                        "device_class": "power", "state_class": "measurement",
                        "unit_of_measurement": "W", "friendly_name": "Battery Orchestrator Consumo total de la casa",
                    },
                                    )
        except Exception:
            log.exception("Fallo publicando los sensores en vivo")
        time.sleep(LIVE_SENSOR_PUBLISH_INTERVAL_SECONDS)


# ---------------------------------------------------------------- API ----

@app.get("/api/config")
def api_get_config():
    return jsonify(config_store.load_config())


# Claves de la configuracion que el formulario general NO edita: las listas
# tienen sus propios endpoints (/api/batteries, /api/pv_arrays...) y el resto
# las escribe el propio backend. Ver `api_save_config`.
_CONFIG_KEYS_NOT_FROM_FORM = (
    "batteries", "pv_arrays", "tracked_entities", "deferrable_loads",
    "climate_orchestrator_zones", "climate_orchestrator_zones_discovered_at",
    "grafana_last_sync", "grafana_last_sync_error", "_energy_history_backfilled_at",
)


def _merge_form_config(fresh: dict, incoming: dict) -> None:
    """Aplica sobre `fresh` (recien leido de disco) lo que manda el formulario,
    dejando intacto lo que el formulario no edita."""
    for key, value in incoming.items():
        if key not in _CONFIG_KEYS_NOT_FROM_FORM:
            fresh[key] = value


def _update_config(mutate) -> dict:
    """Lectura-modificacion-escritura de la config sobre una copia RECIEN
    leida y bajo el candado del almacen. Devuelve la config ya guardada."""
    cfg: dict = {}
    config_store._atomic_update(cfg, mutate)
    return cfg


@app.post("/api/config")
def api_save_config():
    """BUG REAL: la pagina manda la configuracion ENTERA que cargo al abrirse
    y aqui se guardaba tal cual. Todo lo que el backend hubiera escrito desde
    entonces se perdia: una carga diferible puntual ya ejecutada volvia a
    `done: false` (y se ejecutaba otra vez), la direccion Bluetooth / el numero
    de serie vinculados automaticamente desaparecian, igual que la fecha de la
    ultima sincronizacion de Grafana o las zonas de Climate descubiertas. Con
    cambiar el idioma bastaba.

    Ahora lo recibido se aplica sobre lo que hay en disco en ese momento, y lo
    que el formulario no edita (listas con endpoint propio, campos del
    backend) se conserva."""
    incoming = request.get_json(force=True)
    if not isinstance(incoming, dict):
        return jsonify({"error": "Se esperaba un objeto de configuración."}), 400
    return jsonify(_update_config(lambda fresh: _merge_form_config(fresh, incoming)))


# Nota: /api/core/plugins* y /api/core/backup* YA NO viven aqui -- se
# movieron a core_shell.py (nucleo de verdad, ver ese modulo) para que
# funcionen ANTES de que Energy este instalado. Cuando Energy es quien
# sirve la raiz, core_app.py registra ese mismo blueprint sobre esta app
# (`app.register_blueprint(...)`), asi que `fetch('api/core/plugins')`
# desde este mismo frontend sigue funcionando exactamente igual.


@app.get("/api/config/export")
def api_export_config():
    cfg = config_store.load_config()
    body = json.dumps(cfg, indent=2, ensure_ascii=False)
    return Response(
        body, mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=battery_orchestrator_config.json"},
    )


@app.post("/api/config/import")
def api_import_config():
    cfg = request.get_json(force=True)
    required_keys = {"batteries", "tariff", "pv_arrays", "general"}
    if not isinstance(cfg, dict) or not required_keys.issubset(cfg.keys()):
        return jsonify({"error": "El archivo no tiene el formato esperado de configuración."}), 400
    config_store.save_config(cfg)
    return jsonify(cfg)


@app.post("/api/batteries")
def api_add_battery():
    cfg = config_store.load_config()
    battery = config_store.add_battery(cfg, request.get_json(force=True))
    return jsonify(battery), 201


@app.put("/api/batteries/<battery_id>")
def api_update_battery(battery_id):
    cfg = config_store.load_config()
    updated = config_store.update_battery(cfg, battery_id, request.get_json(force=True))
    if updated is None:
        return jsonify({"error": "no encontrada"}), 404
    return jsonify(updated)


@app.delete("/api/batteries/<battery_id>")
def api_delete_battery(battery_id):
    cfg = config_store.load_config()
    ok = config_store.delete_battery(cfg, battery_id)
    return jsonify({"deleted": ok})


def _ecoflow_battery_for_manual_control(cfg: dict, battery_id: str):
    """Resuelve la entrada de config + el `battery_exec.Battery` de una
    bateria EcoFlow para uno de los tres controles MANUALES (reserva,
    vertido, salida AC) -- o `(None, None, <razon>)` si no procede,
    para que el endpoint que llama decida el codigo HTTP."""
    b_cfg = next((x for x in cfg["batteries"] if x["id"] == battery_id), None)
    if b_cfg is None:
        return None, None, "no encontrada"
    if b_cfg.get("source") != "ecoflow":
        return None, None, "no es una bateria EcoFlow"
    if not b_cfg.get("ecoflow_allow_manual_controls"):
        return None, None, "controles manuales no autorizados para esta bateria"
    return b_cfg, _battery_from_cfg(b_cfg, cfg), None


@app.post("/api/batteries/<battery_id>/ecoflow/backup_reserve")
def api_ecoflow_set_backup_reserve(battery_id):
    cfg = config_store.load_config()
    _, battery, error = _ecoflow_battery_for_manual_control(cfg, battery_id)
    if error:
        return jsonify({"error": error}), 403 if "autorizados" in error else 404
    pct = request.get_json(force=True).get("pct")
    if pct is None:
        return jsonify({"error": "falta 'pct'"}), 400
    ok = battery.ecoflow_set_backup_reserve(float(pct))
    return jsonify({"ok": ok}), 200 if ok else 502


@app.post("/api/batteries/<battery_id>/ecoflow/feed_grid")
def api_ecoflow_set_feed_grid(battery_id):
    cfg = config_store.load_config()
    _, battery, error = _ecoflow_battery_for_manual_control(cfg, battery_id)
    if error:
        return jsonify({"error": error}), 403 if "autorizados" in error else 404
    enable = request.get_json(force=True).get("enable")
    if enable is None:
        return jsonify({"error": "falta 'enable'"}), 400
    ok = battery.ecoflow_set_feed_grid(bool(enable))
    return jsonify({"ok": ok}), 200 if ok else 502


@app.post("/api/batteries/<battery_id>/ecoflow/outlet")
def api_ecoflow_set_outlet(battery_id):
    cfg = config_store.load_config()
    _, battery, error = _ecoflow_battery_for_manual_control(cfg, battery_id)
    if error:
        return jsonify({"error": error}), 403 if "autorizados" in error else 404
    payload = request.get_json(force=True)
    outlet, enable = payload.get("outlet"), payload.get("enable")
    if outlet not in (1, 2) or enable is None:
        return jsonify({"error": "faltan 'outlet' (1 o 2) y/o 'enable'"}), 400
    ok = battery.ecoflow_set_outlet(int(outlet), bool(enable))
    return jsonify({"ok": ok}), 200 if ok else 502


def _force_hybrid_if_ecoflow(array: dict) -> dict:
    # Un array vinculado a un puerto MPPT de una bateria EcoFlow esta
    # conectado directo a esa bateria por definicion — "hybrid" siempre,
    # sin importar lo que mande el formulario.
    if array.get("ecoflow_battery_id") and array.get("ecoflow_pv_channels"):
        array["installation_type"] = "hybrid"
    return array


def _note_grafana_sync(fresh: dict, result: dict) -> None:
    if result["ok"]:
        fresh["grafana_last_sync"] = datetime.now().isoformat()
        fresh["grafana_last_sync_error"] = None
    else:
        fresh["grafana_last_sync_error"] = result["error"]


def _grafana_sync_best_effort(cfg: dict) -> None:
    """Sincronizacion AUTOMATICA tras un cambio en los arrays solares (ver
    grafana_sync.py: el panel de generación por array queda desfasado si no
    se hace). Nunca debe tumbar la peticion que la dispara -- si Grafana no
    esta configurado, o esta caido, o lo que sea, se registra el motivo en
    la propia config (para que la interfaz lo pueda mostrar) y en el log,
    y la peticion original (guardar un array) sigue devolviendo 200/201
    igual. El resync MANUAL de la interfaz llama a grafana_sync.sync()
    directamente y SI devuelve el error al usuario (ver api_grafana_sync)."""
    if not cfg.get("grafana_url") or not cfg.get("grafana_token"):
        return
    try:
        result = grafana_sync.sync(cfg["grafana_url"], cfg["grafana_token"], cfg.get("pv_arrays", []))
    except Exception as e:  # nunca dejar que esto tumbe el guardado del array
        log.exception("Fallo inesperado sincronizando el dashboard de Grafana")
        result = {"ok": False, "error": str(e)}
    if not result["ok"]:
        log.warning("Sincronización automática de Grafana fallida: %s", result["error"])
    _update_config(lambda fresh: _note_grafana_sync(fresh, result))


@app.post("/api/pv_arrays")
def api_add_pv_array():
    cfg = config_store.load_config()
    array = config_store.add_pv_array(cfg, _force_hybrid_if_ecoflow(request.get_json(force=True)))
    _grafana_sync_best_effort(cfg)
    return jsonify(array), 201


@app.put("/api/pv_arrays/<array_id>")
def api_update_pv_array(array_id):
    cfg = config_store.load_config()
    updated = config_store.update_pv_array(cfg, array_id, _force_hybrid_if_ecoflow(request.get_json(force=True)))
    if updated is None:
        return jsonify({"error": "no encontrado"}), 404
    _grafana_sync_best_effort(cfg)
    return jsonify(updated)


@app.delete("/api/pv_arrays/<array_id>")
def api_delete_pv_array(array_id):
    cfg = config_store.load_config()
    ok = config_store.delete_pv_array(cfg, array_id)
    if ok:
        _grafana_sync_best_effort(cfg)
    return jsonify({"deleted": ok})


@app.post("/api/grafana/sync")
def api_grafana_sync():
    """Resync MANUAL desde el boton de la interfaz -- a diferencia de
    _grafana_sync_best_effort (automatico, silencioso en el log), este SI
    devuelve el resultado/error tal cual a quien pulso el boton."""
    cfg = config_store.load_config()
    result = grafana_sync.sync(cfg.get("grafana_url", ""), cfg.get("grafana_token", ""), cfg.get("pv_arrays", []))
    # La sincronizacion tarda (llamadas a Grafana): se anota sobre la config
    # de AHORA, no sobre la leida antes de empezar.
    _update_config(lambda fresh: _note_grafana_sync(fresh, result))
    return jsonify(result), (200 if result["ok"] else 502)


@app.get("/api/entity_types")
def api_entity_types():
    return jsonify(config_store.ENTITY_TYPES)


@app.post("/api/tracked_entities")
def api_add_tracked_entity():
    cfg = config_store.load_config()
    entity = config_store.add_tracked_entity(cfg, request.get_json(force=True))
    return jsonify(entity), 201


@app.put("/api/tracked_entities/<entity_id>")
def api_update_tracked_entity(entity_id):
    cfg = config_store.load_config()
    updated = config_store.update_tracked_entity(cfg, entity_id, request.get_json(force=True))
    if updated is None:
        return jsonify({"error": "no encontrada"}), 404
    return jsonify(updated)


@app.delete("/api/tracked_entities/<entity_id>")
def api_delete_tracked_entity(entity_id):
    cfg = config_store.load_config()
    ok = config_store.delete_tracked_entity(cfg, entity_id)
    return jsonify({"deleted": ok})


@app.post("/api/deferrable_loads")
def api_add_deferrable_load():
    cfg = config_store.load_config()
    load = config_store.add_deferrable_load(cfg, request.get_json(force=True))
    return jsonify(load), 201


@app.put("/api/deferrable_loads/<load_id>")
def api_update_deferrable_load(load_id):
    cfg = config_store.load_config()
    updated = config_store.update_deferrable_load(cfg, load_id, request.get_json(force=True))
    if updated is None:
        return jsonify({"error": "no encontrada"}), 404
    return jsonify(updated)


@app.delete("/api/deferrable_loads/<load_id>")
def api_delete_deferrable_load(load_id):
    cfg = config_store.load_config()
    ok = config_store.delete_deferrable_load(cfg, load_id)
    if ok:
        deferrable_store.clear_load(load_id)
    return jsonify({"deleted": ok})


@app.post("/api/deferrable_loads/<load_id>/reschedule")
def api_reschedule_deferrable_load(load_id):
    """Solo relevante para frequency="once" ya ejecutada: la vuelve a
    dejar pendiente de programar, sin tocar el resto de su configuracion."""
    cfg = config_store.load_config()
    updated = config_store.update_deferrable_load(cfg, load_id, {"done": False})
    if updated is None:
        return jsonify({"error": "no encontrada"}), 404
    deferrable_store.clear_load(load_id)
    return jsonify(updated)


@app.get("/api/status")
def api_status():
    with _state_lock:
        return jsonify(_last_status)


def _live_solar_now_w(cfg: dict) -> float | None:
    """
    Solar en vivo AHORA MISMO: arrays con sensor de HA + arrays vinculados
    a un puerto MPPT de una bateria EcoFlow (ver `_ecoflow_pv_live_overrides`)
    — cada array cuenta una vez, de la fuente que le corresponda. Usado
    por `/api/live` y por `_live_sensor_loop` (mismo numero en los dos
    sitios, sin duplicar la logica).
    """
    ecoflow_pv_overrides = _ecoflow_pv_live_overrides(cfg)
    pv_vals = []
    for a in cfg["pv_arrays"]:
        if a["id"] in ecoflow_pv_overrides:
            pv_vals.append(ecoflow_pv_overrides[a["id"]])
        elif a.get("current_sensor"):
            v = _plausible_power_w(
                ha_client.get_numeric_state(a["current_sensor"], default=None), f"array solar {a.get('name', a['id'])}")
            if v is not None:
                pv_vals.append(v)
    return round(sum(pv_vals)) if pv_vals else None


def _live_solar_per_array_w(cfg: dict) -> list[tuple[str, str, float]]:
    """
    Igual que `_live_solar_now_w`, pero SIN sumar: un (id, nombre, watts)
    por cada array de Configuración → Solar que tenga dato en vivo ahora
    mismo (misma fuente por array que ya usa el total, EcoFlow MPPT o
    sensor de HA declarado) — para poder publicar un sensor por panel/
    tejado declarado, a peticion expresa del usuario, ademas del agregado
    que ya se publica en `sensor.battery_orchestrator_solar_power`.
    """
    ecoflow_pv_overrides = _ecoflow_pv_live_overrides(cfg)
    out = []
    for a in cfg["pv_arrays"]:
        if a["id"] in ecoflow_pv_overrides:
            out.append((a["id"], a.get("name") or a["id"], ecoflow_pv_overrides[a["id"]]))
        elif a.get("current_sensor"):
            v = _plausible_power_w(
                ha_client.get_numeric_state(a["current_sensor"], default=None), f"array solar {a.get('name', a['id'])}")
            if v is not None:
                out.append((a["id"], a.get("name") or a["id"], v))
    return out


def _live_total_load_w(cfg: dict, pv_now_w: float | None, live_charge_w: float,
                        live_discharge_w: float, live_battery_data_ok: bool) -> float | None:
    """
    Consumo TOTAL reconstruido de la casa ahora mismo (sol + descarga de
    batería + lo que venga de red) -- a peticion expresa del usuario, tras
    confundir el panel "Consumo casa" del dashboard de Grafana (que
    apuntaba a `load_sensor`/`net_grid_sensor` en bruto) con el consumo
    real: NINGUNO de esos dos sensores, por si solo, es "cuanto gasta la
    casa" -- ver el comentario de `load_sensor_mode` en config_store.py.
    `load_sensor` (modo "separate") ya viene SIN la carga de baterias, y
    `net_grid_sensor` (modo "combined") es solo el punto de conexion, ni
    siquiera resta la bateria. Mismo calculo que ya hace `/api/live`
    inline para el diagrama de "Flujo de energia" (mantener ambos en
    sincronia si alguno cambia), pero devuelto aqui aparte para poder
    publicarlo TAMBIEN como sensor propio (ver `sensor.
    battery_orchestrator_load`, `_live_sensor_loop`) y que Grafana pueda
    consultar el numero real en vez del sensor de red en bruto.

    None si no hay datos en vivo suficientes ahora mismo -- nunca se cae a
    la previsión del planificador, esto es explicitamente el dato EN VIVO.
    """
    load_sensor_mode = cfg.get("load_sensor_mode") or "separate"
    if load_sensor_mode == "combined":
        net_grid_sensor = cfg.get("net_grid_sensor")
        if not net_grid_sensor:
            return None
        net_grid_now_w = _net_grid_now_w(cfg)
        if net_grid_now_w is None or pv_now_w is None or not live_battery_data_ok:
            return None
        return max(0.0, pv_now_w + net_grid_now_w + live_discharge_w - live_charge_w)

    load_sensor = cfg.get("load_sensor")
    base_load_now_w = ha_client.get_numeric_state(load_sensor, default=None) if load_sensor else None
    total, _surplus = _live_total_and_surplus(
        False, base_load_now_w, pv_now_w, live_charge_w, live_discharge_w, live_battery_data_ok,
        _live_export_w(cfg),
    )
    return total


# Potencia que sale por los enchufes Schuko de una unidad STREAM: por BLE el
# puente la da como `ac_power_1/2` (eflib, `pow_get_schuko1/2`), por Cloud llega
# en el flujo MQTT como `powGetSchuko1/2` (el REST no la trae).
_ECOFLOW_OUTLET_FIELDS_BLE = ("ac_power_1", "ac_power_2")
_ECOFLOW_OUTLET_FIELDS_CLOUD = ("powGetSchuko1", "powGetSchuko2")


def _ecoflow_outlets_each_w(state: dict | None, fields: tuple[str, ...]) -> dict[int, float]:
    """{numero de enchufe (1, 2): vatios} de los que el equipo informa."""
    out: dict[int, float] = {}
    for n, f in enumerate(fields, start=1):
        v = (state or {}).get(f)
        try:
            if v is not None:
                out[n] = abs(float(v))
        except (TypeError, ValueError):
            continue
    return out


def _ecoflow_outlet_w(state: dict | None, fields: tuple[str, ...]) -> float | None:
    """Suma de lo que sale por los enchufes, o None si el equipo no lo informa
    (modelo sin enchufes, puente antiguo, o aun no ha llegado el dato)."""
    values = []
    for f in fields:
        v = (state or {}).get(f)
        try:
            if v is not None:
                values.append(abs(float(v)))
        except (TypeError, ValueError):
            continue
    return sum(values) if values else None


_soc_last_seen: dict[str, tuple[float, float]] = {}   # id -> (SOC, reloj monotonico)


def _soc_for_average(battery_id: str, soc: float | None) -> float | None:
    """SOC de una bateria para la media del conjunto: si ahora no responde, el
    ultimo conocido (PLANNING_SOC_MAX_AGE_SECONDS, como el planificador). BUG
    REAL (11-dic, 14:41-15:08): con una unidad cayendose a ratos, la media se
    hacia solo con las demas y el SOC publicado saltaba 60 <-> 66 % sin parar."""
    now = time.monotonic()
    if soc is not None:
        _soc_last_seen[battery_id] = (soc, now)
        return soc
    seen = _soc_last_seen.get(battery_id)
    return seen[0] if seen is not None and now - seen[1] <= PLANNING_SOC_MAX_AGE_SECONDS else None


def _live_battery_totals(cfg: dict, *, fresh: bool = False) -> dict:
    """
    Estado de baterias medido AHORA MISMO (sin previsión ni planificacion)
    — compartido entre `/api/live` (sondeo del dashboard, cada pocos
    segundos) y `_live_sensor_loop` (publicacion frecuente de SOC/potencia
    hacia HA), para no duplicar esta logica en dos sitios.

    `fresh=False` (por defecto, usado por `/api/live`): lee del cache de
    `ecoflow_ble.get_state`, sin abrir conexion BLE nueva -- rapido, y sobre
    todo evita que dos sitios (el dashboard sondeando cada 5s y el bucle
    de fondo cada 10s) intenten conectar por BLE A LA VEZ a la misma
    bateria desde hilos distintos, que puede colgar o desestabilizar la
    conexion del puente. Solo `_live_sensor_loop` pide `fresh=True` — es
    el UNICO sitio que refresca la caché de verdad, una vez cada ~10s,
    nunca en paralelo consigo mismo.
    """
    battery_live = []
    total_capacity_wh, current_soc_wh = 0.0, 0.0
    live_charge_w = 0.0
    live_discharge_w = 0.0
    live_battery_data_ok = False
    # DOS señales de potencia distintas para EcoFlow, no una -- ver el
    # comentario largo mas abajo: `net_power` (por unidad, `grid_power`)
    # alimenta `battery_live`/capacidad/salud; `group_power` (agregado del
    # pack, `battery_power`, deduplicado por grupo) alimenta el TOTAL
    # `live_charge_w`/`live_discharge_w` de aqui abajo -- sumar `grid_power`
    # de las 4 unidades de un mismo pack NO reconstruye el total real (no
    # es una señal aditiva entre unidades del mismo grupo), asi que el
    # agregado tiene que seguir viniendo de la señal que SI es del grupo.
    ecoflow_main_sns_counted: set[str] = set()
    group_owners = _ecoflow_group_owners(cfg["batteries"])
    group_sizes: dict[str, int] = {}
    for gb in cfg["batteries"]:
        if (gb.get("source") or "ha") == "ecoflow":
            gk = _ecoflow_group_key(gb, gb.get("ecoflow_ble_address"))
            group_sizes[gk] = group_sizes.get(gk, 0) + 1
    for b in cfg["batteries"]:
        source = b.get("source") or "ha"
        group_power = None
        grid_raw = None     # puerto de alterna de la unidad tal cual (+ entrega), ver efficiency_store

        if source == "ecoflow":
            # El SOC es siempre por unidad (`battery_level_main` por BLE,
            # `bmsBattSoc` por Cloud). `net_power` (usado en `battery_live`
            # y por capacidad/salud, ver capacity_store.update en run_cycle)
            # tambien es por unidad: `grid_power`/`gridConnectionPower`, NO
            # `battery_power`/`powGetBpCms` (esos SI son del grupo/pack
            # entero -- se usan aqui abajo SOLO para `group_power`, el
            # agregado del sistema). Confirmado con lecturas reales de las
            # 4 unidades: `grid_power` sale distinto y variable por unidad,
            # no el mismo numero compartido re-muestreado -- cada modulo
            # mide su propio punto de conexion en la cadena, tenga o no
            # inversor propio.
            soc, power, net_power = None, None, None
            # Lo que sale por los enchufes de ESTA unidad: `grid_power` es lo
            # que toma de red, enchufes incluidos -- sin restarlo, la carga de
            # la bateria salia inflada (EF-60999: 248 W "cargando" con 113 W
            # entrando de verdad y 125 W saliendo por su Schuko, 1-nov) y con
            # ella la capacidad/salud aprendidas.
            outlets_w = None
            outlets_each: dict[int, float] = {}
            own_battery_power = False
            ecoflow_mode = b.get("ecoflow_mode")
            # De donde ha venido el dato de ESTE ciclo -- para el iconito
            # BT/Cloud del dashboard, no afecta a nada mas. Si el SOC vino
            # de un lado se queda con ese; si el SOC no llego de ninguno
            # pero si la potencia, se usa esa como pista.
            ecoflow_source = None

            if ecoflow_mode in ("bluetooth", "hybrid"):
                address, user_id = b.get("ecoflow_ble_address"), cfg.get("ecoflow_user_id")
                if address and user_id:
                    state = ecoflow_ble.get_state(address, user_id, fresh=fresh)
                    if state:
                        # battery_level_main = SOC de ESTA unidad;
                        # battery_level = SOC agregado de todo el grupo
                        # BKW si hay varias enlazadas — no sirve por
                        # bateria (ver comentario mas arriba).
                        if state.get("battery_level_main") is not None:
                            try:
                                soc = float(state["battery_level_main"])
                                ecoflow_source = "bluetooth"
                            except (TypeError, ValueError):
                                pass
                        # BUG REAL, corregido a peticion expresa del usuario tras
                        # verificar con lecturas reales de las 4 unidades: `battery_
                        # power` (`pow_get_bp_cms`) SI es del grupo/pack entero (por
                        # eso antes se repartia "solo la dueña se lo queda"), pero
                        # `grid_power` (`grid_connection_power`) es una lectura PROPIA
                        # de cada unidad -- confirmado en real, valores distintos y
                        # variables por unidad leidos casi al mismo instante (no el
                        # mismo numero compartido re-muestreado). Cada modulo mide su
                        # propio punto de conexion en la cadena, tenga o no inversor
                        # propio (`max_ac_in_power`) -- asi que YA NO hace falta
                        # restringir esto a la unidad "dueña" del grupo, cada bateria
                        # se queda con su propio dato.
                        #
                        # Convenio de signo: `grid_power` salio NEGATIVO en las 4
                        # unidades mientras `charging_task_enabled=true` (importando
                        # de red para cargar) -- de ahi el signo invertido para
                        # encajar con el convenio de `net_power` de este modulo
                        # (positivo = cargando). Confirmado el 2-nov contra `battery_power`:
                        # Ultra X descargando grid_power +1157 W con la bateria a -1198 W.
                        if state.get("grid_power") is not None:
                            net_power = -float(state["grid_power"])
                            grid_raw = float(state["grid_power"])
                            ecoflow_source = ecoflow_source or "bluetooth"
                            outlets_w = _ecoflow_outlet_w(state, _ECOFLOW_OUTLET_FIELDS_BLE)
                            outlets_each = _ecoflow_outlets_each_w(state, _ECOFLOW_OUTLET_FIELDS_BLE)
                        # Unidad sola en su grupo (2-nov: las cuatro STREAM son
                        # independientes): `battery_power` ya es SU bateria, con el
                        # sol que entra por DC y los enchufes incluidos. Por la red
                        # (`grid_power`) no se veia el sol: la Ultra X "descargo"
                        # 5,0 kWh entre el 96 % y el 8 % de sus 3,84 kWh, y su
                        # capacidad aprendida salia al 150-180 %.
                        if (state.get("battery_power") is not None
                                and group_sizes.get(_ecoflow_group_key(b, address), 0) == 1):
                            net_power = float(state["battery_power"])
                            own_battery_power = True    # enchufes ya incluidos: no se restan
                        # `group_power`: agregado del pack para el TOTAL del
                        # sistema (`live_charge_w`/`live_discharge_w` mas abajo)
                        # -- unica excepcion que SIGUE deduplicando por grupo,
                        # ver el comentario grande al principio del bucle.
                        if state.get("battery_power") is not None:
                            group_key = _ecoflow_group_key(b, address)
                            if (group_key not in ecoflow_main_sns_counted
                                    and group_owners.get(group_key) == b.get("id")):
                                group_power = float(state["battery_power"])
                                ecoflow_main_sns_counted.add(group_key)

            if ecoflow_mode in ("cloud", "hybrid") and (soc is None or net_power is None):
                access_key, secret_key = cfg.get("ecoflow_access_key"), cfg.get("ecoflow_secret_key")
                if access_key and secret_key:
                    client = ecoflow_cloud.get_client(access_key, secret_key)
                    sn = b.get("ecoflow_sn")
                    main_sn = b.get("ecoflow_main_sn")
                    if soc is None:
                        state = client.get_live_state(sn, required_fields=battery_exec.ECOFLOW_SOC_FIELDS) if (client and sn) else None
                        if state:
                            # Mismo criterio que battery_exec._read_ecoflow_soc_pct_via_cloud
                            # (ver el comentario extenso alli): `cmsBattSoc` es el
                            # campo del SISTEMA y las unidades esclavas lo devuelven
                            # a 0.0 por REST -- aceptarlo como 0% real hacia que se
                            # vieran vacias. Ademas, el `break` estaba FUERA del
                            # try/except: si `float()` fallaba, se salia del bucle
                            # igualmente sin probar los campos siguientes.
                            for field in battery_exec.ECOFLOW_SOC_FIELDS:
                                raw_soc = state.get(field)
                                if raw_soc is None:
                                    continue
                                try:
                                    candidate = float(raw_soc)
                                except (TypeError, ValueError):
                                    continue
                                if field == "cmsBattSoc" and candidate == 0:
                                    continue
                                soc = candidate
                                ecoflow_source = "cloud"
                                break
                    if net_power is None and sn:
                        # Mismo criterio que por BLE (ver comentario extenso arriba):
                        # `gridConnectionPower` es propio de CADA unidad (se pide con
                        # su propio `sn`, no el `main_sn` del grupo) -- ya no se
                        # restringe a la unidad dueña del grupo.
                        own_state = client.get_live_state(sn, required_fields=("gridConnectionPower",)) if client else None
                        if own_state and own_state.get("gridConnectionPower") is not None:
                            net_power = -float(own_state["gridConnectionPower"])
                            grid_raw = float(own_state["gridConnectionPower"])
                            ecoflow_source = ecoflow_source or "cloud"
                            outlets_w = _ecoflow_outlet_w(own_state, _ECOFLOW_OUTLET_FIELDS_CLOUD)
                            outlets_each = _ecoflow_outlets_each_w(own_state, _ECOFLOW_OUTLET_FIELDS_CLOUD)
                    if (group_power is None and main_sn
                            and main_sn not in ecoflow_main_sns_counted
                            and group_owners.get(main_sn, b.get("id")) == b.get("id")):
                        # `group_power` via Cloud -- independiente de si `net_power`
                        # (por unidad) ya vino de BLE o no, ver comentario grande
                        # al principio del bucle.
                        main_state = client.get_live_state(main_sn, required_fields=("powGetBpCms",)) if client else None
                        if main_state and main_state.get("powGetBpCms") is not None:
                            group_power = float(main_state["powGetBpCms"])
                            ecoflow_main_sns_counted.add(main_sn)

            if net_power is not None and outlets_w is None and not own_battery_power \
                    and ecoflow_mode in ("cloud", "hybrid") and b.get("ecoflow_sn"):
                access_key, secret_key = cfg.get("ecoflow_access_key"), cfg.get("ecoflow_secret_key")
                client = ecoflow_cloud.get_client(access_key, secret_key) if (access_key and secret_key) else None
                cloud_state = client.get_live_state(b["ecoflow_sn"], required_fields=("gridConnectionPower",)) if client else None
                outlets_w = _ecoflow_outlet_w(cloud_state, _ECOFLOW_OUTLET_FIELDS_CLOUD)
                outlets_each = _ecoflow_outlets_each_w(cloud_state, _ECOFLOW_OUTLET_FIELDS_CLOUD)
            if net_power is not None and outlets_w and not own_battery_power:
                net_power -= outlets_w
            net_power = _plausible_power_w(net_power, f"batería {b.get('name', b.get('id'))} (EcoFlow)")
            group_power = _plausible_power_w(group_power, f"batería {b.get('name', b.get('id'))} (EcoFlow, agregado del pack)")
            if net_power is not None:
                power = abs(net_power) if net_power < 0 else None  # power_w = solo descarga, mismo criterio que el resto
        else:
            soc = ha_client.get_numeric_state(b["soc_sensor"], default=None)
            power = ha_client.get_numeric_state(b.get("power_sensor"), default=None) if b.get("power_sensor") else None

            # net_power_w: potencia CON SIGNO (positiva cargando, negativa
            # descargando), pensada para poder ver en vivo tambien la carga,
            # no solo la descarga (que es lo unico que da power_sensor). Se
            # calcula segun el modo que haya elegido el usuario para esta
            # bateria — "combined" (un sensor con signo ya de por si) o
            # "separate" (dos sensores, cada uno siempre positivo o cero).
            # Instalaciones de antes de que existiera este desplegable no
            # tienen "power_sensor_mode" guardado: se tratan como "separate"
            # con solo el de descarga relleno, que es exactamente su
            # comportamiento de siempre (no se pierde nada al actualizar).
            mode = b.get("power_sensor_mode") or ("separate" if b.get("power_sensor") or b.get("charge_power_sensor") else "none")
            net_power = None
            if mode == "combined" and b.get("net_power_sensor"):
                net_power = ha_client.get_numeric_state(b.get("net_power_sensor"), default=None)
            elif mode == "separate":
                charge = (
                    ha_client.get_numeric_state(b.get("charge_power_sensor"), default=None)
                    if b.get("charge_power_sensor") else None
                )
                if charge is not None or power is not None:
                    net_power = abs(charge or 0.0) - abs(power or 0.0)

        net_power = _plausible_power_w(net_power, f"batería {b.get('name', b.get('id'))}")
        battery_live.append({
            "id": b["id"], "name": b["name"], "soc_pct": soc, "power_w": power, "net_power_w": net_power,
            "outlets_w": round(outlets_w, 1) if source == "ecoflow" and outlets_w is not None else None,
            "outlets_each_w": dict(outlets_each) if source == "ecoflow" else {},
            "grid_w": grid_raw if source == "ecoflow" else None,
            "ecoflow_source": ecoflow_source if source == "ecoflow" else None,
        })
        # Para el TOTAL del sistema, una bateria EcoFlow aporta `group_power`
        # (agregado del pack, deduplicado -- None si es una unidad miembro,
        # no la dueña, su parte ya la aporto la dueña) en vez de `net_power`
        # (por unidad, solo vale para `battery_live`/capacidad -- sumarlo
        # aqui contaria la misma energia del pack varias veces o de forma
        # no aditiva, ver comentario grande al principio del bucle). Una
        # bateria no-EcoFlow no tiene concepto de grupo: aporta `net_power`
        # tal cual, como siempre.
        contribution = group_power if source == "ecoflow" else net_power
        if contribution is not None:
            live_battery_data_ok = True
            if contribution > 0:
                live_charge_w += contribution
            else:
                live_discharge_w += abs(contribution)
        soc_for_average = _soc_for_average(b["id"], soc)
        if soc_for_average is not None:
            cap = float(b.get("capacity_wh", 0))
            total_capacity_wh += cap
            current_soc_wh += soc_for_average / 100 * cap
    current_soc_pct = round(100 * current_soc_wh / total_capacity_wh, 1) if total_capacity_wh else None

    return {
        "battery_live": battery_live,
        "current_soc_pct": current_soc_pct,
        "live_charge_w": live_charge_w,
        "live_discharge_w": live_discharge_w,
        "live_battery_data_ok": live_battery_data_ok,
    }


@app.get("/api/live")
def api_live():
    """
    Lectura RAPIDA de solo lectura: nada de previsión, planificacion ni
    ejecucion, solo el estado medido en Home Assistant AHORA MISMO. Pensada
    para que el dashboard refresque los numeros "en vivo" cada pocos
    segundos sin esperar al proximo ciclo completo de optimizacion (que es
    mas lento y solo se relanza cada `cycle_seconds`).
    """
    cfg = config_store.load_config()

    live = _live_battery_totals(cfg)
    battery_live = live["battery_live"]
    current_soc_pct = live["current_soc_pct"]
    live_charge_w = live["live_charge_w"]
    live_discharge_w = live["live_discharge_w"]
    live_battery_data_ok = live["live_battery_data_ok"]

    pv_now_w = _live_solar_now_w(cfg)

    # Modo "combined" (ver "Consumo de la casa" en Configuración): sin
    # sensor de consumo ya neteado, se reconstruye con el balance fisico
    # del panel — sol + red neta (con signo) + descarga − carga — a partir
    # del medidor de red EN BRUTO, mismo criterio que usa run_cycle.
    load_sensor_mode = cfg.get("load_sensor_mode") or "separate"
    net_grid_sensor = cfg.get("net_grid_sensor")
    net_grid_now_w = None
    if load_sensor_mode == "combined" and net_grid_sensor:
        net_grid_now_w = _net_grid_now_w(cfg)
        load_now_w = None
        if net_grid_now_w is not None and pv_now_w is not None and live_battery_data_ok:
            load_now_w = max(0.0, pv_now_w + net_grid_now_w + live_discharge_w - live_charge_w)
    else:
        # Modo "separate": `load_sensor` (p.ej. "consumo_instantaneo") es
        # SOLO el lado de red, ya sin la carga de baterias — NO es el
        # consumo total de la vivienda (ver comentario en config_store.py
        # y la formula identica en ha_client.true_load_forecast). Hay que
        # sumarle de vuelta el solar y la descarga de baterias para
        # reconstruir el consumo real, igual que ya se hace en modo
        # "combined" un poco mas arriba — si no, cualquier consumo que la
        # bateria o el sol esten cubriendo AHORA MISMO desaparece del
        # "Flujo de energia" (queda un total absurdamente bajo mientras la
        # bateria descarga cientos de W).
        load_sensor = cfg.get("load_sensor")
        base_load_now_w = ha_client.get_numeric_state(load_sensor, default=None) if load_sensor else None
        # Misma cuenta que `run_cycle` y que el sensor publicado
        # (`_live_total_and_surplus`): antes habia tres copias y discrepaban.
        load_now_w, _surplus = _live_total_and_surplus(
            False, base_load_now_w, pv_now_w, live_charge_w, live_discharge_w, live_battery_data_ok,
            _live_export_w(cfg),
        )

    # Flujo de energia y margen de potencia contratada, calculados AQUI
    # (no en run_cycle) para que se refresquen cada vez que se pide
    # /api/live — cada 5s desde el dashboard (ver refreshLive en
    # index.html), sin esperar al proximo ciclo completo de optimizacion
    # (`cycle_seconds`, hasta 60s). La atribucion solar/red de la carga de
    # baterias tambien se calcula en vivo aqui (si el excedente solar
    # AHORA MISMO cubre lo que se esta cargando, se atribuye a solar; el
    # resto a red) en vez de depender de la decision que tomo el
    # planificador en su ultimo ciclo — mas preciso y sin ninguna
    # dependencia del ciclo.
    energy_flow_live = None
    if load_now_w is not None:
        solar_w = pv_now_w or 0.0
        solar_to_casa_w = min(solar_w, load_now_w)
        charge_w = live_charge_w if live_battery_data_ok else 0.0
        discharge_w = live_discharge_w if live_battery_data_ok else 0.0
        # Misma funcion que `run_cycle` (grid_flow.py): antes esta formula
        # estaba copiada aqui y NO aplicaba el medidor de red real del modo
        # "combined", asi que el dashboard y el contador podian discrepar.
        _fl = grid_flow.flows(load_now_w, solar_w, charge_w, discharge_w, net_grid_now_w)
        solar_to_batt_w, batt_to_casa_w = _fl["solar_to_batt_w"], _fl["batt_to_casa_w"]
        grid_total_w = _fl["grid_total_w"]
        energy_needed_w = load_now_w + charge_w
        autoconsumo_pct = 100.0
        if energy_needed_w > 0:
            autoconsumo_pct = max(0.0, min(100.0, 100.0 * (1 - grid_total_w / energy_needed_w)))
        energy_flow_live = {
            "solar_w": round(solar_w),
            "load_w": round(load_now_w),
            "solar_to_casa_w": round(solar_to_casa_w),
            "solar_to_batt_w": round(solar_to_batt_w),
            "batt_to_casa_w": round(batt_to_casa_w),
            "battery_net_w": round(charge_w - discharge_w),
            "grid_w": round(grid_total_w),
            "autoconsumo_pct": round(autoconsumo_pct, 1),
            "contracted_power_w": float(cfg["general"].get("contracted_power_w") or 0),
            # Ver `_live_export_w` / comentario homologo en run_cycle: solo
            # informativo, no forma parte de load_w/grid_w ni del margen.
            "vertido_w": (lambda v: round(v) if v is not None else None)(_live_export_w(cfg, known_net_grid_w=net_grid_now_w)),
        }

    deferrable_live = []
    for load in cfg.get("deferrable_loads", []):
        try:
            switch_state = ha_client.get_state(load["switch_entity"])["state"]
        except (ha_client.HAError, requests.RequestException):
            switch_state = None
        power_sensor = load.get("power_sensor")
        power = ha_client.get_numeric_state(power_sensor, default=None) if power_sensor else None
        deferrable_live.append({
            "id": load["id"], "name": load["name"],
            "switch_state": switch_state, "power_w": power,
            "schedule": deferrable_store.get_schedule(load["id"]),
        })

    return jsonify({
        "now": datetime.now().isoformat(),
        "batteries": battery_live,
        "current_soc_pct": current_soc_pct,
        "pv_now_w": pv_now_w,
        "load_now_w": load_now_w,
        "deferrable_loads": deferrable_live,
        "energy_flow": energy_flow_live,
    })


@app.get("/api/battery_health")
def api_battery_health():
    cfg = config_store.load_config()
    # Cruzado por id, NO por nombre: dos baterias pueden compartir nombre, o
    # una puede haberse renombrado, y en ambos casos cruzar por nombre
    # atribuiria la salud/ciclos de una bateria a otra distinta.
    cycles = {h["id"]: h for h in lifetime_store.get_all_health(cfg["batteries"])}
    capacity = capacity_store.get_all_health(cfg["batteries"])
    combined = []
    for c in capacity:
        cyc = cycles.get(c["id"], {})
        combined.append({
            **c,
            "equivalent_cycles": cyc.get("equivalent_cycles", 0.0),
            "charged_kwh": cyc.get("charged_kwh", 0.0),
            "discharged_kwh": cyc.get("discharged_kwh", 0.0),
            "since": cyc.get("since"),
        })
    return jsonify(combined)


def _hourly_from_history(entries: list[dict], value_fn) -> list[tuple[datetime, float]]:
    """[(hora, Wh)] ordenado, aplicando `value_fn` a cada entrada del historico.
    Cada entrada YA es una hora, asi que W durante 1 h = Wh directamente."""
    hourly: list[tuple[datetime, float]] = []
    for e in entries:
        dt_str = e.get("dt")
        if not dt_str:
            continue
        try:
            dt = datetime.fromisoformat(dt_str).astimezone()  # naive local -> tz-aware, HA lo exige
        except (ValueError, TypeError):
            continue
        try:
            value = value_fn(e)
        except (TypeError, ValueError, KeyError):
            continue
        if value is None:
            continue
        try:
            hourly.append((dt, max(0.0, float(value))))
        except (TypeError, ValueError):
            continue
    hourly.sort(key=lambda x: x[0])
    return hourly


def _statistics_points(hourly: list[tuple[datetime, float]]) -> tuple[list[dict], float]:
    """Convierte [(hora, Wh)] en los puntos que pide `recorder/import_statistics`:
    "sum" es el ACUMULADO hasta el final de esa hora, no la energia de la hora
    sola. Devuelve tambien el acumulado final, para poder dejar el contador
    local en el mismo sitio."""
    points: list[dict] = []
    running_wh = 0.0
    if hourly:
        # Punto ancla a 0 justo antes del primer dato: sin el, HA dibujaria el
        # primer valor como si viniera de la nada.
        points.append({"start": (hourly[0][0] - timedelta(hours=1)).isoformat(), "sum": 0.0})
        for dt, wh in hourly:
            running_wh += wh
            points.append({"start": dt.isoformat(), "sum": round(running_wh / 1000, 3)})
    return points, running_wh


def _grid_flows_for_hour(entry: dict) -> tuple[float, float]:
    """(importado_wh, vertido_wh) de UNA hora del historico, con la misma
    formula fisica que el flujo en vivo: lo que el excedente solar cubre va a
    solar y solo el resto a red -- no la etiqueta todo-o-nada del planificador,
    que era la que sobrecontabilizaba la importacion."""
    pv = float(entry.get("pv_w") or 0.0)
    load = float(entry.get("load_w") or 0.0)
    charge = float(entry.get("charge_w") or 0.0)
    discharge = float(entry.get("discharge_w") or 0.0)
    solar_to_casa = min(pv, load)
    surplus = max(0.0, pv - load)
    solar_to_batt = min(surplus, charge)
    grid_to_batt = max(0.0, charge - solar_to_batt)
    grid_to_casa = max(0.0, load - solar_to_casa - discharge)
    return grid_to_casa + grid_to_batt, max(0.0, surplus - solar_to_batt)


@app.get("/api/energy/history")
def api_energy_history():
    """El historico horario propio del addon, tal cual (`history_store`).

    Solo LEE. Hasta ahora estos datos solo los tocaba el boton de reconstruir,
    que ademas ESCRIBE -- asi que no habia forma de mirarlos sin efectos.
    Y son la unica fuente propia que sobrevive cuando la lectura de potencia
    falla: guardan por hora lo que el planificador aplico de verdad y el SOC
    medido, que son independientes entre si y se pueden contrastar.

    Sirvio exactamente para eso: recuperar la carga de unos dias en los que el
    contador de energia se quedo congelado (ver el arreglo de la potencia de
    grupo en 0.77.1) -- la suma de `charge_w` de un dia y el salto de SOC de
    ese mismo dia coincidieron dentro del 5%.
    """
    try:
        entries = history_store.get_all()
    except Exception:
        log.exception("Fallo leyendo el historico propio")
        return jsonify({"error": "no se ha podido leer el historico"}), 500
    return jsonify({
        "count": len(entries),
        "capacity_wh": sum(float(b.get("capacity_wh") or 0) for b in config_store.load_config()["batteries"]),
        "entries": entries,
    })


@app.post("/api/energy/backfill_history")
def api_energy_backfill_history():
    """
    Boton manual en Configuración: reconstruye el historico del Panel de
    Energia de HA para sensor.battery_orchestrator_energy_charged/
    discharged en vez de dejar que su primera publicacion aparezca como
    un salto de golpe (el total acumulado entero de una vez, feo en la
    grafica). Se reparte sobre las horas REALES en que se movio esa
    energia usando el historico horario ya guardado (`history_store`,
    hasta 8 dias de detalle) — lo de antes de esos 8 dias, sin detalle
    horario, se pone como un unico escalon justo antes de que empiece el
    detalle real (no se inventa un reparto que no se puede verificar).

    Accion pensada para UNA sola vez — repetirla no duplica energia (HA
    sobrescribe el mismo statistic_id para las mismas horas), pero
    tampoco aporta nada si ya se hizo y no ha cambiado el historico desde
    entonces.
    """
    cfg = config_store.load_config()
    batteries = [_battery_from_cfg(b, cfg) for b in cfg["batteries"]]
    battery_keys = [_stable_battery_key(b) for b in batteries]
    entries = history_store.get_all()

    # BUG REAL, confirmado en produccion: pulsar este boton con `history_store`
    # recien estrenado (o vacio por cualquier otro motivo) reconstruye un
    # total de 0 kWh -- no porque no se haya cargado/descargado nada, sino
    # porque no hay historico del que partir. Y ese 0 se aplicaba igual via
    # `set_totals`/`rescale_to_aggregate` mas abajo, BORRANDO de un plumazo
    # el acumulado real que hubiera hasta entonces (visto tal cual: 129.44 kWh
    # cargados y 93.98 descargados reales, reemplazados por 0 el 21 de agosto
    # a las 19:00, la primera vez que se peino con `history_store` todavia sin
    # ni una hora de detalle). Con menos de un dia de detalle no hay reparto
    # fiable que hacer -- se rechaza aqui, antes de tocar nada, en vez de
    # reconstruir con lo que hay y confiar en que nadie pulse el boton
    # demasiado pronto.
    MIN_ENTRIES_FOR_BACKFILL = 24
    if len(entries) < MIN_ENTRIES_FOR_BACKFILL:
        return jsonify({
            "error": (
                f"histórico insuficiente para reconstruir con garantías "
                f"({len(entries)} hora(s) de detalle, hacen falta al menos "
                f"{MIN_ENTRIES_FOR_BACKFILL}) — reconstruir ahora pondría los "
                "acumulados a cero en vez de dejarlos como están"
            ),
        }), 409

    results = {}

    # --- bateria: se reconstruye ENTERA desde el historico horario ----------
    # Antes se usaba el acumulado de `lifetime_store` como total y el historico
    # solo para repartirlo. Pero ese acumulado venia inflado (la potencia de un
    # grupo EcoFlow enlazado se sumaba una vez POR BATERIA declarada), asi que
    # el reparto heredaba el error. `history_store` guarda los valores del
    # PLANIFICADOR (`now_hp.*`), que nunca pasaron por la lectura en vivo
    # inflada -- es una base limpia. Al final se reescala `lifetime_store` al
    # total reconstruido para que el sensor en vivo siga desde ahi sin salto.
    battery_finals = {}
    for direction, field in (("charged", "charge_w"), ("discharged", "discharge_w")):
        hourly = _hourly_from_history(entries, lambda e, f=field: e.get(f))
        points, final_wh = _statistics_points(hourly)
        entity_id = f"sensor.battery_orchestrator_energy_{direction}"
        ok = ha_statistics.import_statistics(entity_id, "kWh", points)
        battery_finals[direction] = final_wh
        results[direction] = {"ok": ok, "points": len(points), "final_kwh": round(final_wh / 1000, 3)}

    # --- red importada / vertida -------------------------------------------
    # Con la MISMA formula fisica que usa ya el flujo en vivo (ver el
    # comentario junto a `solar_to_batt_w` en run_cycle), no la etiqueta
    # todo-o-nada del planificador que sobrecontabilizaba la importacion.
    grid_hourly = {
        "grid_imported_energy": _hourly_from_history(entries, lambda e: _grid_flows_for_hour(e)[0]),
        "grid_exported_energy": _hourly_from_history(entries, lambda e: _grid_flows_for_hour(e)[1]),
    }
    grid_finals = {}
    # Direccion con contador de energia declarado: su acumulado YA es el del
    # medidor. Reconstruirlo desde el historico del planificador lo sustituiria
    # por la misma fuente que origino el desfase -- no se toca.
    _declared = {
        "grid_imported_energy": bool(cfg.get("grid_import_energy_sensor")) and not grid_flow.shared_solar(cfg),
        "grid_exported_energy": bool(cfg.get("grid_export_energy_sensor")),
    }
    for name, hourly in grid_hourly.items():
        if _declared[name]:
            grid_finals[name] = None
            results[name] = {"ok": True, "skipped": "contador de energia declarado"}
            continue
        points, final_wh = _statistics_points(hourly)
        ok = ha_statistics.import_statistics(f"sensor.battery_orchestrator_{name}", "kWh", points)
        grid_finals[name] = final_wh
        results[name] = {"ok": ok, "points": len(points), "final_kwh": round(final_wh / 1000, 3)}

    # --- solar --------------------------------------------------------------
    solar_hourly = _hourly_from_history(entries, lambda e: e.get("pv_w"))
    solar_points, solar_final_wh = _statistics_points(solar_hourly)
    solar_ok = ha_statistics.import_statistics(
        "sensor.battery_orchestrator_solar_energy", "kWh", solar_points,
    )
    results["solar_energy"] = {
        "ok": solar_ok, "points": len(solar_points), "final_kwh": round(solar_final_wh / 1000, 3),
    }

    all_ok = all(r["ok"] for r in results.values())

    # Alinear los acumuladores locales con lo reconstruido: si no, el sensor
    # seguiria contando desde su total viejo (inflado) y la siguiente
    # publicacion meteria un salto en la grafica que acabamos de arreglar.
    aligned = {}
    if all_ok:
        now_iso = datetime.now().isoformat()
        try:
            _cur = grid_energy_store.totals()
            grid_energy_store.set_totals(
                _cur["imported_kwh"] if grid_finals["grid_imported_energy"] is None else grid_finals["grid_imported_energy"] / 1000,
                _cur["exported_kwh"] if grid_finals["grid_exported_energy"] is None else grid_finals["grid_exported_energy"] / 1000,
                since=now_iso,
            )
            solar_energy_store.set_total_wh(solar_final_wh, since=now_iso)
            aligned["grid"] = True
            aligned["solar"] = True
        except Exception:
            log.exception("Fallo alineando los acumulados de red/solar tras la reconstruccion")
            aligned["grid"] = aligned["solar"] = False
        try:
            aligned["battery"] = lifetime_store.rescale_to_aggregate(
                battery_keys, battery_finals["charged"], battery_finals["discharged"],
            )
        except Exception:
            log.exception("Fallo reescalando los acumulados de bateria tras la reconstruccion")
            aligned["battery"] = False

        # La reconstruccion tarda minutos: guardar el `cfg` leido al empezar
        # pisaria cualquier cambio hecho mientras tanto.
        _update_config(lambda fresh: fresh.__setitem__("_energy_history_backfilled_at", now_iso))

    return jsonify({
        "ok": all_ok,
        # AVISO para quien llama: la reconstruccion se basa en `history_store`,
        # que son los valores del PLANIFICADOR hora a hora y retiene 8 dias. No
        # son lecturas medidas, y todo lo anterior a esos 8 dias NO se
        # reconstruye: se descarta a proposito, porque el acumulado viejo
        # estaba contaminado y no hay forma de saber que parte era buena.
        "basis": "history_store (valores del planificador, 8 dias de detalle horario)",
        "discards_older_than_days": 8,
        "aligned_local_totals": aligned,
        **results,
    })


@app.get("/api/savings")
def api_savings():
    return jsonify(savings_store.get_summary(datetime.now()))


@app.get("/api/anomaly")
def api_anomaly():
    return jsonify(anomaly_store.get_status())


@app.post("/api/run_now")
def api_run_now():
    try:
        _run_cycle_locked()
    except Exception:
        # El detalle completo (tipo de excepcion, traceback) va solo al log
        # del servidor: no se devuelve al cliente para no exponer rutas de
        # ficheros, nombres de sensores internos, etc. via la respuesta.
        log.exception("Fallo al forzar ciclo")
        return jsonify({"error": "No se pudo forzar el ciclo, revisa el log del addon"}), 500
    with _state_lock:
        return jsonify(_last_status)


@app.post("/api/climate/discover")
def api_climate_discover():
    """
    Boton "Buscar zonas de Climate Orchestrator" en la configuracion — el
    UNICO sitio desde donde se llama a `climate_link.discover_zone_ids()`
    en toda la app. Guarda el resultado en config.json
    (`climate_orchestrator_zones`) para que `run_cycle()` lo use tal cual
    en cada ciclo sin volver a descubrir nada por su cuenta (ver
    climate_link.py). Sin Climate Orchestrator instalado, esto
    simplemente guarda una lista vacia — no es un error, es el resultado
    correcto de "no hay nada que encontrar".
    """
    try:
        zone_ids = climate_link.discover_zone_ids()
    except Exception:
        log.exception("Fallo al buscar zonas de Climate Orchestrator")
        return jsonify({"error": "No se pudo buscar zonas, revisa el log del addon"}), 500
    def mutate(fresh):
        fresh["climate_orchestrator_zones"] = zone_ids
        fresh["climate_orchestrator_zones_discovered_at"] = datetime.now().isoformat()

    _update_config(mutate)
    return jsonify({"zones": zone_ids, "count": len(zone_ids)})


@app.post("/api/ecoflow/discover_cloud")
def api_ecoflow_discover_cloud():
    """
    Boton "Buscar baterías EcoFlow" (modo Cloud/Híbrido) en "+ Añadir
    batería" — lista los dispositivos visibles con las credenciales ya
    guardadas (Access/Secret Key), sin darlos de alta como bateria
    todavia: eso es un paso aparte (`POST /api/batteries` con
    `source: "ecoflow"`), para que el usuario pueda elegir cuales de
    verdad quiere gestionar desde aqui, no todo lo que haya en la cuenta.
    """
    cfg = config_store.load_config()
    access_key = cfg.get("ecoflow_access_key")
    secret_key = cfg.get("ecoflow_secret_key")
    if not access_key or not secret_key:
        return jsonify({"error": "Faltan las credenciales de EcoFlow (Access Key / Secret Key)"}), 400
    try:
        devices = ecoflow_cloud.list_devices(access_key, secret_key)
    except (ecoflow_cloud.EcoFlowError, requests.RequestException) as e:
        log.warning(f"Fallo al buscar dispositivos EcoFlow (Cloud): {e}")
        return jsonify({"error": "No se pudo consultar la API de EcoFlow, revisa las credenciales"}), 502

    already_added = {
        b.get("ecoflow_sn") for b in cfg["batteries"]
        if b.get("source") == "ecoflow" and b.get("ecoflow_mode") in ("cloud", "hybrid")
    }
    result = []
    for d in devices:
        sn = d.get("sn")
        main_sn = ecoflow_cloud.get_main_sn(access_key, secret_key, sn) or sn
        result.append({
            "sn": sn,
            "main_sn": main_sn,
            "name": d.get("deviceName") or sn,
            "online": bool(d.get("online")),
            "already_added": sn in already_added,
        })
    return jsonify({"devices": result, "count": len(result)})


@app.post("/api/ecoflow/discover_ble")
def api_ecoflow_discover_ble():
    """
    Boton "Buscar baterías EcoFlow" (modo Bluetooth/Híbrido) — pide al
    puente BLE generico instalado en HA (neoalarrode/Battery-Orchestrator-BLE-Bridge,
    servicio `battery_orchestrator_ble_bridge.discover` con brand="ecoflow")
    los dispositivos vistos ahora mismo por Bluetooth, incluido a traves de
    un ESPHome BT Proxy. Igual que el de Cloud, solo lista — no conecta ni
    da de alta nada todavia.
    """
    cfg = config_store.load_config()
    devices = ecoflow_ble.discover()
    if devices is None:
        return jsonify({
            "error": "No se pudo hablar con el puente BLE — ¿está instalado "
                     "\"Battery Orchestrator - Puente BLE\" en Home Assistant?",
        }), 502

    already_added = {
        b.get("ecoflow_ble_address") for b in cfg["batteries"]
        if b.get("source") == "ecoflow" and b.get("ecoflow_mode") in ("bluetooth", "hybrid")
    }
    result = [
        {
            "address": d.get("address"),
            "sn": d.get("sn"),
            "name": d.get("name") or d.get("sn"),
            "already_added": d.get("address") in already_added,
        }
        for d in devices
    ]
    return jsonify({"devices": result, "count": len(result)})


@app.post("/api/ecoflow/discover")
def api_ecoflow_discover():
    """
    Descubrimiento UNIFICADO — sustituye a tener que buscar por separado
    en dos listas (Cloud y Bluetooth) y enlazar a mano cuál es cuál: se
    consultan las fuentes que hagan falta según el modo y se juntan en
    una sola lista por SN (el número de serie identifica al mismo
    dispositivo físico se vea por donde se vea, y el descubrimiento BLE
    también lo devuelve — no hace falta nada más para emparejar). Cada
    fila trae lo que se haya encontrado de cada lado: puede que solo
    Cloud, solo Bluetooth, o los dos.

    En modo Híbrido, un dispositivo que solo aparece por Cloud (`ble_pending`)
    se puede añadir igual, sin dirección Bluetooth todavía — el ciclo de
    fondo (`_reconcile_ecoflow_ble_addresses`) sigue buscándolo por su
    cuenta y la vincula sola en cuanto el dispositivo se anuncie por BLE.
    """
    body = request.get_json(silent=True) or {}
    mode = body.get("mode") or "hybrid"
    needs_cloud = mode in ("cloud", "hybrid")
    needs_ble = mode in ("bluetooth", "hybrid")

    cfg = config_store.load_config()
    cloud_by_sn, ble_by_sn, errors = {}, {}, []

    if needs_cloud:
        access_key = cfg.get("ecoflow_access_key")
        secret_key = cfg.get("ecoflow_secret_key")
        if not access_key or not secret_key:
            errors.append("Faltan las credenciales de EcoFlow (Access Key / Secret Key)")
        else:
            try:
                for d in ecoflow_cloud.list_devices(access_key, secret_key):
                    sn = d.get("sn")
                    if not sn:
                        continue
                    main_sn = ecoflow_cloud.get_main_sn(access_key, secret_key, sn) or sn
                    cloud_by_sn[sn] = {
                        "sn": sn, "main_sn": main_sn,
                        "name": d.get("deviceName") or sn,
                        "online": bool(d.get("online")),
                    }
            except (ecoflow_cloud.EcoFlowError, requests.RequestException) as e:
                log.warning(f"Fallo al buscar dispositivos EcoFlow (Cloud): {e}")
                errors.append("No se pudo consultar la API de EcoFlow (Cloud), revisa las credenciales")

    if needs_ble:
        devices = ecoflow_ble.discover()
        if devices is None:
            errors.append("No se pudo hablar con el puente BLE — ¿está instalado "
                           "\"Battery Orchestrator - Puente BLE\" en Home Assistant?")
        else:
            for d in devices:
                sn = d.get("sn")
                if not sn:
                    continue
                ble_by_sn[sn] = {"address": d.get("address"), "name": d.get("name") or sn}

    # Si TODAS las fuentes necesarias han fallado (no solo "no hay nada
    # que ver ahora mismo"), es un error de verdad, no una lista vacia.
    if needs_cloud and not cloud_by_sn and not needs_ble and errors:
        return jsonify({"error": errors[0]}), 502
    if needs_ble and not ble_by_sn and not needs_cloud and errors:
        return jsonify({"error": errors[0]}), 502
    if needs_cloud and needs_ble and not cloud_by_sn and not ble_by_sn and len(errors) == 2:
        return jsonify({"error": " / ".join(errors)}), 502

    already_sn = {
        b.get("ecoflow_sn") or b.get("ecoflow_main_sn") for b in cfg["batteries"]
        if b.get("source") == "ecoflow"
    }
    already_address = {
        b.get("ecoflow_ble_address") for b in cfg["batteries"]
        if b.get("source") == "ecoflow"
    }

    result = []
    for sn in set(cloud_by_sn) | set(ble_by_sn):
        c, b = cloud_by_sn.get(sn), ble_by_sn.get(sn)
        address = b.get("address") if b else None
        result.append({
            "sn": sn,
            "main_sn": (c.get("main_sn") if c else None) or sn,
            "name": (c.get("name") if c else None) or (b.get("name") if b else None) or sn,
            "online": c.get("online") if c else None,
            "cloud_found": c is not None,
            "ble_found": b is not None,
            "address": address,
            "ble_pending": needs_ble and needs_cloud and c is not None and b is None,
            "already_added": (sn in already_sn) or (address is not None and address in already_address),
        })
    result.sort(key=lambda d: d["name"] or "")
    return jsonify({
        "devices": result, "count": len(result),
        "warnings": errors if (cloud_by_sn or ble_by_sn) else [],
    })


@app.post("/api/ecoflow/specs")
def api_ecoflow_specs():
    """
    Boton "Autorrellenar desde la batería" en "+ Añadir batería" (modo
    Bluetooth/Híbrido) — capacidad real y límites de potencia de
    carga/descarga que la propia batería reporta, para no tener que
    teclearlos a mano mirando la etiqueta o la app oficial. Solo
    disponible por Bluetooth: la API Cloud no trae un campo de capacidad
    directo en Wh (solo una capacidad de diseño en mAh sin la tensión de
    referencia para convertirla con garantías, así que aquí no se
    inventa la conversión) — si la batería es Cloud-only, el usuario
    sigue rellenando estos campos a mano, como hasta ahora.
    """
    body = request.get_json(silent=True) or {}
    address = body.get("address")
    cfg = config_store.load_config()
    user_id = cfg.get("ecoflow_user_id")
    if not (address and user_id):
        return jsonify({"error": "Falta la dirección Bluetooth o el userId de la cuenta EcoFlow"}), 400

    # fresh=True: boton pulsado a proposito por el usuario, una vez -- a
    # diferencia del camino de lectura normal (planificacion, /api/live),
    # aqui SI tiene sentido esperar a una conexion BLE real si hace falta.
    state = ecoflow_ble.get_state(address, user_id, fresh=True)
    if not state:
        return jsonify({"error": "No se pudo hablar con el puente BLE o con la batería"}), 502

    def _num(key):
        v = state.get(key)
        try:
            return round(float(v)) if v is not None else None
        except (TypeError, ValueError):
            return None

    return jsonify({
        "capacity_wh": _num("battery_full_energy_wh"),
        "max_charge_w": _num("max_ac_in_power"),
        "max_discharge_w": _num("max_ac_out_power"),
    })


@app.post("/api/ecoflow/pv_channels")
def api_ecoflow_pv_channels():
    """
    Boton "+ Añadir panel EcoFlow" en Configuración → Solar: dado el id
    de una bateria EcoFlow ya dada de alta (Bluetooth/Híbrido), pregunta
    al puente que puertos MPPT tiene ESE modelo concreto y con que
    potencia esta cada uno ahora mismo — para que el usuario elija cual
    (o cuales) vincular como panel/array, sin tener que saber de antemano
    cuantos puertos trae su modelo.
    """
    body = request.get_json(silent=True) or {}
    battery_id = body.get("battery_id")
    cfg = config_store.load_config()
    b = next((x for x in cfg["batteries"] if x["id"] == battery_id), None)
    if not b or b.get("source") != "ecoflow":
        return jsonify({"error": "Esa batería no es EcoFlow"}), 400
    ecoflow_mode = b.get("ecoflow_mode")

    # BLE: sabe de antemano, por la clase del modelo, que puertos existen
    # de verdad (aunque no hayan reportado nada todavia) -- "supported".
    ble_channels: dict[str, dict] = {}
    ble_error = None
    if ecoflow_mode in ("bluetooth", "hybrid"):
        address, user_id = b.get("ecoflow_ble_address"), cfg.get("ecoflow_user_id")
        if address and user_id:
            state = ecoflow_ble.get_state(address, user_id, fresh=True)  # boton pulsado a proposito
            if state:
                ble_channels = {
                    ch: info for ch, info in (state.get("pv_channels") or {}).items()
                    if info.get("supported")
                }
            else:
                ble_error = "No se pudo hablar con el puente BLE o con la batería"

    # Cloud (MQTT): solo se sabe que un puerto existe cuando YA ha
    # reportado un valor -- no distingue "no soportado" de "sin dato
    # todavia", asi que solo aporta lo que BLE no haya encontrado.
    cloud_channels: dict[str, float] = {}
    cloud_error = None
    if ecoflow_mode in ("cloud", "hybrid"):
        access_key, secret_key, sn = cfg.get("ecoflow_access_key"), cfg.get("ecoflow_secret_key"), b.get("ecoflow_sn")
        if access_key and secret_key and sn:
            client = ecoflow_cloud.get_client(access_key, secret_key)
            state = client.get_live_state(sn, required_fields=tuple(ecoflow_cloud.PV_CHANNEL_QUOTA_FIELDS.values())) if client else None
            if state:
                cloud_channels = ecoflow_cloud.pv_channels_from_state(state)
            else:
                cloud_error = "No se pudo consultar la API de EcoFlow (Cloud)"

    if not ble_channels and not cloud_channels and (ble_error or cloud_error):
        return jsonify({"error": ble_error or cloud_error}), 502

    already_linked = {
        (a.get("ecoflow_battery_id"), str(ch))
        for a in cfg["pv_arrays"] if a.get("ecoflow_battery_id")
        for ch in (a.get("ecoflow_pv_channels") or [])
    }
    all_ch = sorted(set(ble_channels) | set(cloud_channels))
    channels = []
    for ch in all_ch:
        power_w = ble_channels.get(ch, {}).get("power_w")
        if power_w is None:
            power_w = cloud_channels.get(ch)
        channels.append({
            "channel": ch,
            "power_w": power_w,
            "already_added": (battery_id, ch) in already_linked,
        })
    return jsonify({"battery_name": b.get("name"), "channels": channels, "count": len(channels)})


@app.post("/api/ecoflow/resolve_user_id")
def api_ecoflow_resolve_user_id():
    """
    Resuelve el userId de la cuenta EcoFlow a partir de email/contraseña —
    mismo flujo que la app oficial de EcoFlow (ver ecoflow_login.py). La
    contraseña llega en esta petición y NUNCA se guarda: se usa solo para
    esta llamada y se descarta; lo único que se persiste en config.json es
    el userId ya resuelto (un identificador, no un secreto) — igual que
    ya se guardaba si se pegaba a mano.
    """
    body = request.get_json(force=True) or {}
    email = (body.get("email") or "").strip()
    password = body.get("password") or ""
    if not email or not password:
        return jsonify({"error": "Faltan el email o la contraseña"}), 400
    try:
        user_id = ecoflow_login.resolve_user_id(email, password)
    except ecoflow_login.EcoFlowLoginError as e:
        return jsonify({"error": str(e)}), 400

    _update_config(lambda fresh: fresh.__setitem__("ecoflow_user_id", user_id))
    return jsonify({"user_id": user_id})


@app.get("/")
def index():
    # Toda la app es este unico HTML (JS/CSS inline, sin bundle aparte) —
    # si el navegador (o el webview de la app movil de HA) lo cachea, una
    # actualizacion del add-on puede quedar invisible para el usuario
    # aunque el backend ya este en la version nueva. Se fuerza a pedirlo
    # fresco siempre.
    resp = send_from_directory("templates", "index.html")
    resp.headers["Cache-Control"] = "no-store, must-revalidate"
    return resp


@app.get("/<path:path>")
def static_files(path):
    return send_from_directory("static", path)


SERVER_START_ATTEMPTS = 20


def _retry_name_lookup(start):
    """Arranca un servidor web reintentando el fallo de resolucion de nombre.
    Al abrir el puerto, `http.server` pide el nombre de la maquina
    (`socket.getfqdn`), y en la imagen del add-on (Alpine/musl) esa consulta
    devuelve a ratos bytes sueltos -> UnicodeDecodeError y el servidor no
    llegaba a arrancar (12-nov: el puerto de acceso completo se quedo sin abrir
    en dos arranques seguidos; medido dentro del add-on, falla 2 de cada 3
    veces y a la siguiente va bien)."""
    for attempt in range(1, SERVER_START_ATTEMPTS + 1):
        try:
            return start()
        except UnicodeDecodeError:
            if attempt == SERVER_START_ATTEMPTS:
                raise
            time.sleep(0.2)


def _run_wallpanel_server():
    try:
        server = _retry_name_lookup(lambda: make_server("0.0.0.0", WALLPANEL_PORT, app, threaded=True))
        log.info(f"Panel de solo lectura (wallpanel) escuchando en el puerto {WALLPANEL_PORT}")
        server.serve_forever()
    except OSError as e:
        log.warning(f"No se pudo abrir el puerto wallpanel ({WALLPANEL_PORT}): {e}")


def _run_full_access_server():
    try:
        server = _retry_name_lookup(lambda: make_server("0.0.0.0", FULL_ACCESS_PORT, app, threaded=True))
        log.info(f"Puerto de acceso completo escuchando en el puerto {FULL_ACCESS_PORT}")
        server.serve_forever()
    except OSError as e:
        log.warning(f"No se pudo abrir el puerto de acceso completo ({FULL_ACCESS_PORT}): {e}")


def _load_follow_test_ids(cfg: dict) -> set[str]:
    """Baterias en PRUEBA de seguimiento (general.load_follow_test = {"battery_id",
    "until": epoch}): siguen a la casa aunque el plan no este descargando, hasta
    que caduca la prueba."""
    test = (cfg.get("general") or {}).get("load_follow_test") or {}
    ids = set(test.get("battery_ids") or []) | ({test["battery_id"]} if test.get("battery_id") else set())
    if not ids or float(test.get("until") or 0) <= time.time():
        return set()
    # Todas las unidades de esos grupos: las tareas de un grupo son compartidas,
    # y el ciclo no puede mandar carga a una mientras la prueba descarga el grupo.
    batteries = cfg.get("batteries") or []
    groups = {b.get("ecoflow_main_sn") or b["id"] for b in batteries if b["id"] in ids}
    return {b["id"] for b in batteries if (b.get("ecoflow_main_sn") or b["id"]) in groups}


# Ultimo modo de medida visto por Bluetooth en cada EcoFlow ({battery_id: modo}).
# Se guarda en disco: el modo solo llega por BLE, y una bateria que no se ve
# (reinicio incluido) tiene que seguir constando como semiautomatica.
ECOFLOW_MODES_PATH = os.environ.get("ECOFLOW_MODES_PATH", "/data/ecoflow_modes.json")


def _note_ecoflow_mode(battery_id: str, mode: str | None) -> None:
    if not mode:
        return
    modes = json_store.load(ECOFLOW_MODES_PATH) or {}
    if modes.get(battery_id) != mode:
        json_store.save(ECOFLOW_MODES_PATH, {**modes, battery_id: mode})


def _semi_hold_ids(cfg: dict) -> set[str]:
    """EcoFlow en semiautomatico (ultimo modo visto) que el seguimiento de carga
    no controla ahora: el plan no les puede activar la descarga (ver
    `battery_exec.execute`, rama "semi_hold")."""
    modes = json_store.load(ECOFLOW_MODES_PATH) or {}
    follower = globals().get("_load_follower")
    followed = set(follower._followed) if follower is not None else set()
    batteries = cfg.get("batteries") or []
    id_by_sn = {b.get("ecoflow_sn"): b["id"] for b in batteries if b.get("ecoflow_sn")}
    out = set()
    for b in batteries:
        if b.get("source") != "ecoflow" or modes.get(b["id"]) != "semi_automated":
            continue
        # El seguidor es el grupo, con el id de su unidad principal.
        main_id = id_by_sn.get(b.get("ecoflow_main_sn")) or b["id"]
        if main_id not in followed:
            out.add(b["id"])
    return out


def _outlet_bypass_ids(cfg: dict) -> set[str]:
    """EcoFlow con algo enchufado a sus salidas (han medido consumo alguna vez): fuera de
    punta y sin nada que hacer, sus enchufes van de la red (ver `battery_exec.execute`)."""
    used = {k.rsplit("_", 1)[0] for k in (json_store.load(outlet_energy_store.OUTLET_ENERGY_PATH) or {})}
    return {b["id"] for b in cfg.get("batteries") or [] if b.get("source") == "ecoflow" and b["id"] in used}


def _hours_until_valle(now: datetime | None = None) -> float:
    """Horas hasta que empiece el proximo tramo valle segun el plan (0 si ya es
    valle o no hay plan)."""
    now = now or datetime.now()
    with _state_lock:
        plan = list(_last_status.get("plan") or [])
    for p in plan:
        try:
            start = datetime.fromisoformat(p["dt"])
        except (KeyError, TypeError, ValueError):
            continue
        if start + timedelta(hours=1) <= now:
            continue                                   # hora ya pasada
        if p.get("tier") == "valle":
            return max(0.0, (start - now).total_seconds() / 3600)
    return 0.0


LOAD_FOLLOW_READING_MAX_AGE_SECONDS = 10


def _load_follow_context() -> dict:
    """Lo que necesita el seguimiento de carga (load_follower.py) en cada
    lectura del contador: modo, baterias en semiautomatico con su SOC (de la
    cache BLE, sin conectar), permiso del planificador y potencia contratada."""
    cfg = config_store.load_config()
    general = cfg.get("general") or {}
    user_id = cfg.get("ecoflow_user_id")
    # Un seguidor por GRUPO en semiautomatico, no por unidad: la carga base, la
    # tarea de descarga y el tope (1200 W) son del grupo entero. Se manda a su
    # unidad principal; la energia disponible es la suma de sus unidades. Una
    # bateria sola en su grupo es un grupo de una.
    hours_to_valle = _hours_until_valle()
    groups: dict[str, dict] = {}
    for b in cfg.get("batteries") or []:
        if b.get("source") != "ecoflow" or not b.get("ecoflow_ble_address") or not user_id:
            continue
        state = ecoflow_ble.get_state(b["ecoflow_ble_address"], user_id) or {}
        soc = state.get("battery_level_main")
        _note_ecoflow_mode(b["id"], state.get("energy_monitoring_mode"))
        if state.get("energy_monitoring_mode") != "semi_automated" or soc is None:
            continue
        key = b.get("ecoflow_main_sn") or b["id"]
        g = groups.setdefault(key, {"units": [], "soc_wh": 0.0, "cap_wh": 0.0, "available_wh": 0.0,
                                    "main": None, "out_max": None, "headroom_wh": 0.0, "in_max": None})
        capacity = float(b.get("capacity_wh") or 0)
        g["units"].append(b)
        g["headroom_wh"] += max(0.0, (float(b.get("max_soc_pct", 100)) - float(soc)) / 100 * capacity)
        # Sin reserva para sus propios enchufes (6-nov, decision del usuario): toda
        # su energia esta disponible; lo que gastan sus enchufes solo cuenta para
        # el ORDEN de entrada (ver load_follower._priority, `outlet_drain_wh`).
        g["available_wh"] += max(0.0, (float(soc) - float(b.get("min_soc_pct", 10))) / 100 * capacity)
        g["outlet_drain_wh"] = g.get("outlet_drain_wh", 0.0) + \
            (_ecoflow_outlet_w(state, _ECOFLOW_OUTLET_FIELDS_BLE) or 0.0) * hours_to_valle
        g["soc_wh"] += float(soc) / 100 * capacity
        g["cap_wh"] += capacity
        if b.get("ecoflow_sn") and b.get("ecoflow_sn") == key:
            g["main"] = b
            g["out_max"] = state.get("max_ac_out_power")
            g["in_max"] = state.get("max_ac_in_power")
    followers = []
    own_charging_w = 0.0     # lo que cargan ahora los propios seguidores (del grupo)
    for key, g in groups.items():
        main = g["main"] or g["units"][0]
        declared = [float(u.get("max_discharge_w", 1200)) for u in g["units"]]
        cap = float(g["out_max"]) if g["out_max"] else max(declared)
        own_state = ecoflow_ble.get_state(main["ecoflow_ble_address"], user_id) or {}
        # Si su ultima lectura fallo, lo guardado ya no se da por bueno: 28-dic,
        # simulado, la bateria que se quedo muda cargando descontaba 375 W durante
        # 3 minutos y las demas cubrian de menos lo que pasaba del contratado. No por
        # antiguedad: se leen en serie y una muda retrasa hasta 40 s a las sanas.
        if not ecoflow_ble.last_read_failed(main["ecoflow_ble_address"]):
            own_charging_w += max(0.0, float(own_state.get("battery_power") or 0))
        charge_declared = sum(float(u.get("max_charge_w", 1200)) for u in g["units"])
        max_charge = min(float(g["in_max"]), charge_declared) if g["in_max"] else charge_declared
        # Una lectura de hace rato no dice si entrega: 28-dic (simulado), la que no se dejaba
        # leer pero obedecia se apartaba 10 min por "no entregar nada". Sin dato, no se juzga.
        fresh = ecoflow_ble.state_age(main["ecoflow_ble_address"]) <= LOAD_FOLLOW_READING_MAX_AGE_SECONDS
        grid_w = own_state.get("grid_power") if fresh else None
        _eff_ident = main.get("ecoflow_sn") or main.get("ecoflow_ble_address")
        _rt = efficiency_store.roundtrip(f"ecoflow:{_eff_ident}") if _eff_ident else None
        followers.append({"id": main["id"], "max_w": min(cap, sum(declared)), "available_wh": g["available_wh"],
                          "outlet_drain_wh": g.get("outlet_drain_wh", 0.0),
                          "roundtrip": _rt if _rt is not None else efficiency_store.DEFAULT_ROUNDTRIP,
                          "headroom_wh": g["headroom_wh"], "max_charge_w": max_charge,
                          "grid_w": float(grid_w) if grid_w is not None else None,
                          "outlets_w": _ecoflow_outlet_w(own_state, _ECOFLOW_OUTLET_FIELDS_BLE) or 0.0,
                          "soc": 100 * g["soc_wh"] / g["cap_wh"] if g["cap_wh"] else 0,
                          "units": [u["id"] for u in g["units"]]})
    testing = _load_follow_test_ids(cfg)
    if testing:
        followers = [f for f in followers if f["id"] in testing]
    # Los GRUPOS con contador propio (smart_meter): siguen al Shelly solos. No
    # se les manda nada, pero cuentan en el reparto como una unidad (su tope y
    # su energia) y lo que entregan o cargan es parte de lo que ve el Shelly.
    other_charging_w = 0.0
    others: dict[str, dict] = {}
    follower_ids = {u for f in followers for u in f.get("units", [f["id"]])}
    for b in cfg.get("batteries") or []:
        if b["id"] in follower_ids or b.get("source") != "ecoflow" or not b.get("ecoflow_ble_address") or not user_id:
            continue
        state = ecoflow_ble.get_state(b["ecoflow_ble_address"], user_id) or {}
        if not state:
            continue
        group = b.get("ecoflow_main_sn") or b["id"]
        g = others.setdefault(group, {"id": f"grupo:{group}", "max_w": 0.0, "available_wh": 0.0, "soc_wh": 0.0,
                                      "cap_wh": 0.0, "output_w": None})
        soc = state.get("battery_level_main")
        capacity = float(b.get("capacity_wh") or 0)
        if soc is not None:
            g["available_wh"] += max(0.0, (float(soc) - float(b.get("min_soc_pct", 10))) / 100 * capacity)
            g["soc_wh"] += float(soc) / 100 * capacity
            g["cap_wh"] += capacity
        # Tope del grupo: el que informa su principal (ver effective_max_discharge_w).
        out_max = state.get("max_ac_out_power")
        if b.get("ecoflow_sn") == group and out_max:
            g["max_w"] = float(out_max)
        else:
            g["max_w"] = max(g["max_w"], float(b.get("max_discharge_w", 1200)))
        # Entregado a la casa: el puerto de red de CADA unidad (grid_power > 0),
        # no la potencia de bateria del grupo -- esa incluye lo que sale por los
        # enchufes, que el Shelly no ve. Lo que cargan: la bateria del grupo.
        if state.get("grid_power") is not None:
            g["output_w"] = (g["output_w"] or 0.0) + max(0.0, float(state["grid_power"]))
        if state.get("battery_power") is not None and not g.get("_charging_counted"):
            g["_charging_counted"] = True
            other_charging_w += max(0.0, float(state["battery_power"]))
    others_list = []
    for g in others.values():
        g["soc"] = 100 * g["soc_wh"] / g["cap_wh"] if g["cap_wh"] else 0
        if testing and ((cfg.get("general") or {}).get("load_follow_test") or {}).get("hold_others"):
            g["available_wh"] = 0.0                      # en reposo durante la prueba
        others_list.append(g)
    with _state_lock:
        action = (_last_status.get("distribution") or {}).get("action")
    mode = general.get("load_follow_mode") or "off"
    return {
        "mode": "on" if testing else mode,
        "trace": bool(general.get("load_follow_trace")),
        "other_charging_w": other_charging_w,
        "own_charging_w": own_charging_w,
        "others": others_list,
        "meter_host": general.get("load_follow_meter_host"),
        "meter_read": _shelly_meter_reader(general.get("load_follow_meter_host")),
        "margin_w": general.get("load_follow_margin_w"),
        "deadband_w": general.get("load_follow_deadband_w"),
        "contracted_w": general.get("contracted_power_w"),
        "discharge_allowed": bool(testing) or action == "discharge",
        "solar_charge": general.get("load_follow_solar_charge", True) is not False,
        "grid_charge_now": _charge_source_now == "grid",
        "followers": followers,
        "batteries_cfg": cfg.get("batteries") or [],
    }


# Origen de la carga planificada esta hora ("grid"/"solar"/None): con carga de
# red planificada el seguimiento no toca el limite de carga (lo fija el plan).
_charge_source_now: str | None = None
# Presupuesto de energia del ultimo ciclo (energy_budget.py): va en la señal que
# lee Climate, que se publica antes de rehacer el plan.
_energy_budget: dict = {"severity": 0.0, "level": "sin datos", "until": None, "discharging": None, "uncovered": {}}

_load_follow_prepared: set[str] = set()
# Cuando se preparo cada equipo: la comprobacion periodica (cache BLE, hasta 10 s
# de antiguedad) no lo vuelve a preparar justo despues -- la cache aun muestra
# las tareas de antes y lo preparaba dos veces.
_load_follow_prepared_at: dict[str, float] = {}
LOAD_FOLLOW_ENSURE_GRACE_SECONDS = 15


def _load_follow_group_ids(cfg: dict, b: dict) -> list[str]:
    """Las unidades del grupo de esta bateria (comparten tareas y limite)."""
    group = b.get("ecoflow_main_sn") or b["id"]
    return [u["id"] for u in cfg.get("batteries") or [] if (u.get("ecoflow_main_sn") or u["id"]) == group]


def _load_follow_covering_ids(cfg: dict) -> set[str]:
    """Baterias (con todo su grupo) a las que el seguimiento pide potencia ahora."""
    follower = globals().get("_load_follower")
    current = dict(follower._current) if follower is not None else {}
    out: set[str] = set()
    for b in cfg.get("batteries") or []:
        if current.get(b["id"], 0.0) > 0:
            out.update(_load_follow_group_ids(cfg, b))
    return out


def _load_follow_muted_ids(cfg: dict) -> set[str]:
    """Las cortadas por no aceptar ordenes (con su grupo), mientras sigan asi, y las
    que tampoco las aceptan y tienen la descarga cerrada: abrirsela por la nube les
    haria entregar la carga base vieja que tengan puesta, sin poder bajarsela."""
    follower = globals().get("_load_follower")
    cut = set(follower.cut_ids()) | (set(follower.mute_ids()) - _load_follow_prepared) if follower is not None else set()
    return {uid for b in cfg.get("batteries") or [] if b["id"] in cut for uid in _load_follow_group_ids(cfg, b)}


def _load_follow_forget_prepared(cfg: dict, entries: list[dict]) -> None:
    """Las que el plan ha dejado sin poder descargar (limite a 0 W o cargando) ya
    no estan preparadas. BUG REAL (22-dic 15:48): seguian contando como tales, se
    les mandaba solo la carga base y con el limite a 0 W no entregaban nada, y
    las comprobaciones no miraban el limite."""
    by_id = {b["id"]: b for b in cfg.get("batteries") or []}
    for e in entries:
        # Y si la lleva el plan ya no esta cargando con excedente por cuenta del seguimiento.
        _load_follow_charging.discard(e["id"])
        signature = (battery_exec._last_command.get(e["id"]) or {}).get("signature") or ("",)
        if signature[0] not in ("", "charge", "charge_hold"):
            follower = globals().get("_load_follower")
            if follower is not None:
                follower.charge_stopped(e["id"])
        if signature[0] not in ("discharge", "discharge_group") and e["id"] in by_id:
            for uid in _load_follow_group_ids(cfg, by_id[e["id"]]):
                _load_follow_prepared.discard(uid)


def _load_follow_send(b: dict, watts: float) -> bool:
    """Carga base de una bateria que sigue a la casa. La primera vez se le
    prepara: carga desactivada y tarea de descarga activa a su limite (sin
    tarea de descarga la carga base no se entrega -- medido el 1-nov)."""
    cfg = config_store.load_config()
    address, user_id = b["ecoflow_ble_address"], cfg.get("ecoflow_user_id")
    try:
        if watts > 0 and b["id"] not in _load_follow_prepared:
            # La carga base ANTES de activar la descarga: con la tarea activa el
            # equipo entrega al momento la base que ya tuviera (1200 W de fabrica
            # en un grupo nuevo, o la de una liberacion que no se confirmo).
            if not ecoflow_ble.set_base_load(address, user_id, watts):
                return False
            return _load_follow_prepare(b)
        return ecoflow_ble.set_base_load(address, user_id, watts)
    except Exception:
        log.exception(f"[{b.get('name')}] fallo mandando carga base {watts:.0f} W")
        return False


def _load_follow_prepare(b: dict) -> bool:
    """Carga desactivada y tarea de descarga activa a su limite."""
    cfg = config_store.load_config()
    address, user_id = b["ecoflow_ble_address"], cfg.get("ecoflow_user_id")
    ok_off = ecoflow_ble.set_charging_task(address, user_id, enable=False)
    ok_on = ecoflow_ble.set_discharging_task(address, user_id, enable=True,
                                              power_limit_w=float(b.get("max_discharge_w", 1200)))
    if not (ok_off and ok_on):
        log.warning(f"[{b.get('name')}] seguimiento: no se pudo preparar (carga off {ok_off}, descarga on {ok_on})")
        return False
    _load_follow_prepared.add(b["id"])
    _load_follow_prepared_at[b["id"]] = time.time()
    # Sus tareas ya no son las de la ultima orden del plan: que no la omita por repetida.
    for uid in _load_follow_group_ids(cfg, b):
        signature = (battery_exec._last_command.get(uid) or {}).get("signature") or ("",)
        if signature[0] not in ("discharge", "discharge_group"):
            battery_exec._last_command.pop(uid, None)
    log.info(f"[{b.get('name')}] seguimiento: carga desactivada y descarga activada")
    return True


def _load_follow_limit_zero(state: dict) -> bool:
    """El equipo tiene el limite de descarga a cero: con el no entrega nada."""
    limit = state.get("discharging_power_limit")
    return limit is not None and float(limit) < 10


def _load_follow_ensure(b: dict) -> None:
    """Un equipo que tiene que descargar con la carga activada o sin la tarea de
    descarga (segun la cache BLE): se vuelve a preparar."""
    if b["id"] in _load_follow_prepared and \
            time.time() - _load_follow_prepared_at.get(b["id"], 0.0) < LOAD_FOLLOW_ENSURE_GRACE_SECONDS:
        return
    cfg = config_store.load_config()
    if b["id"] not in _load_follow_prepared:
        try:                            # el plan le ha puesto el limite a 0 W mientras entregaba
            _load_follow_prepare(b)
        except Exception:
            log.exception(f"[{b.get('name')}] fallo rehaciendo sus tareas")
        return
    state = ecoflow_ble.get_state(b["ecoflow_ble_address"], cfg.get("ecoflow_user_id")) or {}
    if state.get("charging_task_enabled") is False and state.get("discharging_task_enabled") is True \
            and not _load_follow_limit_zero(state):
        return
    if not state:
        return
    log.warning(f"[{b.get('name')}] seguimiento: tareas cambiadas por fuera (carga {state.get('charging_task_enabled')}, "
                f"descarga {state.get('discharging_task_enabled')}, limite {state.get('discharging_power_limit')} W) "
                "-- se vuelven a preparar")
    try:
        _load_follow_prepare(b)
    except Exception:
        log.exception(f"[{b.get('name')}] fallo rehaciendo sus tareas")


def _load_follow_verify(b: dict, watts: float, check_base: bool = True) -> bool | None:
    """Comprueba en el equipo (lectura nueva) que la ultima orden se aplico: su
    carga base y, si tiene que entregar, carga desactivada y descarga activa.
    Si no, se rehacen las tareas y se reenvia la carga base."""
    cfg = config_store.load_config()
    address, user_id = b["ecoflow_ble_address"], cfg.get("ecoflow_user_id")
    state = ecoflow_ble.get_state(address, user_id, fresh=True) or {}
    if not state:
        return None                     # sin lectura no se concluye nada: se volvera a mirar
    base_ok = not check_base or (state.get("base_load_power") is not None
                                 and abs(float(state["base_load_power"]) - watts) <= 1)
    tasks_ok = watts <= 0 or (state.get("charging_task_enabled") is False and state.get("discharging_task_enabled") is True
                              and not _load_follow_limit_zero(state))
    if base_ok and tasks_ok:
        return True
    log.warning(f"[{b.get('name')}] seguimiento: la orden de {watts:.0f} W no se aplico (carga base "
                f"{state.get('base_load_power')}, carga {state.get('charging_task_enabled')}, descarga "
                f"{state.get('discharging_task_enabled')}) -- se rehace")
    try:
        if not tasks_ok:
            _load_follow_prepare(b)
        ecoflow_ble.set_base_load(address, user_id, watts)
    except Exception:
        log.exception(f"[{b.get('name')}] fallo rehaciendo la orden")
    return False


def _load_follow_forget_command(cfg: dict, b: dict) -> None:
    """Que el plan reenvie su proxima orden a este grupo aunque sea la misma de antes."""
    for uid in _load_follow_group_ids(cfg, b):
        battery_exec._last_command.pop(uid, None)


def _load_follow_charge(b: dict, watts: float) -> bool:
    """Limite de carga de una bateria que absorbe excedente (placas en alterna).
    Al empezar: carga base a 0, descarga desactivada y carga activada hasta su
    SOC maximo; despues solo se ajusta el limite. 0 = dejar de cargar."""
    cfg = config_store.load_config()
    address, user_id = b["ecoflow_ble_address"], cfg.get("ecoflow_user_id")
    try:
        if watts <= 0:
            _load_follow_charging.discard(b["id"])
            ok = ecoflow_ble.set_charging_task(address, user_id, enable=False)
            # Vuelve al plan: que le reenvie su orden aunque sea "la misma de antes".
            _load_follow_forget_command(cfg, b)
            return ok
        if b["id"] not in _load_follow_charging:
            # Sus tareas dejan de ser las de la ultima orden del plan: si luego esto falla y
            # tiene que pararla el, que no se la salte por repetida.
            _load_follow_forget_command(cfg, b)
            ecoflow_ble.set_base_load(address, user_id, 0)
            if not ecoflow_ble.set_discharging_task(address, user_id, enable=False):
                return False
            _load_follow_prepared.discard(b["id"])   # para descargar luego hay que volver a prepararla
            if not ecoflow_ble.set_charging_task(address, user_id, enable=True, power_limit_w=watts,
                                                 target_soc=float(b.get("max_soc_pct", 100))):
                return False
            _load_follow_charging.add(b["id"])
            log.info(f"[{b.get('name')}] seguimiento: carga con excedente solar activada ({watts:.0f} W)")
            return True
        if ecoflow_ble.set_charging_task(address, user_id, power_limit_w=watts):
            return True
        _load_follow_charging.discard(b["id"])   # no se sabe como quedo: la proxima, encenderla entera
        return False
    except Exception:
        _load_follow_charging.discard(b["id"])
        log.exception(f"[{b.get('name')}] fallo ajustando la carga con excedente a {watts:.0f} W")
        return False


_load_follow_charging: set[str] = set()


def _load_follow_release(b: dict) -> bool:
    """Fin del seguimiento de esta bateria: queda en STANDBY y el siguiente ciclo
    del plan vuelve a mandarla.

    Standby = tarea de carga DESACTIVADA + tarea de descarga ACTIVA a 0 W
    (criterio del usuario, 11-dic; el mismo que ya usa el plan en "sin accion").
    BUG REAL (11-dic): antes ponia la carga base a 0 y DESACTIVABA la descarga:
    sin tarea de descarga la STREAM vuelve a su autoconsumo y seguia entregando
    230-280 W durante "reservado". Y todo iba solo por Bluetooth: con el BLE
    caido (Ultra X) fallaba 5 veces y la bateria se quedaba como estaba. Ahora
    carga y descarga van por los metodos de la bateria, que en modo hibrido caen
    a la nube; la carga base (solo existe por Bluetooth) se pone a 0 si se puede,
    y con el limite de descarga a 0 W no puede entregar nada igualmente."""
    cfg = config_store.load_config()
    try:
        bat = _battery_from_cfg(b, cfg)
        base_ok = False
        ok_off = ok_dis = None
        if ecoflow_ble.order_failed_recently(b["ecoflow_ble_address"]):
            # Bluetooth acaba de no contestar: primero lo que llega por la nube.
            ok_dis = bat.ecoflow_set_discharging_task(enable=True, power_limit_w=0)
            ok_off = bat.ecoflow_set_charging_task(enable=False)
        try:
            base_ok = bat.ecoflow_set_base_load(0)
        except Exception as e:
            log.info(f"[{b.get('name')}] carga base a 0 sin confirmar por Bluetooth ({e}); se sigue por la nube")
        if ok_off is None:
            ok_off = bat.ecoflow_set_charging_task(enable=False)
            ok_dis = bat.ecoflow_set_discharging_task(enable=True, power_limit_w=0)
        if not (ok_off and ok_dis):
            return False
        if not base_ok:
            log.info(f"[{b.get('name')}] en standby por la nube (carga off, descarga a 0 W); "
                     "carga base sin tocar hasta que vuelva el Bluetooth")
        _load_follow_prepared.discard(b["id"])
        _load_follow_charging.discard(b["id"])   # su tarea de carga acaba de quedar apagada
        # Que el siguiente ciclo del plan le reenvie su orden sin esperar al
        # "misma orden ya enviada" (se le cambiaron las tareas por fuera).
        group = b.get("ecoflow_main_sn") or b["id"]
        for u in cfg.get("batteries") or []:
            if (u.get("ecoflow_main_sn") or u["id"]) == group:
                battery_exec._last_command.pop(u["id"], None)
        return True
    except Exception:
        log.exception(f"[{b.get('name')}] fallo devolviendo la bateria al plan")
        return False


def _load_follow_cut(b: dict) -> bool:
    """La bateria no acepta la carga base y sigue entregando mas de lo que gasta la
    casa: limite de descarga a 0 W, que en modo hibrido llega por la nube. Al volver
    el Bluetooth, _load_follow_ensure la prepara de nuevo."""
    if not _battery_from_cfg(b, config_store.load_config()).ecoflow_set_discharging_task(enable=True, power_limit_w=0):
        return False
    _load_follow_prepared.discard(b["id"])
    return True


# Respuesta aprendida de cada bateria (retraso y ritmo): se guarda para no
# empezar de cero en cada reinicio.
FOLLOW_RESPONSE_PATH = os.environ.get("FOLLOW_RESPONSE_PATH", "/data/follow_response.json")
_follow_learner = load_follower.ResponseLearner(
    store=(lambda: json_store.load(FOLLOW_RESPONSE_PATH), lambda d: json_store.save(FOLLOW_RESPONSE_PATH, d)))
_internet_failover = internet_failover.InternetFailover(config_store.load_config, _battery_from_cfg)
_load_follower = load_follower.LoadFollower(_load_follow_context, _load_follow_send, _load_follow_release,
                                            _load_follow_ensure, _load_follow_verify, _load_follow_charge,
                                            learner=_follow_learner, cut=_load_follow_cut)


def start_background_threads() -> None:
    """
    Arranca todos los hilos de fondo de Battery. Extraido a funcion propia
    (antes vivia directo en `if __name__ == "__main__":`) para que el
    nucleo de plugins (ver plugin_loader.py/core_app.py) pueda arrancarlos
    sin duplicar esta lista en dos sitios -- el modo standalone de mas
    abajo (`python3 main.py` directo, sin pasar por el nucleo, util para
    desarrollo local) sigue funcionando exactamente igual, solo que ahora
    llama a esta misma funcion en vez de repetir el codigo.
    """
    def _recover_energy_gap() -> None:
        import energy_recovery

        # Se espera a que el WebSocket este listo: el historico se pide por ahi.
        for _ in range(60):
            if _ha_ws_client.connected:
                break
            time.sleep(1)
        try:
            energy_recovery.run_at_startup(_ha_ws_client, config_store.load_config())
        except Exception:
            log.exception("Fallo reconstruyendo el consumo del reinicio")

    # Lo que paso mientras estabamos parados se LEE del historico de HA, no se
    # estima: ver energy_recovery.py. Va en su propio hilo porque necesita el
    # WebSocket ya conectado, y esperar aqui retrasaria el arranque entero.
    threading.Thread(target=_recover_energy_gap, daemon=True).start()
    threading.Thread(target=background_loop, daemon=True).start()
    threading.Thread(target=_live_sensor_loop, daemon=True).start()
    threading.Thread(target=_load_follower.run, name="load-follower", daemon=True).start()
    threading.Thread(target=_internet_failover.run, name="internet-failover", daemon=True).start()
    # Enlace Bluetooth de las baterias (18-dic): que proxy conecta cada una,
    # con que senal, huecos libres y avisos en el registro. Solo observa.
    import ble_link
    threading.Thread(target=ble_link.run, args=(config_store.load_config,), name="ble-link", daemon=True).start()
    threading.Thread(target=_run_wallpanel_server, daemon=True).start()
    threading.Thread(target=_run_full_access_server, daemon=True).start()
    threading.Thread(target=_reactive_trigger.worker_loop, daemon=True).start()


if __name__ == "__main__":
    start_background_threads()
    _retry_name_lookup(lambda: app.run(host="0.0.0.0", port=8099, threaded=True))

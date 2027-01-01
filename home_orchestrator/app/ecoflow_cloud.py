"""
Cliente para el API Cloud (REST + MQTT) de EcoFlow — sin pasar por Home
Assistant para nada, son llamadas directas a la nube de EcoFlow con las
credenciales (Access Key / Secret Key) que el usuario declara en la propia
configuracion de Battery Orchestrator.

Dos protocolos, cada uno con un papel distinto:

  - REST (`https://api-e.ecoflow.com`, firmado con HMAC-SHA256): para
    descubrir dispositivos y como red de seguridad de lectura si el feed
    MQTT no ha mandado nada todavia. El snapshot que da (`quota/all`) es un
    subconjunto MUY reducido (~15 campos) — nunca incluye el control de
    tareas de carga/descarga.

  - MQTT (`mqtt-e.ecoflow.com:8883`, tls): el feed EN VIVO de verdad, con
    actualizaciones incrementales (cada mensaje trae solo lo que ha
    cambiado, no el estado completo) — y el UNICO camino, documentado o
    no, para leer y escribir las "tareas" de carga/descarga
    (`allTimerTask`/`cfgAllTimerTask`) que es como EcoFlow modela "cargar
    ahora a X vatios" / "descargar ahora a X vatios". Verificado a mano
    contra una cuenta real: el comando de escritura no esta documentado
    por EcoFlow en ningun sitio, pero responde con exito y el propio feed
    refleja el cambio.

Conexion MQTT PERSISTENTE (una sola, reutilizada) a proposito: EcoFlow
limita a 10 client_id distintos por cuenta y dia — reconectar con un
client_id nuevo en cada ciclo lo agotaria en minutos. Se guarda un cliente
por cada par (access_key, secret_key) y se reutiliza mientras el proceso
viva.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import random
import ssl
import threading
import time

import requests

log = logging.getLogger("ecoflow_cloud")

# Endpoint EU explicitamente — la cuenta del usuario es de esta region;
# `api.ecoflow.com` (global) tambien responde pero no es el que hay que usar.
BASE_URL = "https://api-e.ecoflow.com"
TIMEOUT = 15

MQTT_KEEPALIVE = 30
SET_ACK_TIMEOUT_SECONDS = 10
# Cuanto se considera "todavia fresco" un dato de MQTT antes de caer al
# snapshot REST como red de seguridad (ver `get_live_state`).
LIVE_STATE_STALE_SECONDS = 120
# Ese "preguntar activamente" al REST no se repite mas a menudo que esto
# por dispositivo -- arranque en frio o corte largo de MQTT, no cada vez
# que alguien llama a get_live_state (que puede ser cada pocos segundos).
REST_FALLBACK_COOLDOWN_SECONDS = 20
# Espera antes de volver a intentar conectar el MQTT tras un fallo.
START_RETRY_SECONDS = 60


class EcoFlowError(Exception):
    pass


# --------------------------------------------------------------------------
# REST firmado (HMAC-SHA256) — ver developer-eu.ecoflow.com para el detalle
# exacto del formato de firma, que NO es "ordenar todo junto": los
# parametros de la peticion (si los hay) van ordenados alfabeticamente
# aparte, y accessKey/nonce/timestamp se anaden sin reordenar al final.
# --------------------------------------------------------------------------

def _flatten(d, prefix="") -> dict:
    """Aplana un dict/list anidado en claves punto/corchete — hace falta
    para firmar peticiones cuyo cuerpo lleva estructuras anidadas (p.ej. el
    propio `cfgAllTimerTask`), no solo pares plano a plano."""
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else k))
    elif isinstance(d, list):
        for i, v in enumerate(d):
            out.update(_flatten(v, f"{prefix}[{i}]"))
    else:
        out[prefix] = d
    return out


def _signed_headers(access_key: str, secret_key: str, body_params: dict | None = None) -> dict:
    nonce = str(random.randint(100000, 999999))
    timestamp = str(int(time.time() * 1000))
    flat = _flatten(body_params or {})
    qs = "&".join(f"{k}={flat[k]}" for k in sorted(flat.keys()))
    sign_str = qs + ("&" if qs else "") + f"accessKey={access_key}&nonce={nonce}&timestamp={timestamp}"
    signature = hmac.new(secret_key.encode(), sign_str.encode(), hashlib.sha256).hexdigest()
    return {"accessKey": access_key, "nonce": nonce, "timestamp": timestamp, "sign": signature}


def _rest_get(access_key: str, secret_key: str, path: str, params: dict | None = None) -> dict:
    headers = _signed_headers(access_key, secret_key, params)
    r = requests.get(f"{BASE_URL}{path}", headers=headers, params=params or {}, timeout=TIMEOUT)
    r.raise_for_status()
    data = r.json()
    if data.get("code") != "0":
        raise EcoFlowError(f"{path}: {data.get('message')}")
    return data.get("data", {})


def list_devices(access_key: str, secret_key: str) -> list[dict]:
    """Todos los dispositivos EcoFlow visibles con estas credenciales —
    para el "Buscar baterias EcoFlow" en la configuracion (mismo patron que
    ya usa Climate Orchestrator, ver climate_link.py)."""
    data = _rest_get(access_key, secret_key, "/iot-open/sign/device/list")
    return data if isinstance(data, list) else []


def get_main_sn(access_key: str, secret_key: str, sn: str) -> str | None:
    """
    Los sistemas STREAM con varias unidades enlazadas (BKW) comparten UNA
    sola lista de tareas de carga/descarga, y los comandos de control hay
    que mandarlos al dispositivo "principal" del grupo, no a cualquiera —
    esta llamada lo resuelve a partir de CUALQUIER sn del grupo. Para un
    dispositivo suelto (sin grupo), devuelve su propio sn.
    """
    try:
        data = _rest_get(access_key, secret_key, "/iot-open/sign/device/system/main/sn", {"sn": sn})
        return data.get("sn") or sn
    except (EcoFlowError, requests.RequestException):
        return None


def get_quota_all(access_key: str, secret_key: str, sn: str) -> dict | None:
    """
    Snapshot REST puntual — SOLO como red de seguridad si el feed MQTT
    todavia no ha mandado nada (arranque en frio) o lleva demasiado sin
    actualizar. Nunca incluye tareas de carga/descarga ni limites en
    vatios, solo lo que ya viste en `developer-eu.ecoflow.com`.
    """
    try:
        return _rest_get(access_key, secret_key, "/iot-open/sign/device/quota/all", {"sn": sn})
    except (EcoFlowError, requests.RequestException) as e:
        log.warning(f"No se pudo leer quota/all de {sn}: {e}")
        return None


def _get_certification(access_key: str, secret_key: str) -> dict | None:
    try:
        return _rest_get(access_key, secret_key, "/iot-open/sign/certification")
    except (EcoFlowError, requests.RequestException) as e:
        log.warning(f"No se pudieron obtener credenciales MQTT: {e}")
        return None


# --------------------------------------------------------------------------
# Identificacion de la tarea de carga vs. la de descarga dentro de
# `allTimerTask.timeTask[]` — mismo criterio que ya usa `rabits/ha-ef-ble`
# por BLE: la de carga es la que trae `chgTask` con `devTargetSoc` no
# vacio; la de descarga es la que trae `homeNeedPowerLimited` (sin
# `chgTask`). Puede no haber ninguna de las dos si el sistema nunca se
# configuro por "Modo de funcionamiento personalizado" en la app.
# --------------------------------------------------------------------------

def _find_charge_task(all_timer_task: dict) -> dict | None:
    for task in (all_timer_task or {}).get("timeTask", []):
        chg = task.get("chgTask")
        if chg and chg.get("devTargetSoc"):
            return task
    return None


def _find_discharge_task(all_timer_task: dict) -> dict | None:
    for task in (all_timer_task or {}).get("timeTask", []):
        if "homeNeedPowerLimited" in task and not task.get("chgTask"):
            return task
    return None


# Mismos campos que expone la MQTT en vivo para los puertos MPPT --
# corresponden uno a uno con los `pv_power_N` de eflib (protobuf) por
# BLE: `powGetPv`/`powGetPv2`/`powGetPv3`/`powGetPv4`, verificado contra
# una lectura real de una STREAM Ultra X (traia `powGetPv3` y
# `powGetPvSum`). No todos los modelos reportan todos los canales.
PV_CHANNEL_QUOTA_FIELDS = {"1": "powGetPv", "2": "powGetPv2", "3": "powGetPv3", "4": "powGetPv4"}


def pv_channels_from_state(state: dict) -> dict:
    """
    Puertos MPPT a partir del estado en vivo de MQTT -- a diferencia de
    BLE (que sabe de antemano, por la clase del modelo, si un puerto
    existe o no aunque todavia no haya reportado nada), aqui solo se
    puede saber que un puerto existe cuando YA ha mandado un valor -- no
    hay forma de distinguir "este modelo no tiene este puerto" de
    "todavia no ha llegado su primer dato" desde Cloud. Por eso solo se
    devuelven los canales que SI tienen valor; los demas simplemente no
    aparecen (nunca un "no soportado" que en realidad seria "aun sin
    dato").
    """
    channels = {}
    for ch, field in PV_CHANNEL_QUOTA_FIELDS.items():
        val = state.get(field)
        if val is not None:
            try:
                channels[ch] = float(val)
            except (TypeError, ValueError):
                pass
    return channels


# Campos del feed MQTT cuyo cambio dispara una replanificacion inmediata (ver
# `EcoFlowCloudClient._is_relevant_change`). SOC y tareas: cualquier cambio.
# Potencias: solo si se mueven mas que la banda muerta.
_TRIGGER_EXACT_FIELDS = frozenset({"bmsBattSoc", "cmsBattSoc", "soc", "f32ShowSoc", "allTimerTask"})
_TRIGGER_POWER_FIELDS = frozenset({
    "powGetBpCms", "gridConnectionPower", "powGetPvSum",
    "powGetPv", "powGetPv2", "powGetPv3", "powGetPv4",
})
TRIGGER_POWER_DEADBAND_W = 25.0
_UNSET = object()


class EcoFlowCloudClient:
    """
    Una conexion MQTT persistente para una cuenta EcoFlow — mantiene en
    memoria el ultimo estado conocido (merge de actualizaciones
    incrementales) y la ultima `allTimerTask` completa de cada grupo, para
    poder modificar una tarea sin tener que adivinar el resto de campos
    que no se estan tocando (justo el riesgo de "romper la programacion
    real" que hay que evitar).
    """

    def __init__(self, access_key: str, secret_key: str):
        self.access_key = access_key
        self.secret_key = secret_key
        self._lock = threading.Lock()
        self._live_state: dict[str, dict] = {}          # sn -> propiedades mergeadas
        self._live_state_ts: dict[str, float] = {}       # sn -> ultimo mensaje recibido
        # sn -> lo recibido desde que volvio tras un hueco largo, mientras el
        # resto de lo recordado siga siendo de antes del hueco.
        self._since_gap: dict[str, dict] = {}
        self._all_timer_task: dict[str, dict] = {}        # main_sn -> ultima allTimerTask completa
        self._all_timer_task_ts: dict[str, float] = {}
        self._pending_acks: dict[int, threading.Event] = {}
        self._pending_results: dict[int, dict] = {}
        # Las tareas se cambian leyendo la programacion entera del grupo y
        # reenviandola: de una en una por grupo.
        self._task_locks: dict[str, threading.Lock] = {}
        self._subscribed_sns: set[str] = set()
        self._client = None
        self._username = None
        self._started = False
        self._rest_fallback_last_call: dict[str, float] = {}  # sn -> ultima vez que se pregunto por REST
        self._trigger_marks: dict[str, dict] = {}  # sn -> valores que dispararon el ultimo ciclo reactivo
        self._last_start_failure = 0.0  # epoch del ultimo intento de conexion fallido (ver get_client)

    # -- ciclo de vida ----------------------------------------------------

    def start(self) -> bool:
        """Conecta el cliente MQTT una vez. Llamadas posteriores no hacen
        nada si ya esta en marcha (o si sigue intentandolo)."""
        with self._lock:
            if self._started:
                return True
            cert = _get_certification(self.access_key, self.secret_key)
            if not cert:
                return False
            self._username = cert["certificateAccount"]
            password = cert["certificatePassword"]
            url = cert["url"]
            port = int(cert["port"])

            import paho.mqtt.client as mqtt

            # client_id ESTABLE (no aleatorio) — EcoFlow limita a 10
            # client_id distintos por cuenta y dia; un id nuevo en cada
            # reinicio del addon lo agotaria enseguida.
            client_id = f"BatteryOrchestrator-{self._username}"
            client = mqtt.Client(
                client_id=client_id, protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            )
            client.username_pw_set(self._username, password)
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
            client.on_connect = self._on_connect
            client.on_message = self._on_message
            client.on_disconnect = self._on_disconnect
            client.reconnect_delay_set(min_delay=1, max_delay=30)

            try:
                client.connect(url, port, keepalive=MQTT_KEEPALIVE)
            except Exception as e:
                log.warning(f"No se pudo conectar al MQTT de EcoFlow: {e}")
                return False

            client.loop_start()
            self._client = client
            self._started = True
            return True

    def stop(self):
        # OJO: nunca llamar a loop_stop()/disconnect() con self._lock
        # cogido — el hilo de red de paho tambien necesita ese lock dentro
        # de _on_message/_on_connect, y loop_stop() espera a que ese hilo
        # termine su iteracion actual: si esta bloqueado esperando el
        # mismo lock que nosotros tenemos, se produce un interbloqueo y
        # stop() no vuelve nunca.
        client = self._client
        with self._lock:
            self._started = False
        if client is not None:
            client.loop_stop()
            client.disconnect()

    def ensure_subscribed(self, sn: str):
        """Se suscribe a los topics de un dispositivo la primera vez que
        se declara — sin esto no llega ningun dato en vivo de el."""
        # Mismo motivo que el resto de estado compartido de esta clase (ver
        # self._lock en __init__): el ciclo de fondo y una reconexion MQTT
        # (_on_connect, en otro hilo de paho) pueden llamar aqui casi a la
        # vez para el mismo sn -- sin lock, las dos podian ver "no suscrito
        # todavia" y una de las suscripciones se perdia en silencio.
        with self._lock:
            if sn in self._subscribed_sns or self._client is None:
                return
            for topic in (f"/open/{self._username}/{sn}/quota", f"/open/{self._username}/{sn}/set_reply"):
                self._client.subscribe(topic, qos=1)
            self._subscribed_sns.add(sn)

    # -- callbacks MQTT -----------------------------------------------------

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            log.info("Conectado al MQTT de EcoFlow")
            with self._lock:
                pending = list(self._subscribed_sns)
                self._subscribed_sns.clear()
            for sn in pending:
                self.ensure_subscribed(sn)
        else:
            log.warning(f"Conexion MQTT de EcoFlow rechazada, rc={rc}")

    def _on_disconnect(self, client, userdata, *args):
        log.info("MQTT de EcoFlow desconectado (paho reintentara solo)")

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            return

        parts = msg.topic.split("/")
        if len(parts) < 4:
            return
        sn = parts[3]

        if msg.topic.endswith("/set_reply"):
            req_id = payload.get("id")
            with self._lock:
                event = self._pending_acks.get(req_id)
                if event is not None:
                    self._pending_results[req_id] = payload.get("data", {})
                    event.set()
            return

        # /quota — actualizacion incremental: se MERGEA sobre lo que ya
        # habia, nunca se sustituye entero (cada mensaje solo trae lo que
        # cambio desde el anterior).
        with self._lock:
            state = self._live_state.setdefault(sn, {})
            relevant = self._is_relevant_change(sn, payload)
            # BUG (30-dic, simulado): MQTT solo manda lo que cambia. Tras un
            # corte largo, el primer mensaje suelto (una temperatura) daba por
            # fresco TODO lo recordado, SOC incluido: el de antes del corte
            # valia hasta el siguiente cambio de 1 % (nunca, si la bateria se
            # habia llenado mientras tanto).
            last_ts = self._live_state_ts.get(sn)
            if state and last_ts is not None and time.time() - last_ts > LIVE_STATE_STALE_SECONDS:
                self._since_gap[sn] = {}
                self._rest_fallback_last_call.pop(sn, None)
            if sn in self._since_gap:
                self._since_gap[sn].update(payload)
            state.update(payload)
            self._live_state_ts[sn] = time.time()
            first_timer_task = "allTimerTask" in payload and sn not in self._all_timer_task
            if "allTimerTask" in payload:
                self._all_timer_task[sn] = payload["allTimerTask"]
                self._all_timer_task_ts[sn] = time.time()
        if first_timer_task:
            # Sin ella no se puede mandar nada a este grupo por la nube; que
            # quede constancia de cuando se conoce.
            log.info(f"allTimerTask de {sn} recibida: ya se le pueden mandar tareas por la nube")

        # El feed manda mensajes continuamente (temperaturas, tensiones,
        # contadores internos...). Antes CADA mensaje relanzaba el ciclo de
        # planificacion entero; ahora solo los que cambian algo que el
        # planificador usa (SOC, potencias, tareas) y en una cantidad que
        # importe -- ver `_is_relevant_change`.
        if relevant and _live_update_callback is not None:
            try:
                _live_update_callback()
            except Exception:
                log.exception("Fallo en el callback de actualizacion en vivo de EcoFlow")

    def _is_relevant_change(self, sn: str, payload: dict) -> bool:
        """True si este mensaje trae un cambio que merece replanificar. Llamar
        con `self._lock` cogido y ANTES de fusionar `payload` en el estado.

        Se compara contra el valor que disparo la ULTIMA vez (no contra el
        mensaje anterior): asi una deriva lenta de 1 W por mensaje acaba
        disparando al acumular el umbral, en vez de pasar siempre por debajo.
        """
        marks = self._trigger_marks.setdefault(sn, {})
        relevant = False
        for key, value in payload.items():
            if key in _TRIGGER_EXACT_FIELDS:
                if marks.get(key, _UNSET) != value:
                    marks[key] = copy.deepcopy(value) if isinstance(value, (dict, list)) else value
                    relevant = True
            elif key in _TRIGGER_POWER_FIELDS:
                try:
                    new_val = float(value)
                except (TypeError, ValueError):
                    continue
                old_val = marks.get(key)
                if old_val is None or abs(new_val - old_val) >= TRIGGER_POWER_DEADBAND_W:
                    marks[key] = new_val
                    relevant = True
        return relevant

    # -- lectura ------------------------------------------------------------

    def get_live_state(self, sn: str, required_fields: tuple[str, ...] | None = None) -> dict | None:
        """
        Estado en vivo de este dispositivo — MQTT si hay algo fresco, si
        no PREGUNTA ACTIVAMENTE al snapshot REST (`get_quota_all`) en vez
        de quedarse a la escucha esperando el proximo mensaje: en un
        arranque en frio (sin cache, sin saber en que estado esta el
        sistema de verdad) o tras un corte largo de MQTT, esperar
        pasivamente puede tardar minutos: un dato equivocado de "no hay
        nada" durante ese rato es peor que una llamada REST de mas. Este
        metodo es la UNICA fuente de estado Cloud que usa el resto de la
        app (planificador incluido, via battery_exec.py) — arreglarlo
        aqui beneficia a todos los que lo llaman sin tocar nada mas.

        `required_fields`: MQTT solo reenvia por incrementos los campos
        que CAMBIAN — un dispositivo cuyo SOC (o el campo que sea) lleva
        mucho sin variar puede llevar "fresco" en general (llegan otros
        mensajes) sin que ese campo en concreto se haya visto nunca desde
        que esta sesion se suscribio. Si se pasan campos aqui y NINGUNO
        esta presente en lo que ya hay de MQTT, se cae al REST aunque el
        resto del estado este technically "fresco" — sin esto, un campo
        que nunca cambia se queda sin dato para siempre en vez de una
        vez, aunque el REST sí lo traiga.

        La llamada REST esta limitada a como mucho una vez cada
        `REST_FALLBACK_COOLDOWN_SECONDS` por dispositivo, para no
        agotar la cuota de la API mientras se sigue esperando el primer
        mensaje MQTT real (o el campo que falte).
        """
        self.ensure_subscribed(sn)
        with self._lock:
            ts = self._live_state_ts.get(sn)
            mqtt_state = dict(self._live_state.get(sn, {})) if ts is not None and (time.time() - ts) <= LIVE_STATE_STALE_SECONDS else None
            pending_refresh = sn in self._since_gap

        # Con datos de antes de un hueco se pregunta por REST; si no contesta,
        # se sigue con lo que haya.
        if mqtt_state is not None and not pending_refresh:
            has_required = required_fields is None or any(mqtt_state.get(f) is not None for f in required_fields)
            if has_required:
                return mqtt_state

        now = time.time()
        last_rest_call = self._rest_fallback_last_call.get(sn)
        if last_rest_call is not None and (now - last_rest_call) < REST_FALLBACK_COOLDOWN_SECONDS:
            return mqtt_state  # lo que hubiera de MQTT (puede ser None), no se reintenta REST todavia
        self._rest_fallback_last_call[sn] = now
        rest_state = get_quota_all(self.access_key, self.secret_key, sn)
        if rest_state:
            # BUG REAL (11-dic, STREAM Ultra X): lo traido por REST solo se
            # devolvia en ESTA llamada, sin guardarse. Como MQTT solo reenvia
            # los campos que cambian y el SOC varia despacio, en los 20 s de
            # enfriamiento cada ciclo volvia a ver el estado MQTT SIN SOC ->
            # "sensor de SOC no disponible" -> bateria omitida del plan, varias
            # veces por minuto. Se fusiona en la misma cache que alimenta MQTT
            # (que tambien hace `update`), asi el campo se conserva y MQTT lo
            # sigue actualizando cuando cambie.
            with self._lock:
                cached = self._live_state.setdefault(sn, {})
                since_gap = self._since_gap.pop(sn, None)
                if since_gap is None and (ts is None or now - ts > LIVE_STATE_STALE_SECONDS) \
                        and self._live_state_ts.get(sn) == ts:
                    since_gap = {}
                if since_gap is not None:
                    # Lo anterior al hueco se tira: `bmsBattSoc` solo llega por
                    # MQTT y manda sobre el `cmsBattSoc` del REST, asi que
                    # fusionando seguia ganando el SOC viejo.
                    cached.clear()
                    cached.update(rest_state)
                    cached.update(since_gap)
                else:
                    cached.update(rest_state)
                self._live_state_ts[sn] = now
                return dict(cached)
        return mqtt_state

    def get_all_timer_task(self, main_sn: str, member_sns: tuple[str, ...] = ()) -> dict | None:
        """La lista de tareas es del grupo y la publica cualquiera de sus
        unidades (verificado 2-nov: principal y secundaria traen la misma). Se
        usa la mas reciente entre el principal y los miembros que se pasen."""
        self.ensure_subscribed(main_sn)
        with self._lock:
            candidates = [sn for sn in (main_sn, *member_sns) if sn in self._all_timer_task]
            if not candidates:
                return None
            newest = max(candidates, key=lambda sn: self._all_timer_task_ts.get(sn, 0.0))
            return copy.deepcopy(self._all_timer_task[newest])

    # -- escritura ------------------------------------------------------------

    def _publish_set(self, main_sn: str, params: dict, timeout: float = SET_ACK_TIMEOUT_SECONDS) -> bool:
        if self._client is None:
            return False
        req_id = random.randint(1, 2_000_000_000)
        event = threading.Event()
        with self._lock:
            self._pending_acks[req_id] = event
        payload = {
            "id": req_id, "version": "1.0", "sn": main_sn,
            "cmdId": 17, "cmdFunc": 254, "dirDest": 1, "dirSrc": 1, "dest": 2,
            "needAck": True, "params": params,
        }
        self._client.publish(f"/open/{self._username}/{main_sn}/set", json.dumps(payload), qos=1)
        ok = event.wait(timeout)
        with self._lock:
            result = self._pending_results.pop(req_id, None)
            self._pending_acks.pop(req_id, None)
        if not ok:
            log.warning(f"Sin respuesta de EcoFlow a un comando para {main_sn} en {timeout}s")
            return False
        return bool(result and result.get("configOk"))

    def _task_lock(self, main_sn: str) -> threading.Lock:
        with self._lock:
            return self._task_locks.setdefault(main_sn, threading.Lock())

    def _publish_tasks(self, main_sn: str, tasks: dict) -> bool:
        """Manda la programacion entera y, si el equipo la acepta, la recuerda.
        BUG (28-dic, simulado): se esperaba a que el equipo la publicase de vuelta;
        la orden siguiente partia de la copia vieja y deshacia la anterior ("carga
        off" y enseguida "descarga a 0 W" dejaba la carga otra vez encendida)."""
        if not self._publish_set(main_sn, {"cfgAllTimerTask": tasks}):
            return False
        with self._lock:
            self._all_timer_task[main_sn] = copy.deepcopy(tasks)
            self._all_timer_task_ts[main_sn] = time.time()
        return True

    def set_charging_task(self, main_sn: str, *args, **kwargs) -> bool:
        with self._task_lock(main_sn):
            return self._set_charging_task(main_sn, *args, **kwargs)

    def set_discharging_task(self, main_sn: str, *args, **kwargs) -> bool:
        """Misma logica que `set_charging_task` pero para la tarea de
        descarga (compartida por todo el grupo, no por bateria)."""
        with self._task_lock(main_sn):
            return self._set_discharging_task(main_sn, *args, **kwargs)

    def _set_charging_task(
        self, main_sn: str, battery_sn: str,
        enable: bool | None = None, power_limit_w: float | None = None, target_soc: float | None = None,
    ) -> bool:
        """
        Activa/desactiva la tarea de carga programada y/o ajusta el
        limite de potencia de carga desde red y el SOC objetivo de UNA
        bateria concreta dentro del grupo — se lee la `allTimerTask`
        completa mas reciente y solo se modifica la entrada de
        `battery_sn`, se reenvia entera (igual que hace `ha-ef-ble` por
        BLE): mandar solo el fragmento que cambia perderia el resto de la
        programacion del grupo.

        Devuelve False sin mandar nada si todavia no se conoce la
        `allTimerTask` actual (nunca se escribe a ciegas) o si esta
        bateria no tiene entrada en la tarea de carga.
        """
        current = self.get_all_timer_task(main_sn, (battery_sn,))
        if current is None:
            log.warning(f"No hay allTimerTask conocida de {main_sn} todavia, no se manda el comando")
            return False
        task = _find_charge_task(current)
        if task is None:
            return False
        dev_entry = next(
            (d for d in task["chgTask"]["devTargetSoc"] if d.get("sn") == battery_sn), None
        )
        if dev_entry is None:
            log.warning(f"{battery_sn} no tiene entrada en la tarea de carga del grupo de {main_sn}")
            return False
        if enable is not None:
            task["isEnable"] = enable
        if power_limit_w is not None:
            dev_entry["chgFromGridPowerLimited"] = int(power_limit_w)
        if target_soc is not None:
            dev_entry["targetSoc"] = int(target_soc)
        return self._publish_tasks(main_sn, current)

    def _set_discharging_task(
        self, main_sn: str, enable: bool | None = None, power_limit_w: float | None = None,
    ) -> bool:
        current = self.get_all_timer_task(main_sn)
        if current is None:
            log.warning(f"No hay allTimerTask conocida de {main_sn} todavia, no se manda el comando")
            return False
        task = _find_discharge_task(current)
        if task is None:
            return False
        if enable is not None:
            task["isEnable"] = enable
        if power_limit_w is not None:
            task["homeNeedPowerLimited"] = int(power_limit_w)
        return self._publish_tasks(main_sn, current)

    def set_simple(self, main_sn: str, key: str, value) -> bool:
        """Para los comandos SI documentados y ya de un solo campo
        (cfgRelay2Onoff, cfgFeedGridMode, cfgBackupReverseSoc...) — no
        necesitan leer nada antes, se mandan directos."""
        return self._publish_set(main_sn, {key: value})

    def set_backup_reserve(self, main_sn: str, pct: float) -> bool:
        """Reserva de emergencia (% de SOC que el STREAM se guarda como
        colchon ante corte de red) — control MANUAL, requiere
        `ecoflow_allow_manual_controls` en la bateria que lo llame."""
        return self.set_simple(main_sn, "cfgBackupReverseSoc", int(pct))

    def set_feed_grid(self, main_sn: str, enable: bool) -> bool:
        """Vertido a red on/off. Control MANUAL."""
        return self.set_simple(main_sn, "cfgFeedGridMode", 2 if enable else 1)

    def set_outlet(self, main_sn: str, outlet: int, enable: bool) -> bool:
        """Salida AC 1 o 2 del STREAM (relay2/relay3 en el protocolo).
        Control MANUAL."""
        return self.set_simple(main_sn, f"cfgRelay{outlet + 1}Onoff", enable)

    def set_grid_import_limit(self, main_sn: str, watts: float) -> bool:
        """Limite de potencia que el equipo puede tirar de la red para
        cargar. Usado tanto por el backstop AUTOMATICO
        (`ecoflow_allow_grid_import_limit`) como, si se expone, de forma
        manual."""
        return self.set_simple(main_sn, "cfgSysGridInPwrLimit", int(watts))


# --------------------------------------------------------------------------
# Un cliente MQTT por credenciales, reutilizado mientras el proceso viva —
# ver docstring del modulo (limite de 10 client_id/dia de EcoFlow).
# --------------------------------------------------------------------------

_clients: dict[tuple[str, str], EcoFlowCloudClient] = {}
_clients_lock = threading.Lock()

# Callback OPCIONAL que `main.py` engancha a `_reactive_trigger.trigger()`
# (ver ha_websocket.ReactiveTrigger) -- avisado cada vez que llega una
# actualizacion de /quota de CUALQUIER cuenta/dispositivo. El dato de
# EcoFlow ya es en vivo (feed MQTT continuo); lo unico que faltaba era que
# ese cambio disparase una reevaluacion del ciclo al instante, en vez de
# esperar al backstop periodico o a que cambiara algun sensor de HA
# vigilado. Global de modulo (no por cliente) porque solo hay UN
# `_reactive_trigger` por proceso, sin importar cuantas cuentas EcoFlow
# distintas haya configuradas.
_live_update_callback = None


def set_live_update_callback(callback) -> None:
    global _live_update_callback
    _live_update_callback = callback


def get_client(access_key: str, secret_key: str) -> EcoFlowCloudClient | None:
    if not access_key or not secret_key:
        return None
    key = (access_key, secret_key)
    with _clients_lock:
        client = _clients.get(key)
        if client is None:
            client = EcoFlowCloudClient(access_key, secret_key)
            _clients[key] = client
        if not client._started:
            # BUG REAL: `start()` pide las credenciales MQTT por REST (hasta 15 s
            # de espera) y se llamaba en CADA lectura mientras no conectase.
            # Sin internet, o con la API de EcoFlow caida, cada ciclo se quedaba
            # esperando ese timeout una vez por bateria. Tras un fallo se espera
            # antes de reintentar; mientras tanto se devuelve el cliente sin
            # conectar (sus lecturas dan "sin dato", igual que antes).
            now = time.time()
            if now - client._last_start_failure >= START_RETRY_SECONDS:
                if not client.start():
                    client._last_start_failure = now
        return client

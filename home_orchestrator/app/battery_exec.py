"""
Reparto de la decision agregada (cargar X W / descargar Y W) entre las N
baterias que el usuario haya declarado, proporcional a su capacidad real,
y ejecucion contra Home Assistant (o solo simulacion en modo dry-run).
"""

from __future__ import annotations

import os
import json_store
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import ecoflow_ble
import ecoflow_cloud
import ha_client

log = logging.getLogger("battery_exec")

# Debounce de comando (no de ciclo): si `execute()` se llama en rafaga para
# la misma bateria con la MISMA orden (mismo action + misma potencia), no
# se reenvia mas de una vez cada COMMAND_DEBOUNCE_SECONDS -- evita machacar
# EcoFlow (cloud/BLE) o los switch.* reales con ordenes repetidas mientras
# el equipo todavia esta aplicando la anterior (la lectura de estado tarda
# en reflejarlo). Un cambio REAL de orden (accion o potencia distintas) se
# manda siempre al instante, sin esperar el debounce -- mismo criterio que
# `_delegate_send_allowed`/`_note_delegate_command` en climate/zone_runner.py,
# adaptado a firma de comando en vez de puro tiempo transcurrido.
COMMAND_DEBOUNCE_SECONDS = 8.0

_last_command: dict[str, dict] = {}


# Una orden IDENTICA (o de potencia casi igual) ya enviada no se repite cada
# ciclo de 60 s -- eso eran 12 llamadas/min (4 baterias x 3 servicios), 17 280 al
# dia, aunque nada cambiase: en modo "carga sostenida" la potencia varia 1 W por
# ciclo y cada variacion se reenviaba. Se reenvia si cambia la accion, si la
# potencia se mueve mas que la tolerancia, o como re-asercion pasado
# COMMAND_REFRESH_SECONDS (por si el equipo perdio la orden).
COMMAND_REFRESH_SECONDS = 120.0
COMMAND_POWER_TOLERANCE_W = 25.0
COMMAND_POWER_TOLERANCE_FRAC = 0.05


def _same_command(old: tuple, new: tuple) -> bool:
    if old == new:
        return True
    if len(old) == 2 and len(new) == 2 and old[0] == new[0]:
        try:
            diff = float(new[1]) - float(old[1])
            if diff >= 0:
                tol = max(COMMAND_POWER_TOLERANCE_W, COMMAND_POWER_TOLERANCE_FRAC * abs(old[1]))
            else:
                # Las REDUCCIONES de potencia (p.ej. recorte por potencia
                # contratada) se reenvian con tolerancia mas estrecha.
                tol = max(10.0, 0.02 * abs(old[1]))
            return abs(diff) < tol
        except (TypeError, ValueError):
            return False
    return False


def _command_send_allowed(battery_id: str, signature: tuple, now: datetime,
                          refresh_seconds: float = COMMAND_DEBOUNCE_SECONDS) -> bool:
    last = _last_command.get(battery_id)
    if last is None or not _same_command(last["signature"], signature):
        return True
    return (now - last["sent_at"]).total_seconds() >= refresh_seconds


def _note_command(battery_id: str, signature: tuple, now: datetime) -> None:
    _last_command[battery_id] = {"signature": signature, "sent_at": now}


# Una bateria cuyo SOC no se puede leer se salta el ciclo SIN mandarle nada, o
# sea que se queda con la ULTIMA orden que recibio. Si esa orden era "cargar
# desde red" y el sensor sigue caido, seguiria cargando horas -- tambien en
# punta -- sin que nadie se lo impida. Pasado este tiempo sin SOC se le corta la
# carga (y solo la carga: la descarga se deja como este, no se sabe lo bastante
# de la bateria como para decidir mas). En cuanto vuelve el SOC, el ciclo
# normal retoma el control.
SOC_UNAVAILABLE_SAFE_STOP_SECONDS = 300.0
_soc_unavailable_since: dict[str, datetime] = {}
# Si el corte falla (equipo apagado: ni BLE ni la nube llegan) no se reintenta
# en cada ciclo -- con el disparo reactivo son cada pocos segundos y solo
# llenaban el log (1-nov, Max Patio apagada: 26 avisos en 2 min).
SAFE_STOP_RETRY_SECONDS = 60.0
_safe_stop_failed_at: dict[str, datetime] = {}


def _safe_stop_charge(b: "Battery") -> None:
    """Corta la carga de UNA bateria sin tocar nada del resto del grupo: en
    EcoFlow se baja su propio limite de carga a 0 (el `isEnable` de la tarea es
    del grupo entero, no se toca); con entidades de HA, su switch de carga."""
    if b.source == "ecoflow":
        if not b.ecoflow_set_charging_task(power_limit_w=0):
            raise RuntimeError("EcoFlow no confirmo el corte de carga")
    elif b.charge_switch:
        ha_client.turn_off(b.charge_switch)

# Campos del estado en vivo de EcoFlow Cloud que pueden traer el SOC, por
# orden de preferencia. IMPORTANTE: "cmsBattSoc" es el SOC AGREGADO de
# todo el grupo BKW si hay varias unidades enlazadas (equivalente al
# "battery_level" de BLE), no sirve por bateria individual -- puede venir
# a 0 o con un valor que no es el de ESTA unidad. "bmsBattSoc" es el SOC
# real de esta unidad en concreto (equivalente al "battery_level_main" de
# BLE, mismo criterio ya corregido ahi en la v0.11.37) y va primero por
# eso. "soc"/"f32ShowSoc" son alternativas de otros modelos/firmwares que
# no traen ninguno de los dos anteriores.
ECOFLOW_SOC_FIELDS = ("bmsBattSoc", "soc", "f32ShowSoc", "cmsBattSoc")


@dataclass
class Battery:
    id: str
    name: str
    capacity_wh: float
    soc_sensor: str = ""
    charge_switch: str = ""
    discharge_switch: str = ""
    max_charge_w: float = 1200
    max_discharge_w: float = 1200
    min_soc_pct: float = 3
    max_soc_pct: float = 100
    charge_power_limit_entity: str | None = None
    discharge_power_limit_entity: str | None = None
    # Fuente EcoFlow (ver ecoflow_cloud.py / ecoflow_ble.py) en vez de
    # entidades de HA declaradas a mano — "source" decide que bloque de
    # campos de arriba/abajo se usa de verdad para esta bateria en
    # concreto. Cada bateria del sistema puede tener una fuente distinta,
    # se deciden una a una. "ecoflow_mode" es generico a proposito
    # (bluetooth/cloud/hybrid) para que una marca futura que no sea
    # EcoFlow pueda reutilizar el mismo patron de despacho sin rediseñar
    # nada de aqui — solo necesitaria su propio modulo tipo `ecoflow_ble`/
    # `ecoflow_cloud` con las mismas 4 funciones (get_state/discover/
    # set_charging_task/set_discharging_task).
    source: str = "ha"  # "ha" | "ecoflow"
    ecoflow_mode: str | None = None  # "bluetooth" | "cloud" | "hybrid" (solo si source == "ecoflow")
    ecoflow_sn: str | None = None            # modo cloud/hybrid: sn de ESTA unidad dentro del grupo
    ecoflow_main_sn: str | None = None       # modo cloud/hybrid: sn del dispositivo "principal" del grupo
    ecoflow_ble_address: str | None = None   # modo bluetooth/hybrid: direccion BLE de ESTA unidad
    ecoflow_access_key: str | None = None    # credenciales de cuenta EcoFlow (globales), solo si hace falta cloud
    ecoflow_secret_key: str | None = None
    ecoflow_user_id: str | None = None       # userId de cuenta EcoFlow (global), solo si hace falta bluetooth
    # Limite de salida AC que informa el propio equipo (`max_ac_out_power` por
    # BLE): en la unidad principal es el del grupo entero. None si no se sabe.
    ecoflow_max_out_w: float | None = None
    # De donde vino el ULTIMO SOC leido con exito ("bluetooth" | "cloud"),
    # solo informativo -- para el iconito BT/API del dashboard. Se
    # actualiza cada vez que se llama a read_soc_pct() en una bateria
    # EcoFlow; None si no es EcoFlow o si esta ultima lectura fallo.
    last_ecoflow_source: str | None = None

    def read_soc_pct(self) -> float | None:
        """None si el sensor esta 'unavailable'/'unknown' o no responde (o,
        en EcoFlow, si el feed en vivo/la conexion BLE todavia no ha dicho
        nada). No se inventa un 50% - el llamante debe saltarse esta
        bateria."""
        if self.source == "ecoflow":
            return self._read_ecoflow_soc_pct()
        return ha_client.get_numeric_state(self.soc_sensor, default=None)

    def _read_ecoflow_soc_pct_via_ble(self) -> float | None:
        if not (self.ecoflow_ble_address and self.ecoflow_user_id):
            return None
        state = ecoflow_ble.get_state(self.ecoflow_ble_address, self.ecoflow_user_id)
        # "battery_level" es el SOC agregado del grupo BKW (todas las
        # unidades enlazadas); "battery_level_main" es el de ESTA unidad,
        # que es lo que coincide con lo que muestra la app oficial de
        # EcoFlow y con lo que Battery Orchestrator espera por bateria.
        val = state.get("battery_level_main") if state else None
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    def _read_ecoflow_soc_pct_via_cloud(self) -> float | None:
        if not (self.ecoflow_sn and self.ecoflow_access_key and self.ecoflow_secret_key):
            return None
        client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
        if client is None:
            return None
        state = client.get_live_state(self.ecoflow_sn, required_fields=ECOFLOW_SOC_FIELDS)
        if not state:
            return None
        for field in ECOFLOW_SOC_FIELDS:
            val = state.get(field)
            if val is None:
                continue
            try:
                soc = float(val)
            except (TypeError, ValueError):
                continue
            # BUG REAL, confirmado contra una cuenta EcoFlow de verdad (sistema
            # STREAM de 4 unidades): por REST (`quota/all`), las unidades
            # ESCLAVAS devuelven `cmsBattSoc = 0.0` — no es su carga, es que ese
            # campo es del SISTEMA y solo lo rellena la principal (que reporta
            # `cmsBattSoc=40` junto a su propio `bmsBattSoc=45`, dejando claro
            # que son dos cosas distintas). Como 0.0 no es None, se aceptaba
            # como un 0% real: tres de cuatro baterias se veian vacias, por
            # debajo de `min_soc_pct`, con la descarga bloqueada y pidiendo
            # carga desde red estando llenas.
            #
            # Y la ventana no es corta: el feed MQTT (que SI trae `bmsBattSoc`
            # por unidad) solo empuja CAMBIOS, y al ser entero una unidad no
            # aparece hasta moverse un 1% completo — asi que tras cada reinicio
            # se tira del REST durante minutos.
            #
            # Los campos POR UNIDAD se aceptan tal cual, 0% incluido (una
            # bateria de verdad vacia es un dato legitimo). De `cmsBattSoc`, que
            # es el del sistema, se desconfia solo cuando vale exactamente 0.
            if field == "cmsBattSoc" and soc == 0:
                log.debug(
                    "[%s] cmsBattSoc=0 por REST: es el campo de SISTEMA sin rellenar en una "
                    "unidad esclava, no un 0%% real -- se ignora", self.name,
                )
                continue
            if soc == 0:
                # Un 0 en un campo POR UNIDAD se acepta a proposito: una bateria
                # de verdad vacia tiene que saberse para que el planificador la
                # cargue (si se devolviera None quedaria fuera del plan y nadie
                # la cargaria). Pero se avisa, porque en una instalacion donde
                # ninguna unidad llega nunca a 0 esto es mas probable que sea un
                # fallo de lectura que una bateria vacia -- mejor visible en el
                # log que silencioso.
                log.warning(
                    "[%s] SOC leido como 0%% en el campo por unidad '%s'. Se toma como valido "
                    "(bateria vacia), pero si esta bateria no puede estar vacia de verdad, es "
                    "un fallo de lectura del canal EcoFlow.", self.name, field,
                )
            return soc
        return None

    def _read_ecoflow_soc_pct(self) -> float | None:
        self.last_ecoflow_source = None
        if self.ecoflow_mode == "bluetooth":
            val = self._read_ecoflow_soc_pct_via_ble()
            self.last_ecoflow_source = "bluetooth" if val is not None else None
            return val
        if self.ecoflow_mode == "hybrid":
            val = self._read_ecoflow_soc_pct_via_ble()
            if val is not None:
                self.last_ecoflow_source = "bluetooth"
                return val
            val = self._read_ecoflow_soc_pct_via_cloud()
            self.last_ecoflow_source = "cloud" if val is not None else None
            return val
        val = self._read_ecoflow_soc_pct_via_cloud()  # "cloud" (o valor no reconocido: mejor caer aqui que no leer nada)
        self.last_ecoflow_source = "cloud" if val is not None else None
        return val

    def read_live_power_w(self) -> float | None:
        """
        Potencia neta en vivo de esta bateria EcoFlow — positivo cargando,
        negativo descargando, `None` si no hay dato de verdad. SOLO por
        BLE se puede leer por UNIDAD (Cloud reporta un agregado de todo el
        grupo, ver `_live_battery_charge_discharge_w` en main.py, que
        gestiona ese caso aparte para no duplicarlo si hay varias baterias
        del mismo grupo declaradas). No aplica a baterias "ha" — esas ya
        se leen en main.py con su propia logica de power_sensor_mode.
        """
        if self.source != "ecoflow" or self.ecoflow_mode not in ("bluetooth", "hybrid"):
            return None
        if not (self.ecoflow_ble_address and self.ecoflow_user_id):
            return None
        state = ecoflow_ble.get_state(self.ecoflow_ble_address, self.ecoflow_user_id)
        val = state.get("battery_power") if state else None
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    def ecoflow_set_charging_task(
        self, enable: bool | None = None, power_limit_w: float | None = None, target_soc: float | None = None,
    ) -> bool:
        """Activa/desactiva la tarea de carga y/o ajusta su limite de
        potencia y SOC objetivo, por el camino que toque segun el modo de
        esta bateria. Devuelve False (nunca lanza) si el modo elegido no
        tiene los datos que necesita — quien llama decide que hacer con
        eso (`execute()` lo convierte en un aviso, no en un fallo duro)."""
        def via_ble() -> bool:
            if not (self.ecoflow_ble_address and self.ecoflow_user_id):
                return False
            return ecoflow_ble.set_charging_task(
                self.ecoflow_ble_address, self.ecoflow_user_id,
                enable=enable, power_limit_w=power_limit_w, target_soc=target_soc,
            )

        def via_cloud() -> bool:
            if not (self.ecoflow_access_key and self.ecoflow_secret_key and self.ecoflow_sn and self.ecoflow_main_sn):
                return False
            client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
            if client is None:
                return False
            return client.set_charging_task(
                self.ecoflow_main_sn, self.ecoflow_sn,
                enable=enable, power_limit_w=power_limit_w, target_soc=target_soc,
            )

        if self.ecoflow_mode == "bluetooth":
            return via_ble()
        if self.ecoflow_mode == "hybrid":
            # BLE primero (limites en vatios de verdad, mas preciso) — Cloud
            # solo como red de seguridad si BLE no responde (p.ej. fuera de
            # alcance del proxy), nunca al reves.
            if ecoflow_ble.order_failed_recently(self.ecoflow_ble_address):
                return via_cloud() or via_ble()     # acaba de no contestar: no esperar otros 40 s
            return via_ble() or via_cloud()
        return via_cloud()

    def ecoflow_set_discharging_task(self, enable: bool | None = None, power_limit_w: float | None = None) -> bool:
        def via_ble() -> bool:
            if not (self.ecoflow_ble_address and self.ecoflow_user_id):
                return False
            return ecoflow_ble.set_discharging_task(
                self.ecoflow_ble_address, self.ecoflow_user_id, enable=enable, power_limit_w=power_limit_w,
            )

        def via_cloud() -> bool:
            if not (self.ecoflow_access_key and self.ecoflow_secret_key and self.ecoflow_main_sn):
                return False
            client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
            if client is None:
                return False
            return client.set_discharging_task(self.ecoflow_main_sn, enable=enable, power_limit_w=power_limit_w)

        if self.ecoflow_mode == "bluetooth":
            return via_ble()
        if self.ecoflow_mode == "hybrid":
            if ecoflow_ble.order_failed_recently(self.ecoflow_ble_address):
                return via_cloud() or via_ble()     # acaba de no contestar: no esperar otros 40 s
            return via_ble() or via_cloud()
        return via_cloud()

    def ecoflow_set_base_load(self, watts: float) -> bool:
        """Carga base del modo semiautomatico (solo por Bluetooth: la nube no la
        expone). False si no hay Bluetooth configurado o no se confirma."""
        if not (self.ecoflow_ble_address and self.ecoflow_user_id):
            return False
        return ecoflow_ble.set_base_load(self.ecoflow_ble_address, self.ecoflow_user_id, watts)

    # Cuatro controles EcoFlow adicionales (reserva de emergencia, vertido a
    # red, salidas AC, limite de importacion de red) — MISMO patron
    # via_ble/via_cloud que carga/descarga de arriba. A diferencia de esas
    # dos, estos no los llama `execute()` en cada ciclo: los tres primeros
    # solo se disparan a mano desde la interfaz (endpoints protegidos por
    # `ecoflow_allow_manual_controls`) y el cuarto solo desde el backstop
    # automatico de `run_cycle` (protegido por `ecoflow_allow_grid_import_limit`)
    # — ver main.py.
    def ecoflow_set_backup_reserve(self, pct: float) -> bool:
        def via_ble() -> bool:
            if not (self.ecoflow_ble_address and self.ecoflow_user_id):
                return False
            return ecoflow_ble.set_backup_reserve(self.ecoflow_ble_address, self.ecoflow_user_id, pct)

        def via_cloud() -> bool:
            if not (self.ecoflow_access_key and self.ecoflow_secret_key and self.ecoflow_main_sn):
                return False
            client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
            if client is None:
                return False
            return client.set_backup_reserve(self.ecoflow_main_sn, pct)

        if self.ecoflow_mode == "bluetooth":
            return via_ble()
        if self.ecoflow_mode == "hybrid":
            return via_ble() or via_cloud()
        return via_cloud()

    def ecoflow_set_feed_grid(self, enable: bool) -> bool:
        def via_ble() -> bool:
            if not (self.ecoflow_ble_address and self.ecoflow_user_id):
                return False
            return ecoflow_ble.set_feed_grid(self.ecoflow_ble_address, self.ecoflow_user_id, enable)

        def via_cloud() -> bool:
            if not (self.ecoflow_access_key and self.ecoflow_secret_key and self.ecoflow_main_sn):
                return False
            client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
            if client is None:
                return False
            return client.set_feed_grid(self.ecoflow_main_sn, enable)

        if self.ecoflow_mode == "bluetooth":
            return via_ble()
        if self.ecoflow_mode == "hybrid":
            return via_ble() or via_cloud()
        return via_cloud()

    def ecoflow_set_outlet(self, outlet: int, enable: bool) -> bool:
        def via_ble() -> bool:
            if not (self.ecoflow_ble_address and self.ecoflow_user_id):
                return False
            return ecoflow_ble.set_outlet(self.ecoflow_ble_address, self.ecoflow_user_id, outlet, enable)

        def via_cloud() -> bool:
            if not (self.ecoflow_access_key and self.ecoflow_secret_key and self.ecoflow_main_sn):
                return False
            client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
            if client is None:
                return False
            return client.set_outlet(self.ecoflow_main_sn, outlet, enable)

        if self.ecoflow_mode == "bluetooth":
            return via_ble()
        if self.ecoflow_mode == "hybrid":
            return via_ble() or via_cloud()
        return via_cloud()

    def ecoflow_set_grid_import_limit(self, watts: float) -> bool:
        def via_ble() -> bool:
            if not (self.ecoflow_ble_address and self.ecoflow_user_id):
                return False
            return ecoflow_ble.set_grid_import_limit(self.ecoflow_ble_address, self.ecoflow_user_id, watts)

        def via_cloud() -> bool:
            if not (self.ecoflow_access_key and self.ecoflow_secret_key and self.ecoflow_main_sn):
                return False
            client = ecoflow_cloud.get_client(self.ecoflow_access_key, self.ecoflow_secret_key)
            if client is None:
                return False
            return client.set_grid_import_limit(self.ecoflow_main_sn, watts)

        if self.ecoflow_mode == "bluetooth":
            return via_ble()
        if self.ecoflow_mode == "hybrid":
            return via_ble() or via_cloud()
        return via_cloud()


def _distribute(total_w: float, items: list[tuple[Battery, float, float]]) -> dict[str, float]:
    """
    Reparte `total_w` entre baterias proporcionalmente a `headroom` (3er
    elemento de cada tupla), sin superar el limite de potencia de cada una
    (2o elemento). Lo que una bateria no pueda absorber se reparte entre
    las demas.
    """
    result = {b.id: 0.0 for b, _, _ in items}
    remaining = total_w
    pending = [(b, cap_w, headroom) for b, cap_w, headroom in items if headroom > 0 and cap_w > 0]

    for _ in range(len(pending) + 1):
        if remaining <= 0 or not pending:
            break
        total_headroom = sum(h for _, _, h in pending)
        if total_headroom <= 0:
            break
        next_pending = []
        assigned_this_round = 0.0
        for b, cap_w, headroom in pending:
            share = remaining * (headroom / total_headroom)
            # BUG REAL (3-nov): el tope era tambien `headroom` -- Wh tomados como
            # W, o sea "llenarla en una hora". A las 07:48 a la Max Patio (134 Wh
            # por cargar) solo se le dejaban 134 W con 12 min de valle por delante:
            # el plan pedia 3,3 kW, se cargaban ~600 W y acabaron en el 93-94 %.
            # El hueco solo pesa en el reparto; el tope es su potencia (y el
            # propio equipo para al llegar a su SOC objetivo).
            take = min(share, cap_w)
            result[b.id] += take
            assigned_this_round += take
            leftover_cap = cap_w - take
            if leftover_cap > 1e-6:
                next_pending.append((b, leftover_cap, headroom))
        remaining -= assigned_this_round
        pending = next_pending
        if assigned_this_round <= 1e-6:
            break

    return result


# 31-dic (ensayo medido, idea del usuario): cargando despacio se pierde mas (Patio 81-85 %
# a 300-415 W y 87 % a 1040 W; Despacho 76-80 % y 86 %). Desde la red cargan las que
# quepan, cada una a su potencia maxima, y las demas esperan sin carga.
FULL_CHARGE_TOLERANCE_W = 100.0     # la que ya carga no se quita por pasarse de esto
FULL_CHARGE_ADD_HOLD_S = 300.0      # tras quitar una, espera antes de meter otra
FULL_CHARGE_MIN_W = 300.0           # si no cabe ninguna entera, la primera con lo que haya
_full_charging: list[str] = []
_full_dropped_at: float | None = None


def _distribute_full(total_w: float, items: list[tuple[Battery, float, float]], now_ts: float) -> dict[str, float]:
    """Como `_distribute`, pero sin repartir: las que quepan enteras en `total_w`."""
    global _full_charging, _full_dropped_at
    result = {b.id: 0.0 for b, _, _ in items}
    pool = {b.id: (cap, head) for b, cap, head in items if cap > 0 and head > 0}
    kept, left = [], total_w
    for bid in [x for x in _full_charging if x in pool]:
        if pool[bid][0] <= left + FULL_CHARGE_TOLERANCE_W:
            kept.append(bid)
            left -= pool[bid][0]
        else:
            _full_dropped_at = now_ts
    waiting = kept and _full_dropped_at is not None and now_ts - _full_dropped_at < FULL_CHARGE_ADD_HOLD_S
    if not waiting:
        # Antes la que mas horas necesita: que no se quede una grande sola al final.
        for bid in sorted((x for x in pool if x not in kept), key=lambda x: -pool[x][1] / pool[x][0]):
            if pool[bid][0] <= left:
                kept.append(bid)
                left -= pool[bid][0]
    for bid in kept:
        result[bid] = pool[bid][0]
    if not kept and pool and total_w >= FULL_CHARGE_MIN_W:
        first = next((x for x in _full_charging if x in pool), None) or max(pool, key=lambda x: pool[x][1] / pool[x][0])
        kept = [first]
        result[first] = min(total_w, pool[first][0])
    _full_charging = kept
    return result


def _round_preserving_sum(assigned: dict[str, float], total_w: float) -> dict[str, int]:
    """Redondea la potencia asignada a cada bateria a un entero de vatios sin
    que la SUMA de los redondeos supere nunca `total_w` -- BUG REAL,
    confirmado por fuzzing adversarial: redondear cada bateria por separado
    con `round()` podia sumar hasta ~0.5W de mas POR BATERIA (confirmado: 7
    baterias identicas repartiendose 1000W acababan sumando 1001W), y ese
    mismo numero es el que se manda tal cual como limite de potencia al
    equipo real. Metodo del "mayor resto": redondear todo hacia abajo
    primero (la suma de eso nunca puede superar el total, ya que
    `_distribute` garantiza `sum(assigned.values()) <= total_w`) y repartir
    los vatios enteros que sobren, uno a uno, a quien mas cerca estuviera
    de redondear hacia arriba.
    """
    floors = {bid: int(v) for bid, v in assigned.items()}
    # BUG REAL (reproducible con 4 baterias de 1200 W pidiendo 6000 W): cuando
    # las baterias NO pueden absorber todo lo pedido (`sum(assigned) < total_w`),
    # el presupuesto se calculaba contra `total_w` y a TODAS les tocaba un +1 W
    # -- cada una acababa en 1201 W por encima de su propio limite (suma 4804 W
    # cuando el maximo real es 4800 W). El presupuesto correcto es lo que de
    # verdad se asigno, nunca lo que se pidio.
    budget = min(int(total_w), int(sum(assigned.values()) + 1e-6)) - sum(floors.values())
    if budget <= 0:
        return floors
    order = sorted(assigned.keys(), key=lambda bid: assigned[bid] - floors[bid], reverse=True)
    result = dict(floors)
    for bid in order[:budget]:
        result[bid] += 1
    return result


# BUG REAL (14-dic, 08-10 h): al llegar al 100 % la STREAM descarga sola 5 min a
# ~1200 W (cosa del equipo) y baja al 97 %. El plan la volvia a llenar de red y
# eso disparaba otra descarga: 4 veces en dos horas, vertiendo parte. Una bateria
# que ya se ha llenado no se recarga DE RED hasta que baje esto de su tope.
FULL_RECHARGE_GAP_PCT = 5.0
FULL_HOLD_PATH = os.environ.get("FULL_HOLD_PATH", "/data/full_hold.json")
_full_hold: set[str] = set()
_full_hold_saved: set[str] | None = None   # lo que hay en disco; None = aun sin leer


def _update_full_hold(batteries: list[Battery], socs: dict) -> set[str]:
    """Baterias ya llenas. Se guarda: un reinicio a mitad de la noche lo olvidaba."""
    global _full_hold_saved
    if _full_hold_saved is None:
        saved = json_store.load(FULL_HOLD_PATH)
        _full_hold_saved = {str(x) for x in saved} if isinstance(saved, list) else set()
        _full_hold.update(_full_hold_saved)
    _mark_full(batteries, socs)
    if _full_hold != _full_hold_saved:
        _full_hold_saved = set(_full_hold)
        json_store.save(FULL_HOLD_PATH, sorted(_full_hold))
    return _full_hold


def _mark_full(batteries: list[Battery], socs: dict) -> None:
    for b in batteries:
        soc = socs.get(b.id)
        if soc is None:
            continue
        if soc >= b.max_soc_pct - 0.5:
            _full_hold.add(b.id)
        elif soc <= b.max_soc_pct - FULL_RECHARGE_GAP_PCT:
            _full_hold.discard(b.id)


def plan_distribution(batteries: list[Battery], charge_w: float, discharge_w: float,
                       pv_surplus_w: float = 0.0, socs: dict | None = None,
                       grid_charge: bool = False, hours_left: float | None = None) -> dict:
    """
    SOC real de cada bateria. Si el llamador ya lo leyo este mismo ciclo
    (run_cycle en main.py lo necesita antes, para el SOC agregado del
    plan), se le pasa aqui via `socs` para no leerlo una segunda vez —
    dos lecturas del mismo sensor separadas en el tiempo (todo lo que
    tarda en calcularse el plan y ejecutar las cargas diferibles de por
    medio) podian divergir y dejar la decision de bloqueo de descarga
    basada en un SOC distinto del que ya se habia usado para calcular
    `current_soc_pct`/la reserva. Si no se pasa (uso independiente,
    p.ej. tests), se lee aqui como antes.

    - Baterias cuyo sensor de SOC este 'unavailable'/'unknown': se excluyen
      de este ciclo por completo (ni cargan ni descargan), para no asumir
      un valor inventado.
    - Carga: se reparte proporcionalmente a la capacidad/hueco de cada
      bateria disponible.
    - Descarga: NO se reparte potencia entre baterias (cada una se
      autogestiona), pero el LIMITE de potencia de descarga si se fija
      siempre al maximo declarado por el usuario para esa bateria, salvo
      el caso de bloqueo: bateria ya al 100% (soc >= max_soc_pct) Y sigue
      habiendo excedente solar en ese momento -> el limite se pone a 0W
      para no dejarla autodescargarse sin necesidad mientras el sol ya
      cubre el consumo.
    """
    if socs is None:
        socs = {b.id: b.read_soc_pct() for b in batteries}
    unavailable = [b for b in batteries if socs[b.id] is None]
    available = [b for b in batteries if socs[b.id] is not None]

    # capacity_wh viaja en cada entrada para que quien consuma esto (la
    # interfaz) pueda comparar el SOC de cada bateria contra la media
    # ponderada por capacidad, no una media simple — con baterias de
    # tamaños muy distintos, una media simple sesga la comparacion hacia
    # las pequeñas.
    per_battery: list[dict] = [
        {"id": b.id, "name": b.name, "soc_pct": None, "power_w": 0, "capacity_wh": b.capacity_wh,
         "enabled": False, "note": "sensor de SOC no disponible, se omite este ciclo",
         "ecoflow_source": b.last_ecoflow_source if b.source == "ecoflow" else None}
        for b in unavailable
    ]

    held = _update_full_hold(available, socs)
    if charge_w > 0 and available:
        items = []
        for b in available:
            soc_wh = socs[b.id] / 100 * b.capacity_wh
            max_soc_wh = b.max_soc_pct / 100 * b.capacity_wh
            headroom = max(0.0, max_soc_wh - soc_wh)
            items.append((b, b.max_charge_w, headroom))
        full = grid_charge and len(available) > 1
        if full:
            pending = [(b, cap, 0.0 if b.id in held else head) for b, cap, head in items]
            assigned = _distribute_full(charge_w, pending, time.time())
            # Si asi no da tiempo a llenarlas, manda llegar llenas: todas a la vez.
            need_w = sum(h for _, _, h in pending) / 0.85 / max(hours_left, 0.05) if hours_left is not None else 0.0
            if need_w > sum(assigned.values()) and sum(assigned.values()) < charge_w:
                assigned, full = _distribute(charge_w, items), False
        else:
            assigned = _distribute(charge_w, items)
        if grid_charge:
            # Su parte no pasa a las demas: no hace falta en otro sitio.
            assigned = {bid: (0.0 if bid in held else w) for bid, w in assigned.items()}
        rounded = {k: round(v) for k, v in assigned.items()} if full else _round_preserving_sum(assigned, charge_w)
        action = "charge"
        per_battery += [
            {"id": b.id, "name": b.name, "soc_pct": socs[b.id], "power_w": rounded[b.id],
             "capacity_wh": b.capacity_wh, "enabled": assigned[b.id] > 1,
             "note": ("ya llena: no se rellena de red" if grid_charge and b.id in held else
                      "a plena potencia" if full and assigned[b.id] > 1 else
                      "espera turno de carga" if full else "reparto por capacidad"),
             "ecoflow_source": b.last_ecoflow_source if b.source == "ecoflow" else None}
            for b in available
        ]
    elif discharge_w > 0 and available:
        action = "discharge"
        for b in available:
            soc_wh = socs[b.id] / 100 * b.capacity_wh
            min_soc_wh = b.min_soc_pct / 100 * b.capacity_wh
            has_margin = (soc_wh - min_soc_wh) > 0
            is_full = socs[b.id] >= b.max_soc_pct
            blocked = is_full and pv_surplus_w > 0
            if blocked:
                power_w, enabled, note = 0, False, "bloqueada: llena y con excedente solar (evitar autodescarga)"
            elif has_margin:
                power_w, enabled, note = round(b.max_discharge_w), True, "limite al maximo declarado"
            else:
                power_w, enabled, note = 0, False, "sin margen (al minimo)"
            per_battery.append({"id": b.id, "name": b.name, "soc_pct": socs[b.id], "power_w": power_w,
                                 "capacity_wh": b.capacity_wh, "enabled": enabled, "note": note,
                                 "ecoflow_source": b.last_ecoflow_source if b.source == "ecoflow" else None})
    else:
        action = "idle"
        per_battery += [
            {"id": b.id, "name": b.name, "soc_pct": socs[b.id], "power_w": 0, "capacity_wh": b.capacity_wh,
             "enabled": False, "note": "sin accion",
             "ecoflow_source": b.last_ecoflow_source if b.source == "ecoflow" else None}
            for b in available
        ]

    return {"action": action, "per_battery": per_battery}


def effective_max_discharge_w(batteries: list) -> float:
    """Potencia de descarga que de verdad puede dar el conjunto. Las unidades
    STREAM de un mismo grupo comparten UNA tarea de descarga con UN limite (el
    del fabricante, 1200 W), asi que un grupo aporta el mayor limite de sus
    unidades, no la suma. BUG REAL (1-nov): se sumaban las cuatro (4800 W)
    con el grupo dando 1200; con la Ultra X en un grupo propio son 2400. Cada
    bateria que no es EcoFlow (o EcoFlow sin grupo conocido) suma lo suyo."""
    total = 0.0
    members: dict[str, list] = {}
    for b in batteries:
        key = _ecoflow_group_key(b)
        if key is None:
            total += b.max_discharge_w
        else:
            members.setdefault(key, []).append(b)
    for key, units in members.items():
        # El limite del grupo: el que informa su unidad principal; si no, el
        # mayor declarado. Nunca mas que la suma de sus unidades.
        main = next((u for u in units if u.ecoflow_sn and u.ecoflow_sn == key and u.ecoflow_max_out_w), None)
        cap = float(main.ecoflow_max_out_w) if main else max(u.max_discharge_w for u in units)
        total += min(cap, sum(u.max_discharge_w for u in units))
    return total


def _ecoflow_group_key(b: Battery) -> str | None:
    """Grupo EcoFlow (unidades STREAM enlazadas) al que pertenece la bateria, o
    None si no es EcoFlow o no se conoce su grupo."""
    if b.source != "ecoflow":
        return None
    return b.ecoflow_main_sn or None


def _ecoflow_group_plan(batteries: list[Battery], distribution: dict) -> dict[str, dict]:
    """Que hace cada GRUPO EcoFlow este ciclo.

    Las unidades STREAM enlazadas comparten UNA tarea de carga y UNA de
    descarga (comprobado contra el equipo real: las cuatro unidades devuelven
    el mismo `discharging_power_limit` y el mismo `charging_task_enabled`). De
    todo lo que manda `execute()`, solo el limite de potencia de CARGA es de
    cada unidad; el interruptor de la tarea de carga, el de la de descarga y el
    limite de descarga son del grupo entero.

    Devuelve, por grupo: `charging` (alguna unidad tiene que cargar) y
    `discharge_limit_w` (el mayor limite entre las unidades que pueden
    descargar; 0 si ninguna puede).
    """
    by_id = {b.id: b for b in batteries}
    action = distribution["action"]
    groups: dict[str, dict] = {}
    for entry in distribution["per_battery"]:
        b = by_id.get(entry["id"])
        key = _ecoflow_group_key(b) if b is not None else None
        if key is None or entry["soc_pct"] is None:
            continue
        g = groups.setdefault(key, {"charging": False, "discharge_limit_w": 0})
        if action == "charge" and entry["enabled"]:
            g["charging"] = True
        elif action == "discharge" and entry["enabled"]:
            g["discharge_limit_w"] = max(g["discharge_limit_w"], round(entry["power_w"]))
    return groups


# Cada grupo recibe sus ordenes en su propio hilo y el ciclo no espera mas de esto:
# una bateria que no contesta (40 s por Bluetooth) no retrasa a las demas ni al plan.
SEND_WAIT_SECONDS = 10.0
_sending_groups: set[str] = set()       # con una orden del plan aun sin contestar
_sending_lock = threading.Lock()


def _launch(fn, name: str) -> threading.Thread:
    t = threading.Thread(target=fn, name=f"plan-{name}", daemon=True)
    t.start()
    return t


def _wait_sent(threads: list, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))


def _send_all(pending: dict[str, list], now: datetime) -> dict[int, str]:
    """Manda las ordenes de cada grupo (en paralelo entre grupos, en orden dentro de
    cada uno). Devuelve lo que hay que añadir a cada linea del registro."""
    notes: dict[int, str] = {}
    finished: set[int] = set()

    def run(key: str, orders: list) -> None:
        try:
            for battery_id, signature, apply, on_result, index in orders:
                try:
                    apply()
                    _note_command(battery_id, signature, now)
                    if on_result:
                        on_result(True)
                except Exception as e:
                    # Un envio a medias deja el equipo en un estado que ya no
                    # es el de la ultima orden anotada: se olvida para que el
                    # proximo ciclo la reenvie en vez de omitirla.
                    _last_command.pop(battery_id, None)
                    if on_result:
                        on_result(False)
                    notes[index] = f" — AVISO: no se pudo aplicar en Home Assistant ({e})"
                finished.add(index)
        finally:
            with _sending_lock:
                _sending_groups.discard(key)

    threads = []
    for key, orders in pending.items():
        with _sending_lock:
            busy = key in _sending_groups
            _sending_groups.add(key)
        if busy:
            for order in orders:
                notes[order[4]] = " [la orden anterior sigue sin contestar: se manda en cuanto acabe]"
                finished.add(order[4])
            continue
        threads.append(_launch(lambda key=key, orders=orders: run(key, orders), key))
    _wait_sent(threads, SEND_WAIT_SECONDS)
    out = dict(notes)
    for orders in pending.values():
        for order in orders:
            if order[4] not in finished:
                out[order[4]] = " [mandada, sin contestar todavia]"
    return out


def execute(batteries: list[Battery], distribution: dict, dry_run: bool = True,
            semi_hold_ids: set[str] | frozenset = frozenset(),
            bypass_ids: set[str] | frozenset = frozenset()) -> list[str]:
    """
    Aplica la distribucion a HA. En dry_run solo devuelve lo que HARIA.

    Cada bateria se manda por separado, envuelta en su propio try/except:
    un timeout o fallo puntual hablando con HA para UNA bateria no debe
    impedir que se les mande la orden al resto, ni tumbar el ciclo entero
    (la proxima pasada, 60s despues, ya lo reintenta solo). El aviso queda
    en el log de esa bateria en vez de desaparecer en una excepcion.
    """
    log_lines = []
    action = distribution["action"]
    by_id = {b.id: b for b in batteries}
    now = datetime.now(timezone.utc)
    groups = _ecoflow_group_plan(batteries, distribution)
    pending: dict[str, list] = {}       # grupo -> [(bateria, firma, envio, aviso, linea)]

    for entry in distribution["per_battery"]:
        b = by_id[entry["id"]]
        power = entry["power_w"]
        soc_txt = f"{entry['soc_pct']:.1f}%" if entry["soc_pct"] is not None else "N/D"

        if entry["soc_pct"] is None:
            line = f"[{b.name}] OMITIDA — {entry['note']}"
            first_seen = _soc_unavailable_since.setdefault(b.id, now)
            sin_soc_s = (now - first_seen).total_seconds()
            if sin_soc_s >= SOC_UNAVAILABLE_SAFE_STOP_SECONDS:
                line += f" — sin SOC desde hace {int(sin_soc_s // 60)} min: carga cortada por seguridad"
                signature = ("safe_stop",)
                failed_at = _safe_stop_failed_at.get(b.id)
                retry_ok = failed_at is None or (now - failed_at).total_seconds() >= SAFE_STOP_RETRY_SECONDS
                if not dry_run and retry_ok and _command_send_allowed(b.id, signature, now, refresh_seconds=COMMAND_REFRESH_SECONDS):
                    def stopped(ok, bid=b.id):
                        if ok:
                            _safe_stop_failed_at.pop(bid, None)
                        else:
                            _safe_stop_failed_at[bid] = now
                    pending.setdefault(_ecoflow_group_key(b) or b.id, []).append(
                        (b.id, signature, lambda b=b: _safe_stop_charge(b), stopped, len(log_lines)))
            log_lines.append(("[SIMULACION] " if dry_run else "") + line)
            continue
        _soc_unavailable_since.pop(b.id, None)
        _safe_stop_failed_at.pop(b.id, None)

        # Semantica confirmada por el usuario para estos equipos (p.ej.
        # EcoFlow): cargar = switch de carga ON, switch de descarga OFF (a
        # secas); descargar = al reves. Pero "bloqueada"/"sin accion" NO es
        # "descarga OFF" sin mas: el switch de descarga se deja ACTIVO y es
        # el LIMITE de potencia a 0 el que de verdad corta la salida — en
        # estos modelos el switch de "tarea de descarga" es solo eso, una
        # tarea, no el interruptor fisico; con el limite a 0 sin el switch
        # activo puede no aplicarse, y con el switch apagado sin más el
        # equipo puede seguir descargando igual (como un SAI) para sostener
        # la carga conectada. Confirmado en real: bateria en "sin accion"
        # seguia descargando con el switch simplemente apagado.
        #
        # Para baterias EcoFlow (source == "ecoflow") es EXACTAMENTE la
        # misma logica de 4 casos, pero "switch"="tarea programada"
        # (isEnable de la tarea de carga/descarga) y "limite" =
        # chgFromGridPowerLimited / homeNeedPowerLimited, mandados por
        # BLE, Cloud o ambos segun `ecoflow_mode` (ver
        # `Battery.ecoflow_set_charging_task`/`ecoflow_set_discharging_task`)
        # — nunca se mezclan entidades de HA con comandos EcoFlow para la
        # misma bateria.
        is_ecoflow = b.source == "ecoflow"
        # BUG REAL: cada bateria mandaba su orden como si la tarea fuera suya,
        # pero en un grupo EcoFlow el interruptor de la tarea de carga y el
        # limite de descarga son COMUNES (ver `_ecoflow_group_plan`). Una
        # unidad que se llenaba antes que las demas recibia "sin accion" y eso
        # apagaba la carga de TODO el grupo; una al minimo ponia el limite de
        # descarga de todas a 0. Quien ganaba dependia del orden de la lista.
        # Ahora lo comun se decide una vez por grupo y cada unidad solo ajusta
        # por su cuenta lo que de verdad es suyo (su limite de carga).
        group = groups.get(_ecoflow_group_key(b)) if is_ecoflow else None

        if group and group["charging"] and not (action == "charge" and entry["enabled"]):
            signature = ("charge_hold",)
            line = f"[{b.name}] sin carga propia, el grupo sigue cargando: limite de carga a 0 W (SOC {soc_txt})"

            def apply(b=b):
                if not b.ecoflow_set_charging_task(power_limit_w=0):
                    raise RuntimeError("EcoFlow no confirmo el limite de carga a 0")
        elif b.id in semi_hold_ids and not (action == "charge" and entry["enabled"]):
            # EcoFlow en semiautomatico que el seguimiento de carga no esta
            # controlando (no se ve por Bluetooth, sin SOC, seguimiento apagado):
            # con la tarea de descarga activa entregaria su carga base, la que
            # tuviera (1200 W de fabrica al crear un grupo, 2-nov), sin nadie que
            # la ajuste a la casa. Cargar si puede (su limite si se respeta).
            # Lo demas: carga base a 0 y la tarea de descarga ACTIVA a 0 W
            # (peticion del usuario, 26-nov: "descarga a 0 W", nunca sin tarea;
            # asi el seguimiento la retoma sin tener que rehacer tareas).
            # CAMBIO 11-dic (criterio del usuario: standby = carga OFF + descarga
            # ACTIVA a 0 W, siempre): antes, si la carga base a 0 no se confirmaba
            # (Bluetooth caido: la carga base solo existe por BLE) se DESACTIVABA
            # la descarga, y sin tarea de descarga la STREAM vuelve a su
            # autoconsumo y descarga igual. Ahora carga off y descarga a 0 W van
            # siempre (por la nube si no hay Bluetooth): el limite de 0 W corta
            # tambien la carga base que tuviera puesta.
            signature = ("semi_hold",)
            line = (f"[{b.name}] semiautomatico sin seguimiento: standby, descarga a 0 W "
                    f"(carga desactivada, SOC {soc_txt})")

            def apply(b=b):
                ok_off = b.ecoflow_set_charging_task(enable=False)
                ok_dis = b.ecoflow_set_discharging_task(enable=True, power_limit_w=0)
                try:
                    # Solo por Bluetooth; si no se confirma no es fallo del standby
                    # (el limite a 0 W ya corta la salida) y se repite al refrescar.
                    b.ecoflow_set_base_load(0)
                except Exception:
                    pass
                if not (ok_off and ok_dis):
                    raise RuntimeError("EcoFlow no confirmo el standby (carga off, descarga a 0 W)")
        elif group and group["discharge_limit_w"] > 0 and not entry["enabled"]:
            limit = group["discharge_limit_w"]
            signature = ("discharge_group", limit)
            line = (f"[{b.name}] el grupo descarga, limite comun {limit:.0f} W "
                    f"({entry['note']}: su propio minimo lo aplica el equipo, SOC {soc_txt})")

            def apply(b=b, limit=limit):
                ok_off = b.ecoflow_set_charging_task(enable=False)
                ok_on = b.ecoflow_set_discharging_task(enable=True, power_limit_w=limit)
                if not (ok_off and ok_on):
                    raise RuntimeError("EcoFlow no confirmo el comando de descarga")
        elif action == "charge" and entry["enabled"]:
            signature = ("charge", round(power))
            line = f"[{b.name}] CARGAR a {power:.0f} W ({entry['note']}, SOC {soc_txt})"
            if is_ecoflow:
                def apply(b=b, power=power):
                    ok_off = b.ecoflow_set_discharging_task(enable=False)
                    # El SOC objetivo del equipo se lleva al maximo configurado:
                    # con el 95 % puesto en la app (Ultra X y Despacho, 2-nov) se
                    # paraban antes y el plan contaba con llegar al 100 %.
                    ok_on = b.ecoflow_set_charging_task(enable=True, power_limit_w=power, target_soc=b.max_soc_pct)
                    if not (ok_off and ok_on):
                        raise RuntimeError("EcoFlow no confirmo el comando de carga")
            else:
                def apply(b=b, power=power):
                    ha_client.turn_off(b.discharge_switch)
                    ha_client.turn_on(b.charge_switch)
                    if b.charge_power_limit_entity:
                        ha_client.set_number(b.charge_power_limit_entity, power)
        elif action == "discharge" and entry["enabled"]:
            if group:
                power = group["discharge_limit_w"]   # limite comun del grupo (ver arriba)
            signature = ("discharge", round(power))
            line = f"[{b.name}] DESCARGA activada, limite {power:.0f} W ({entry['note']}, SOC {soc_txt})"
            if is_ecoflow:
                def apply(b=b, power=power):
                    ok_off = b.ecoflow_set_charging_task(enable=False)
                    ok_on = b.ecoflow_set_discharging_task(enable=True, power_limit_w=power)
                    if not (ok_off and ok_on):
                        raise RuntimeError("EcoFlow no confirmo el comando de descarga")
            else:
                def apply(b=b, power=power):
                    ha_client.turn_off(b.charge_switch)
                    ha_client.turn_on(b.discharge_switch)
                    if b.discharge_power_limit_entity:
                        ha_client.set_number(b.discharge_power_limit_entity, power)
        elif action == "discharge" and not entry["enabled"]:
            signature = ("discharge_blocked",)
            line = f"[{b.name}] descarga BLOQUEADA a 0W ({entry['note']}, SOC {soc_txt})"
            # Misma exclusividad que la rama "sin accion" de abajo: bloquear
            # la descarga no debe dejar la carga activa de una orden previa
            # (p.ej. si el ciclo anterior estaba cargando y este bloquea la
            # descarga por bateria llena + excedente, sin esto la tarea/switch
            # de carga seguia encendida sin que nada la desactivara).
            if is_ecoflow:
                def apply(b=b):
                    ok_off = b.ecoflow_set_charging_task(enable=False)
                    ok_on = b.ecoflow_set_discharging_task(enable=True, power_limit_w=0)
                    if not (ok_off and ok_on):
                        raise RuntimeError("EcoFlow no confirmo el bloqueo de descarga")
            else:
                def apply(b=b):
                    ha_client.turn_off(b.charge_switch)
                    if b.discharge_power_limit_entity:
                        ha_client.turn_on(b.discharge_switch)
                        ha_client.set_number(b.discharge_power_limit_entity, 0)
                    else:
                        ha_client.turn_off(b.discharge_switch)
        elif is_ecoflow and (action == "charge" or (action == "idle" and b.id in bypass_ids)):
            # 31-dic (medido en la EF-60999 y la del Despacho): con la descarga activa a
            # 0 W el limite corta lo que va a la casa, pero sus enchufes salen de la
            # bateria (8-12 y 4-7 puntos por hora en llano). Con la descarga fuera y la
            # carga activa a 0 W hacen bypass: salen de la red y la bateria no se mueve.
            signature = ("bypass",)
            line = f"[{b.name}] enchufes de la red: carga activa a 0 W, descarga desactivada (SOC {soc_txt})"

            def apply(b=b):
                ok_off = b.ecoflow_set_discharging_task(enable=False)
                ok_on = b.ecoflow_set_charging_task(enable=True, power_limit_w=0, target_soc=b.max_soc_pct)
                if not (ok_off and ok_on):
                    raise RuntimeError("EcoFlow no confirmo el paso de los enchufes a la red")
        else:
            signature = ("none",)
            line = f"[{b.name}] sin accion (SOC {soc_txt})"
            if is_ecoflow:
                def apply(b=b):
                    ok_off = b.ecoflow_set_charging_task(enable=False)
                    ok_on = b.ecoflow_set_discharging_task(enable=True, power_limit_w=0)
                    if not (ok_off and ok_on):
                        raise RuntimeError("EcoFlow no confirmo el limite de descarga a 0")
            else:
                def apply(b=b):
                    ha_client.turn_off(b.charge_switch)
                    if b.discharge_power_limit_entity:
                        ha_client.turn_on(b.discharge_switch)
                        ha_client.set_number(b.discharge_power_limit_entity, 0)
                    else:
                        ha_client.turn_off(b.discharge_switch)

        if not dry_run:
            if _command_send_allowed(b.id, signature, now, refresh_seconds=COMMAND_REFRESH_SECONDS):
                pending.setdefault(_ecoflow_group_key(b) or b.id, []).append(
                    (b.id, signature, apply, None, len(log_lines)))
            else:
                line += " [misma orden ya enviada hace poco, omitida]"

        log_lines.append(("[SIMULACION] " if dry_run else "") + line)

    for index, note in _send_all(pending, now).items():
        log_lines[index] += note
    return log_lines

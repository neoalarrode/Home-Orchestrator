"""
Estado en tiempo de ejecucion de las cargas diferibles — no es configuracion
del usuario (eso vive en config_store.py junto a baterias y paneles), es lo
que la app va decidiendo y midiendo sola:

  - "schedules": la ventana horaria decidida para cada carga, segun su
    frecuencia (ver deferrable_scheduler.py).
  - "sessions": mientras esta encendida, va acumulando la energia real
    medida por su sensor de potencia (si lo tiene); al apagarse, esa
    energia pasa a un historico corto que sirve para estimar el consumo
    tipico de la carga sin que el usuario tenga que indicarlo a mano.
    Tambien lleva la cuenta de ciclos seguidos sin excedente solar, para
    poder interrumpir antes de tiempo las cargas marcadas como
    interrumpibles sin reaccionar a un bache de un solo ciclo.
"""

from __future__ import annotations

import os
import statistics
import threading

import json_store
from datetime import datetime

DEFERRABLE_PATH = os.environ.get("DEFERRABLE_PATH", "/data/deferrable.json")
MAX_SESSIONS = 12  # activaciones pasadas guardadas, para la mediana de energia

# Mismo motivo y mismo valor que ENERGY_ACCUMULATE_MAX_GAP_SECONDS en main.py
# (energia de baterias): tope duro al integrar potencia * tiempo real
# transcurrido, para no inventar energia sobre un hueco largo sin ciclos
# (p.ej. tras un reinicio del addon con una sesion que se habia quedado
# "activa" en disco).
MAX_ACCUMULATE_GAP_SECONDS = 300

# BUG REAL, confirmado en produccion: una activacion registro 5406.9
# minutos (90 horas) de duracion para el Lavavajillas -- con solo 311 Wh
# medidos en todo ese tiempo (~3.4W de media, consumo de reposo, no de un
# ciclo de lavado de verdad). `end_session` no comprobaba la duracion en
# absoluto, solo que la energia fuera > 1 Wh -- una sola muestra asi
# contamina para siempre la mediana que usa `get_estimated_duration_hours`
# (con una unica muestra en el historico, la mediana ES esa muestra). Ni
# una lavadora ni un lavavajillas tienen un programa de mas de unas pocas
# horas; una activacion mas larga que esto no es un ciclo real, es una
# ventana que nunca se cerro bien (p.ej. tras un reinicio del addon con
# una sesion que se quedo "activa" en disco).
MAX_PLAUSIBLE_SESSION_MINUTES = 360  # 6h, generoso para cualquier programa domestico real

_lock = threading.RLock()


NEW_PROGRAM_GAP_SECONDS = 900   # mas parada que cualquier pausa: lo siguiente es otro programa


def _default_session() -> dict:
    return {
        "active_since": None, "active_energy_wh": 0.0, "no_surplus_streak": 0,
        # Marca de tiempo REAL del ultimo accumulate_session_energy() de
        # esta sesion — ver esa funcion. Necesaria para integrar potencia
        # * tiempo REALMENTE transcurrido entre ciclos, no un "cycle_hours"
        # nominal que asume que run_cycle() se ejecuta siempre cada
        # cycle_seconds exactos (no es cierto con el ciclo reactivo, ver
        # el comentario homologo en main.py sobre la energia de baterias
        # — este mismo fallo, ya corregido ahi, seguia sin corregir aqui).
        "last_accumulate_ts": None,
        # "history_wh"/"history_minutes" van EMPAREJADAS indice a indice: la
        # energia y la duracion de la misma activacion pasada — la duracion
        # sirve para que una carga NO interrumpible (p.ej. una lavadora) vea
        # crecer sola su ventana programada hasta cubrir lo que de verdad
        # tarda su programa, en vez de cortarla a medias por una duracion
        # configurada a mano demasiado corta. Una carga interrumpible
        # (p.ej. un termo, que enciende y apaga solo segun necesita calentar
        # mientras nuestro switch se lo permite) no depende de esto: puede
        # cortarse en cualquier momento sin problema.
        "history_wh": [], "history_minutes": [], "history_rev": HISTORY_REV,
    }


HISTORY_REV = 2
# Por debajo de esta media, y sin haberlo visto trabajar, es el reposo del aparato.
STANDBY_W = 10.0


def _default() -> dict:
    return {"schedules": {}, "sessions": {}}


def _load() -> dict:
    data = json_store.load(DEFERRABLE_PATH)
    if not isinstance(data, dict):
        return _default()
    data.setdefault("schedules", {})
    data.setdefault("sessions", {})
    for sess in data["sessions"].values():
        # Las muestras anteriores a HISTORY_REV se midieron mal (programas
        # cortados o cogidos a medias: el lavavajillas "gastaba" 88 Wh, cuando
        # gasta ~1.000). Se descartan una vez y se vuelve a aprender.
        if isinstance(sess, dict) and sess.get("history_rev") != HISTORY_REV:
            sess["history_wh"], sess["history_minutes"] = [], []
            sess["history_rev"] = HISTORY_REV
    return data


def _save(data: dict) -> None:
    # Copia en memoria + volcado a disco diferido y atomico: ver json_store.py
    # (este fichero se reescribia entero en cada ciclo de planificacion).
    json_store.save(DEFERRABLE_PATH, data)


def get_schedule(load_id: str) -> dict | None:
    return _load()["schedules"].get(load_id)


def save_schedule(load_id: str, schedule: dict) -> None:
    # Ciclo completo lectura-modificacion-escritura bajo el mismo lock --
    # ver el mismo arreglo en lifetime_store.accumulate.
    with _lock:
        data = _load()
        if data["schedules"].get(load_id) == schedule:
            return  # misma ventana que ya estaba guardada: nada que escribir
        data["schedules"][load_id] = schedule
        _save(data)


def clear_load(load_id: str) -> None:
    """Al borrar una carga diferible desde la interfaz, limpiar tambien su estado guardado."""
    with _lock:
        data = _load()
        data["schedules"].pop(load_id, None)
        data["sessions"].pop(load_id, None)
        _save(data)


def truncate_occurrence_now(load_id: str, now: datetime) -> None:
    """
    Corta en seco la ventana que este activa ahora mismo — interrupcion
    anticipada de una carga interrumpible cuando el excedente solar que la
    justificaba ya no esta. Su fin pasa a ser ahora mismo, asi que en el
    resto de ciclos deja de estar "en ventana" sin tener que recalcular
    todo el dia.
    """
    with _lock:
        data = _load()
        schedule = data["schedules"].get(load_id)
        if not schedule:
            return
        for occ in schedule.get("occurrences", []):
            start, end = datetime.fromisoformat(occ["start"]), datetime.fromisoformat(occ["end"])
            if start <= now < end:
                occ["end"] = now.isoformat()
                occ["interrupted"] = True
        _save(data)


def mark_ran(load_id: str, now: datetime) -> None:
    """La ventana activa ya no cuenta como perdida: la carga se ha encendido (o el
    usuario la tiene desactivada a proposito). Ver deferrable_scheduler._missed."""
    with _lock:
        data = _load()
        changed = False
        for occ in (data["schedules"].get(load_id) or {}).get("occurrences", []):
            if occ.get("ran") is False and \
                    datetime.fromisoformat(occ["start"]) <= now < datetime.fromisoformat(occ["end"]):
                occ["ran"] = changed = True
        if changed:
            _save(data)


def seconds_without_surplus(load_id: str, has_surplus: bool, now: datetime) -> float:
    """Segundos SEGUIDOS que esta carga lleva sin el excedente solar que
    justificaba su ventana (0 si ahora mismo lo hay).

    Antes se contaba en CICLOS (`record_no_surplus_streak`, 2 seguidos), pensado
    para un ciclo por minuto: con el ciclo reactivo (~2 por segundo) una nube de
    un segundo cortaba la carga. El tiempo real no depende del ritmo del ciclo.
    """
    with _lock:
        data = _load()
        sess = data["sessions"].setdefault(load_id, _default_session())
        since = sess.get("no_surplus_since")
        if has_surplus:
            if since is None and not sess.get("no_surplus_streak"):
                return 0.0  # nada que cambiar: no se reescribe el fichero
            sess["no_surplus_since"] = None
            sess["no_surplus_streak"] = 0
            _save(data)
            return 0.0
        if since is None:
            sess["no_surplus_since"] = now.isoformat()
            _save(data)
            return 0.0
        try:
            return max(0.0, (now - datetime.fromisoformat(since)).total_seconds())
        except (TypeError, ValueError):
            sess["no_surplus_since"] = now.isoformat()
            _save(data)
            return 0.0


def record_session_start(load_id: str, now: datetime, already_running: bool = False) -> None:
    """`already_running`: el aparato ya estaba trabajando al abrirse la ventana
    (lo habia puesto el usuario). No es una activacion de la app."""
    with _lock:
        data = _load()
        sess = data["sessions"].setdefault(load_id, _default_session())
        if sess.get("active_since") is None:
            sess["active_since"] = now.isoformat()
            sess["active_energy_wh"] = 0.0
            sess["last_accumulate_ts"] = now.isoformat()
            sess["last_running_at"] = None
            sess["first_running_at"] = None
            sess["already_running"] = already_running
            _save(data)  # solo al EMPEZAR la sesion, no en cada ciclo que sigue activa


def accumulate_session_energy(load_id: str, power_w: float, now: datetime) -> None:
    """
    Integra potencia (W) * tiempo REAL transcurrido desde la ultima llamada
    (no un "cycle_hours" nominal fijo — con el ciclo reactivo, run_cycle()
    puede ejecutarse mucho mas a menudo que cycle_seconds, y multiplicar
    por el nominal en cada ejecucion reactiva contaba energia de mas cada
    vez; mismo fallo que ya se corrigio para la energia de baterias, ver
    el comentario homologo en main.py). El primer tick de una sesion nueva
    (last_accumulate_ts == active_since, puesto por record_session_start)
    integra 0 Wh -- correcto, todavia no ha pasado tiempo real.
    """
    with _lock:
        data = _load()
        sess = data["sessions"].setdefault(load_id, _default_session())
        if sess.get("active_since") is None:
            return
        last_ts = sess.get("last_accumulate_ts")
        if last_ts is not None:
            elapsed_h = min((now - datetime.fromisoformat(last_ts)).total_seconds(), MAX_ACCUMULATE_GAP_SECONDS) / 3600
            if elapsed_h > 0:
                sess["active_energy_wh"] = sess.get("active_energy_wh", 0.0) + power_w * elapsed_h
        sess["last_accumulate_ts"] = now.isoformat()
        _save(data)


def mark_running(load_id: str, now: datetime) -> None:
    """El aparato esta consumiendo de verdad ahora mismo (ver
    deferrable_exec.PROGRAM_PAUSE_SECONDS). Se guarda como mucho cada 30 s."""
    with _lock:
        data = _load()
        sess = data["sessions"].get(load_id)
        if not sess or sess.get("active_since") is None:
            return
        if not sess.get("first_running_at"):
            # Primer consumo de verdad: el aparato puede ponerse en marcha horas
            # despues de abrirse la ventana (ver deferrable_exec).
            sess["first_running_at"] = now.isoformat() if not sess.get("last_running_at") else sess["active_since"]
        last = sess.get("last_running_at")
        if last is not None and (now - datetime.fromisoformat(last)).total_seconds() > NEW_PROGRAM_GAP_SECONDS:
            sess["first_running_at"] = now.isoformat()   # ha empezado otro programa
        if last is not None and 0 <= (now - datetime.fromisoformat(last)).total_seconds() < 30:
            return
        sess["last_running_at"] = now.isoformat()
        _save(data)


def end_session(load_id: str, now: datetime) -> float | None:
    """Cierra la sesion activa (si la habia) y devuelve la energia medida —
    None si no habia ninguna sesion en curso (nada que cerrar)."""
    with _lock:
        data = _load()
        sess = data["sessions"].get(load_id)
        if not sess or sess.get("active_since") is None:
            return None
        energy = sess.get("active_energy_wh", 0.0)
        started = datetime.fromisoformat(sess["active_since"])
        # Lo que duro el programa: hasta su ultimo consumo, no hasta que se
        # confirmo que habia acabado.
        ended = now
        if sess.get("last_running_at"):
            ended = min(now, datetime.fromisoformat(sess["last_running_at"]))
        first = sess.get("first_running_at")
        began = max(started, datetime.fromisoformat(first)) if first else started
        duration_min = max(0.0, (ended - began).total_seconds() / 60)
        sess["active_since"] = None
        sess["active_energy_wh"] = 0.0
        sess["no_surplus_streak"] = 0
        sess["no_surplus_since"] = None
        sess["last_accumulate_ts"] = None
        worked = bool(sess.get("last_running_at"))
        sess["last_running_at"] = None
        sess["first_running_at"] = None
        partial = bool(sess.pop("already_running", False))
        total_min = max((now - started).total_seconds() / 60, 1e-6)
        standby = not worked and energy / (total_min / 60) < STANDBY_W
        # `energy > 1` ignora sesiones vacias/ruido de sensor; el tope de
        # duracion ignora una ventana que nunca se cerro a tiempo -- ver
        # MAX_PLAUSIBLE_SESSION_MINUTES. Ambos deben cumplirse para que la
        # muestra sea real y merezca entrar en el historico.
        # Ni una cogida a medias (faltaria el principio) ni una en que solo se midio
        # el reposo (ventana sin nadie que pusiera el aparato).
        if not partial and not standby and energy > 1 and duration_min <= MAX_PLAUSIBLE_SESSION_MINUTES:
            history_wh = sess.setdefault("history_wh", [])
            history_min = sess.setdefault("history_minutes", [])
            history_wh.append(round(energy))
            history_min.append(round(duration_min, 1))
            sess["history_wh"] = history_wh[-MAX_SESSIONS:]
            sess["history_minutes"] = history_min[-MAX_SESSIONS:]
        _save(data)
        return energy


def set_off_pending(load_id: str, tries: int | None) -> None:
    """Apagado sin confirmar (ver deferrable_exec.OFF_RETRY_SECONDS): cuantas
    ordenes ha aceptado ya HA; None = nada pendiente. En disco: sobrevive a un reinicio."""
    with _lock:
        data = _load()
        sess = data["sessions"].get(load_id)
        if sess is None or sess.get("off_pending") == tries:
            return
        sess["off_pending"] = tries
        _save(data)


def get_estimated_energy_wh(load_id: str) -> float | None:
    """Mediana de las ultimas activaciones medidas — None si aun no hay ninguna."""
    history = _load()["sessions"].get(load_id, {}).get("history_wh", [])
    if not history:
        return None
    return statistics.median(history)


def get_estimated_duration_hours(load_id: str) -> float | None:
    """Mediana de la duracion real de las ultimas activaciones medidas
    (desde que se enciende hasta que se apaga) — None si aun no hay
    ninguna. Sirve para que las cargas no interrumpibles reserven una
    ventana que de verdad cubra lo que tarda su programa, sin depender de
    que el usuario acierte a mano cuanto dura."""
    history_min = _load()["sessions"].get(load_id, {}).get("history_minutes", [])
    if not history_min:
        return None
    return statistics.median(history_min) / 60


def get_session_info(load_id: str) -> dict:
    return _load()["sessions"].get(load_id, _default_session())

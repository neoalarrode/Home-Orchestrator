"""
Aplica la decision de las cargas diferibles (ver deferrable_scheduler.py):
enciende el switch si "ahora" cae dentro de alguna ventana programada, lo
apaga si no.

Ademas:
  - Integra la potencia de su sensor de consumo (si lo tiene) mientras esta
    encendida, para ir estimando cuanta energia gasta de verdad cada
    activacion — asi el usuario no tiene que indicarlo a mano si no quiere
    (ver deferrable_store.get_estimated_energy_wh).
  - Si esta marcada como "interrumpible" (p.ej. un termo electrico, que no
    pasa nada por pararlo a medias) y su ventana era por excedente solar,
    comprueba cada ciclo si ese excedente sigue existiendo de verdad; si
    desaparece durante un par de minutos seguidos, la apaga antes de tiempo. Las que NO
    son interrumpibles (p.ej. una lavadora, que no se debe cortar a medio
    programa) se quedan encendidas toda su ventana pase lo que pase.
  - Devuelve cuanta potencia se espera que esten consumiendo AHORA MISMO
    las cargas activas, para que el detector de anomalias de consumo no
    confunda una carga que la propia app acaba de encender con un consumo
    fuera de lo normal.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime

import deferrable_store
import ha_client

# Tiempo SEGUIDO sin excedente antes de cortar una carga interrumpible (antes se
# contaba en ciclos -- 2 seguidos --, que con el ciclo reactivo era un segundo).
INTERRUPT_CONFIRM_SECONDS = 120

# El `turn_on` del switch se reafirma como mucho cada tanto mientras dura la
# ventana: antes se mandaba en CADA ciclo (~2 llamadas de servicio por segundo
# a Home Assistant durante toda la ventana, para dejar encendido lo que ya lo
# estaba).
SWITCH_REASSERT_SECONDS = 60
_last_turn_on: dict[str, datetime] = {}

# BUG REAL (2-nov): el lavavajillas apuntaba a `switch.lavavajillas` y
# `sensor.lavavajillas_consumo_actual`, que ya no existen en HA (ahora `_2` y
# `_potencia`). La carga decia "ENCENDIDA"/"apagada" sin mover nada y sin un
# solo aviso. Se comprueba que existan y se avisa (como mucho cada 6 h).
log = logging.getLogger("deferrable_exec")
MISSING_ENTITY_WARN_SECONDS = 6 * 3600
_missing_warned_at: dict[str, float] = {}


# BUG (simulacion 28-dic): el apagado al cerrar la ventana se mandaba UNA vez. Si HA
# o el enchufe no respondian justo entonces, en el ciclo siguiente se tomaba por
# "encendida a mano" y se quedaba encendida sin limite. Se repite cada tanto hasta
# verla apagada; si HA acepta OFF_MAX_TRIES ordenes con el enchufe a la vista y
# sigue encendida, se deja y se avisa.
OFF_RETRY_SECONDS = 10
OFF_MAX_TRIES = 6
_last_off_at: dict[str, datetime] = {}


def _confirm_off(load_id: str, name: str, switch: str, now: datetime) -> str | None:
    """Sigue con un apagado sin confirmar. Devuelve que contar, o None si no lo hay."""
    tries = deferrable_store.get_session_info(load_id).get("off_pending")
    if tries is None:
        return None
    try:
        state = ha_client.get_state(switch)["state"]
    except Exception:
        return "apagado pendiente: Home Assistant no responde"
    if state == "off":
        deferrable_store.set_off_pending(load_id, None)
        return None
    last = _last_off_at.get(load_id)
    if last is not None and 0 <= (now - last).total_seconds() < OFF_RETRY_SECONDS:
        return "apagado pendiente de confirmar"
    if tries >= OFF_MAX_TRIES:
        deferrable_store.set_off_pending(load_id, None)
        log.warning("[%s] no se apaga: %s sigue en '%s' tras %d ordenes", name, switch, state, tries)
        return "AVISO: no se ha podido apagar"
    _last_off_at[load_id] = now
    try:
        ha_client.turn_off(switch)
        if state == "on":            # sin conexion no cuenta: se insiste hasta que vuelva
            deferrable_store.set_off_pending(load_id, tries + 1)
    except Exception as e:
        return f"apagado pendiente ({e})"
    return "se repite la orden de apagar"


def _missing_entities(load: dict) -> list[str]:
    missing = []
    for key in ("switch_entity", "power_sensor"):
        entity_id = load.get(key)
        if not entity_id:
            continue
        try:
            ha_client.get_state(entity_id)
        except ha_client.HAError as e:
            if "no encontrada" in str(e):
                missing.append(entity_id)
        except Exception:
            pass  # HA sin responder ahora: no es lo mismo que no existir
    return missing

# BUG REAL DE SEGURIDAD, confirmado por fuzzing adversarial: hasta ahora,
# cuando la ventana ESTIMADA de una carga terminaba, `execute()` apagaba el
# switch sin comprobar el flag `interruptible` en absoluto -- la unica
# proteccion para una carga NO interrumpible (p.ej. una lavadora) era que
# `deferrable_scheduler` calculase una ventana suficientemente larga, nunca
# nada en el propio apagado. Si la duracion estimada (mediana de
# activaciones pasadas, ver deferrable_store) se queda corta -- carga
# recien dada de alta con poco historico, o un programa real mas largo que
# de costumbre -- la app corta la corriente a mitad de un ciclo de verdad,
# justo lo que "no interrumpible" promete no hacer nunca. Con un sensor de
# potencia declarado, un consumo por encima de este umbral significa que
# el electrodomestico sigue trabajando de verdad (reposo/standby de un
# programa de lavado real esta muy por debajo de esto) -- se prorroga la
# ventana en vez de cortar, acotado por
# deferrable_store.MAX_PLAUSIBLE_SESSION_MINUTES (mismo tope que ya usa el
# propio store para no aprender de una sesion que nunca se cerro bien):
# pasado ese tope se corta igual, tratandolo como "algo va mal" en vez de
# sostener la carga encendida para siempre.
NOT_INTERRUPTIBLE_STILL_RUNNING_W = 50.0
# Un programa hace PAUSAS (remojo, desague) por debajo de ese umbral. BUG REAL
# (11-dic, 01:05): el lavavajillas iba por 2 h 22 min de un programa de 3 h 20 y
# se le corto la corriente en una pausa de segundos. Pausas medidas: hasta ~4
# min. Solo ha terminado cuando lleva este tiempo SEGUIDO sin consumir.
# BUG REAL (1-ene, 04:24): con 900 s (15 min) se volvio a cortar un programa
# largo en una pausa de remojo/desague mas larga de lo habitual (el usuario pone
# programas de 1 h a 3 h 40 "segun cuanta suciedad hay", con pausas variables).
# La decision de "ha terminado" NO debe depender de la duracion estimada ni de
# ninguna ventana fija, solo del consumo: un programa no se para 30 min seguidos
# a mitad, y un lavavajillas terminado se queda en reposo para siempre, asi que
# cortar tras 30 min seguidos por debajo del umbral es seguro. Asimetria: cortar
# pronto arruina el lavado; esperar de mas solo cuesta unos pocos W de reposo.
# Reproducido y validado en sim/lava_pausa.py (37/150 cortes con 900 -> 0 con 1800).
PROGRAM_PAUSE_SECONDS = 1800
_no_reading_at: dict[str, datetime] = {}   # ultima vez que el enchufe no dio lectura
START_RESERVE_MIN_W = 1000.0   # la media de un programa queda muy por debajo de su resistencia


def _is_on(switch: str) -> bool:
    try:
        return ha_client.get_state(switch)["state"] == "on"
    except Exception:
        return False


def _in_any_window(now: datetime, occurrences: list[dict]) -> dict | None:
    for occ in occurrences:
        if datetime.fromisoformat(occ["start"]) <= now < datetime.fromisoformat(occ["end"]):
            return occ
    return None


def _still_running_past_window(load: dict, power_sensor: str | None, now: datetime) -> float | None:
    """Ver NOT_INTERRUPTIBLE_STILL_RUNNING_W. Devuelve la potencia en vivo
    si la carga sigue trabajando de verdad (y hay que prorrogar), o None si
    toca apagar con normalidad. Solo aplica a cargas NO interrumpibles con
    sensor de potencia declarado y con una sesion que la propia app tenia
    en marcha (`active_since` no None) -- una carga encendida a mano fuera
    de ventana no entra aqui, eso ya lo gestiona el resto de execute()."""
    if load.get("interruptible") or not power_sensor:
        return None
    session = deferrable_store.get_session_info(load["id"])
    started = session.get("active_since")
    if started is None:
        return None
    # BUG (simulacion 28-dic): el tope contaba desde que se abria la ventana. Con
    # la ventana de las 00:00 y el programa puesto a las 03:45, a las 06:00 se
    # cortaba la corriente a mitad. Cuenta desde su primer consumo.
    elapsed_min = (now - datetime.fromisoformat(session.get("first_running_at") or started)).total_seconds() / 60
    if elapsed_min >= deferrable_store.MAX_PLAUSIBLE_SESSION_MINUTES:
        return None
    live_w = ha_client.get_numeric_state(power_sensor, default=None)
    if live_w is None:
        # Enchufe sin conexion: no se sabe si ha terminado, no se corta. Y al
        # volver, la pausa se cuenta desde entonces (puede volver en una).
        _no_reading_at[load["id"]] = now
        return 0.0
    if live_w > NOT_INTERRUPTIBLE_STILL_RUNNING_W:
        deferrable_store.mark_running(load["id"], now)
        return live_w
    marks = [datetime.fromisoformat(session["last_running_at"])] if session.get("last_running_at") else []
    if marks and load["id"] in _no_reading_at:
        marks.append(_no_reading_at[load["id"]])
    if marks and (now - max(marks)).total_seconds() < PROGRAM_PAUSE_SECONDS:
        return live_w   # pausa dentro del programa
    return None


def execute(loads: list[dict], schedules: dict[str, dict], now: datetime,
            live_surplus_w: float, dry_run: bool = True, room_ready=None):
    """
    `live_surplus_w`: excedente solar real medido ahora mismo (el mismo
    numero que usa el resto del ciclo), solo se usa para decidir si cortar
    antes de tiempo una carga interrumpible.

    Ya NO recibe "cycle_hours" (el intervalo nominal configurado) — la
    energia de cada sesion se integra con el tiempo REAL transcurrido
    entre llamadas (ver deferrable_store.accumulate_session_energy), no
    con un nominal que asume que este metodo se llama siempre cada
    cycle_seconds exactos.

    Devuelve (log_lines, live_power_by_id, expected_power_now_w,
    just_completed_once_ids).
    """
    log_lines: list[str] = []
    live_power_by_id: dict[str, float] = {}
    expected_power_now_w = 0.0
    just_completed_once_ids: list[str] = []
    prefix = "[SIMULACION] " if dry_run else ""

    for load in loads:
        if not load.get("enabled", True):
            deferrable_store.mark_ran(load["id"], now)   # la salta el usuario: no se recupera luego
            continue
        load_id, name, switch = load["id"], load["name"], load["switch_entity"]
        power_sensor = load.get("power_sensor")
        missing = _missing_entities(load)
        if missing:
            line = (f"{prefix}[{name}] AVISO: {', '.join(missing)} no existe en Home Assistant -- "
                    "esta carga no se puede controlar; revisa su configuracion")
            log_lines.append(line)
            last = _missing_warned_at.get(load_id)
            if last is None or time.time() - last >= MISSING_ENTITY_WARN_SECONDS:
                _missing_warned_at[load_id] = time.time()
                log.warning(line)
            continue
        # BUG REAL, confirmado por fuzzing adversarial: `int(...)` directo
        # tira `ValueError` sin capturar con un `duration_hours` no
        # numerico -- a diferencia de `deferrable_scheduler.plan_for_load`
        # (protegido por ciclo desde main.py), este bucle NO esta protegido
        # por carga individual, asi que una sola carga con dato corrupto
        # tumbaria `execute()` entero para TODAS las cargas diferibles.
        try:
            duration_hours = max(1, int(load.get("duration_hours", 1)))
        except (TypeError, ValueError):
            duration_hours = 1
        schedule = schedules.get(load_id)
        occurrences = schedule.get("occurrences", []) if schedule else []
        active_occ = _in_any_window(now, occurrences)

        if active_occ and active_occ["mode"] == "solar" and load.get("interruptible"):
            min_power_w = active_occ["energy_wh"] / duration_hours
            dry_for = deferrable_store.seconds_without_surplus(load_id, live_surplus_w >= min_power_w, now)
            if dry_for >= INTERRUPT_CONFIRM_SECONDS:
                deferrable_store.truncate_occurrence_now(load_id, now)
                log_lines.append(f"{prefix}[{name}] interrumpida: el excedente solar previsto ya no esta disponible")
                active_occ = None

        if active_occ:
            deferrable_store.set_off_pending(load_id, None)
            expected_power_now_w += active_occ["energy_wh"] / duration_hours
            reading = ha_client.get_numeric_state(power_sensor, default=None) if power_sensor else 0.0
            if reading is None:
                _no_reading_at[load_id] = now   # al cerrar la ventana no se sabra si ha terminado
            live_power_by_id[load_id] = reading or 0.0
            # BUG REAL (11-dic): el lavavajillas lo puso el usuario a las 22:43 y a
            # las 00:00 empezo la ventana: la app lo tomo por suyo, lo apago y
            # aprendio de el. Si ya trabaja al abrirse la ventana, es ajeno.
            deferrable_store.record_session_start(
                load_id, now,
                already_running=bool(power_sensor) and _last_turn_on.get(load_id) is None
                and live_power_by_id[load_id] > NOT_INTERRUPTIBLE_STILL_RUNNING_W,
            )
            if power_sensor:
                deferrable_store.accumulate_session_energy(load_id, live_power_by_id[load_id], now)
                if live_power_by_id[load_id] > NOT_INTERRUPTIBLE_STILL_RUNNING_W:
                    deferrable_store.mark_running(load_id, now)
            mode_txt = "excedente solar" if active_occ["mode"] == "solar" else "hora barata"
            window_txt = f"{active_occ['start'][11:16]}-{active_occ['end'][11:16]}"
            line = f"{prefix}[{name}] ENCENDIDA ({mode_txt}, ventana {window_txt})"
            if not dry_run:
                last_on = _last_turn_on.get(load_id)
                # Recien empezada y sin consumir todavia: primero se le hace hueco
                # (las baterias bajan su carga); se enciende en un ciclo proximo.
                starting = last_on is None and live_power_by_id[load_id] < NOT_INTERRUPTIBLE_STILL_RUNNING_W
                if starting and room_ready is not None and not room_ready(
                        f"carga {name}", max(START_RESERVE_MIN_W, active_occ["energy_wh"] / duration_hours)):
                    line = f"{prefix}[{name}] a punto de encender: bajando antes la carga de las baterias"
                elif last_on is None or (now - last_on).total_seconds() >= SWITCH_REASSERT_SECONDS:
                    try:
                        ha_client.turn_on(switch)
                        _last_turn_on[load_id] = now
                    except Exception as e:
                        _last_turn_on.pop(load_id, None)  # se reintenta en el ciclo siguiente
                        line += f" — AVISO: no se pudo encender en Home Assistant ({e})"
            # Que HA acepte la orden no basta: con el enchufe sin conexion tambien la acepta.
            if dry_run or live_power_by_id[load_id] > NOT_INTERRUPTIBLE_STILL_RUNNING_W \
                    or (_last_turn_on.get(load_id) is not None and _is_on(switch)):
                deferrable_store.mark_ran(load_id, now)
        elif (still_running_w := _still_running_past_window(load, power_sensor, now)) is not None:
            live_w = still_running_w
            expected_power_now_w += live_w
            live_power_by_id[load_id] = live_w
            deferrable_store.accumulate_session_energy(load_id, live_w, now)
            line = (
                f"{prefix}[{name}] ventana estimada terminada pero sigue consumiendo "
                f"({round(live_w)}W) -- no interrumpible, se prorroga"
            )
        else:
            _last_turn_on.pop(load_id, None)
            foreign = bool(deferrable_store.get_session_info(load_id).get("already_running"))
            energy = deferrable_store.end_session(load_id, now)
            if energy is not None and energy > 1:
                log_lines.append(f"{prefix}[{name}] sesion finalizada, ~{round(energy)}Wh medidos")
            if foreign and energy is not None:
                line = f"{prefix}[{name}] ya estaba en marcha al empezar su ventana (puesta a mano) — no se apaga"
            elif energy is None and not dry_run and (pending := _confirm_off(load_id, name, switch, now)):
                line = f"{prefix}[{name}] {pending}"
            elif energy is None:
                # No habia ninguna ventana gestionada por la app activa para
                # esta carga (`end_session` solo devuelve energia si HABIA
                # una sesion que la propia app habia empezado). Si aun asi
                # el switch esta encendido, es que el usuario lo ha
                # encendido a mano fuera de su ventana programada - se
                # respeta, no se apaga: la app solo controla lo que ella
                # misma prendio, nunca un encendido manual ajeno.
                try:
                    manually_on = ha_client.get_state(switch)["state"] == "on"
                except Exception:
                    manually_on = False
                if manually_on:
                    line = f"{prefix}[{name}] encendida a mano fuera de ventana — no se toca"
                else:
                    line = f"{prefix}[{name}] apagada (fuera de ventana programada)"
            else:
                line = f"{prefix}[{name}] apagada (fuera de ventana programada)"
                if not dry_run:
                    deferrable_store.set_off_pending(load_id, 0)
                    _last_off_at[load_id] = now
                    try:
                        ha_client.turn_off(switch)
                    except Exception as e:
                        line += f" — AVISO: no se pudo apagar en Home Assistant ({e})"

        log_lines.append(line)

        if schedule and schedule.get("frequency") == "once" and not load.get("done") and occurrences:
            occ = occurrences[0]
            if datetime.fromisoformat(occ["end"]) <= now:
                just_completed_once_ids.append(load_id)

    return log_lines, live_power_by_id, expected_power_now_w, just_completed_once_ids

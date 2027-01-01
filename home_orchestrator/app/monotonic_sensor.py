"""
Blindaje para los contadores `total_increasing` que publicamos a HA.

EL PROBLEMA, medido en produccion
---------------------------------
`total_increasing` es un contrato: HA da por hecho que ese numero NUNCA baja.
Si baja, lo interpreta como que el contador se ha reiniciado, y cuenta el valor
NUEVO ENTERO como consumo de esa hora.

Nuestros acumulados internos SI pueden bajar: la reconstruccion del historico
(`/api/energy/backfill_history`) recalcula los totales y los deja mas bajos con
`set_totals`, que es justo lo que debe hacer. Pero publicar esa bajada tal cual
destroza el Panel de Energia. Medido contra la instalacion del usuario:

    dia 25  17:03  7913.192 -> 181.009    +181 kWh fantasma
    dia 26  08:42   200.955 -> 188.949    +189 kWh fantasma
    dia 28  18:01   217.808 -> 205.925    +206 kWh fantasma  (el backfill)

El dia 27 no tuvo ninguna bajada, y es el unico que cuadraba con el medidor
real: 13.5 kWh nuestros contra 14.5 del Shelly. Los demas se iban a x10-x15.

LA SOLUCION
-----------
Lo que se publica deja de ser el total interno y pasa a ser un contador propio
que solo acumula los INCREMENTOS positivos de ese total:

    publicado += max(0, total_ahora - total_anterior)

Asi el numero publicado nunca baja (HA nunca ve un reinicio) y, a la vez, no se
pierde consumo futuro: tras una correccion a la baja el contador simplemente
sigue subiendo desde donde estaba. Corregir el pasado es cosa de las
estadisticas (`ha_statistics.import_statistics`, que el backfill ya hace), no
del contador en vivo.
"""

from __future__ import annotations

import logging
import math
import os
import threading

import json_store

log = logging.getLogger("monotonic_sensor")

STORE_PATH = os.environ.get("MONOTONIC_SENSOR_PATH", "/data/monotonic_sensors.json")

# BUG REAL, confirmado en produccion: un reinicio del addon podia hacer que
# `total` (el acumulado interno que llega aqui) diera un salto de mas de
# 100 kWh de golpe entre dos llamadas -- causa exacta sin confirmar del
# todo (sospecha: identidad de bateria EcoFlow resuelta de forma distinta
# justo tras reconectar), pero el sintoma es siempre el mismo: un `delta`
# fisicamente imposible para el hueco real entre dos ciclos (`run_cycle`
# llama a `publishable()` cada CYCLE_SECONDS, no cada `min_interval` de
# publicacion -- ver `_publish_sensor_throttled`). Con la instalacion mas
# exigente de este proyecto (~5 kW contratados, ~4.8 kW combinados de
# bateria), ni un apagon de varias horas justifica mas de esto entre dos
# lecturas. Un delta que lo supera se trata igual que uno negativo: no se
# publica, solo se actualiza `last_total` para que el SIGUIENTE ciclo
# calcule bien desde ahi -- la alternativa (publicarlo) es exactamente el
# mismo "+206 kWh fantasma" que este modulo ya existe para evitar, solo
# que en sentido positivo en vez de por una bajada.
MAX_PLAUSIBLE_DELTA_KWH = 15.0
# Cuando el acumulado sale de los incrementos de un contador de energia
# externo (que solo sube), un salto grande tras un hueco largo es real: 3 dias
# parado a 5 kW son 360 kWh. El tope de 15 kWh lo descartaba para siempre.
COUNTER_MAX_DELTA_KWH = 1000.0  # siempre >= grid_energy_store.MAX_COUNTER_STEP_KWH (800): lo que el almacen acepta, se publica

_lock = threading.RLock()

# Suelo por proceso: lo maximo que ya se ha publicado (o que HA ya tenia al
# arrancar). BUG REAL (26-nov): sensor.battery_orchestrator_energy_discharged
# bajo 617.534 -> 617.533 al reiniciar a las 13:35 (el fichero se vuelca
# diferido y no tenia los ultimos incrementos) y otra vez a las 17:19. HA
# avisa "not strictly increasing" y lo cuenta como reinicio del contador.
_floor: dict[str, float] = {}
_floor_checked: set[str] = set()
# BUG REAL (28-dic, simulado): si HA aun no contestaba en el primer ciclo (arranque a la
# vez tras un apagon) el suelo se daba por comprobado y el contador podia bajar.
FLOOR_CHECK_MAX_TRIES = 200
MAX_FLOOR_JUMP_KWH = 100000.0
_floor_tries: dict[str, int] = {}


def _load() -> dict:
    data = json_store.load(STORE_PATH)
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    # Copia en memoria + volcado a disco diferido y atomico: ver json_store.py
    # (este fichero se reescribia entero en cada ciclo de planificacion).
    json_store.save(STORE_PATH, data)


def publishable(entity_id: str, total: float, get_known_ha_state=None,
                max_delta_kwh: float | None = None) -> float:
    """Valor que se puede publicar como `total_increasing` sin mentirle a HA.

    `total` es el acumulado interno, que puede corregirse a la baja. Lo que
    sale de aqui solo sube.

    `get_known_ha_state`, si se pasa, es una funcion SIN argumentos que lee
    el estado que HA ya tiene para `entity_id` (una llamada de red) --
    deliberadamente perezosa: solo se invoca en la rama de "primera vez" de
    abajo, nunca en un ciclo normal, para no pagar una llamada extra por
    ciclo cuando no hace ninguna falta.
    """
    if total is None:
        return total
    max_delta = MAX_PLAUSIBLE_DELTA_KWH if max_delta_kwh is None else float(max_delta_kwh)
    with _lock:
        data = _load()
        estado = data.get(entity_id) or {}
        anterior_total = estado.get("last_total")
        publicado = float(estado.get("published") or 0.0)

        # BUG REAL, confirmado por fuzzing adversarial: un `total` NaN se
        # colaba por TODAS las comprobaciones de mas abajo sin excepcion --
        # `nan > X`, `nan < X` y `nan == X` son SIEMPRE False en Python, asi
        # que ni la rama de salto positivo ni la de bajada se disparaban, y
        # a diferencia de cualquier otro caso raro de este modulo (que
        # siempre deja un log.warning/info), este pasaba en TOTAL silencio
        # -- sin ningun rastro de diagnostico, el peor caso posible para
        # depurar en produccion. `inf`/`-inf` tienen el mismo problema al
        # comparar contra MAX_PLAUSIBLE_DELTA_KWH. Se tratan igual que un
        # salto espureo: se descartan sin tocar el ultimo valor bueno.
        if not math.isfinite(total):
            log.warning(
                "%s: el acumulado interno llego como %r (no es un numero finito) -- se "
                "descarta este ciclo sin tocar el ultimo valor conocido, igual que un "
                "salto espureo.",
                entity_id, total,
            )
            return publicado

        if anterior_total is None:
            # BUG REAL, confirmado en produccion: esta rama ("primera vez que
            # se ve esta entidad, sin `last_total` en el fichero") no
            # comprobaba nada -- publicaba `total` tal cual, sin ningun
            # blindaje, justo la unica rama de esta funcion sin red de
            # seguridad. Si `total` llega mal por la razon que sea (un fichero
            # de acumulado propio corrupto o resincronizado a destiempo, una
            # edicion manual a medias...) ese valor malo se acepta como
            # arranque legitimo y HA lo integra igual que cualquier otro
            # salto -- el mismo "+N kWh fantasma" que el resto del modulo
            # existe para evitar, solo que sin ninguna comprobacion posible
            # porque no habia con que comparar.
            #
            # Ahora, si el llamante puede decirnos lo que HA YA tiene
            # registrado para esta entidad, se usa como suelo de sensatez:
            # partir de mucho mas abajo que lo que HA ya sabe (un
            # `total_increasing` real) es la misma señal de alarma que un
            # salto entre dos ciclos, aunque sea la primera vez que la vemos.
            # BUG REAL, confirmado por fuzzing adversarial: esta es la UNICA
            # llamada de red de todo el modulo (deliberadamente perezosa,
            # ver docstring), y no estaba protegida -- un fallo real de HA
            # (timeout, 502/503 mientras arranca...) justo la primera vez
            # que se ve una entidad tiraba la excepcion sin capturar hacia
            # arriba, tumbando el ciclo que llama a `publishable()` -- el
            # mismo modulo pensado para blindar esos ciclos se convertia en
            # el punto de fallo.
            try:
                known = get_known_ha_state() if get_known_ha_state is not None else None
            except Exception:
                log.warning("%s: no se pudo leer el estado ya conocido en HA -- se arranca sin ese suelo de sensatez", entity_id, exc_info=True)
                known = None
            if known is not None and float(total) < float(known) - max_delta:
                log.warning(
                    "%s: primera vez que se publica, pero el acumulado interno (%.3f) esta muy "
                    "por debajo de lo que HA ya tiene registrado (%.3f) -- se descarta como dato "
                    "de arranque poco fiable y se parte del valor que ya conoce HA, no del interno.",
                    entity_id, float(total), float(known),
                )
                publicado = float(known)
            else:
                # Primera vez de verdad (o el interno ya es plausible): se
                # arranca desde el total actual, sin inventar historia previa.
                publicado = float(total)
        else:
            delta = float(total) - float(anterior_total)
            if delta > max_delta:
                log.warning(
                    "%s: el acumulado interno ha subido de %.3f a %.3f (+%.3f) entre dos "
                    "ciclos -- fisicamente imposible para el hueco real, se descarta como "
                    "un salto espureo (reinicio del addon, identidad de bateria resuelta "
                    "distinta...). El contador publicado se queda en %.3f y sigue subiendo "
                    "desde ahi, igual que con una bajada.",
                    entity_id, float(anterior_total), float(total), delta, publicado,
                )
            elif delta > 0:
                publicado += delta
            elif delta < 0:
                # BUG REAL, confirmado por fuzzing adversarial: una bajada
                # PEQUEÑA (correccion/redondeo normal) y una CATASTROFICA
                # (p.ej. -1e9, un fichero de acumulado propio corrupto) se
                # trataban exactamente igual -- ambas solo con `log.info`,
                # a diferencia de una SUBIDA excesiva, que ya escala a
                # `log.warning`. Una bajada de magnitud mayor que
                # MAX_PLAUSIBLE_DELTA_KWH es la misma señal de alarma que
                # una subida excesiva, solo que en sentido contrario, y
                # merece la misma visibilidad.
                log_fn = log.warning if abs(delta) > max_delta else log.info
                log_fn(
                    "%s: el acumulado interno ha bajado de %.3f a %.3f (%s). "
                    "El contador publicado se queda en %.3f y sigue subiendo desde ahi "
                    "-- publicar la bajada haria que HA la contase como un reinicio, "
                    "sumando el valor entero de golpe al Panel de Energia.",
                    entity_id, float(anterior_total), float(total),
                    "correccion" if abs(delta) <= max_delta else "bajada MUY grande, revisa si el dato interno esta corrupto",
                    publicado,
                )

        if entity_id not in _floor_checked and get_known_ha_state is not None:
            # Una vez por proceso: lo que HA ya tiene es el suelo (cubre lo que
            # se publico y no llego a volcarse a disco antes de reiniciar).
            try:
                known = get_known_ha_state()
            except Exception:
                known = None
            tries = _floor_tries[entity_id] = _floor_tries.get(entity_id, 0) + 1
            if known is not None or tries >= FLOOR_CHECK_MAX_TRIES:
                _floor_checked.add(entity_id)
            try:
                known = float(known) if known is not None else None
            except (TypeError, ValueError):
                known = None
            # Tambien si HA esta MUY por encima (30-dic, simulado: restaurar una
            # copia del add-on de hace dias): publicar menos haria que HA contase
            # el valor entero como consumo nuevo. Seguir desde arriba no suma nada.
            if known is not None and math.isfinite(known) and 0 <= known - publicado <= MAX_FLOOR_JUMP_KWH:
                if known - publicado > max_delta:
                    log.warning("%s: HA ya tiene %.3f y aqui consta %.3f (copia antigua restaurada?) "
                                "-- se sigue desde el valor de HA", entity_id, known, publicado)
                _floor[entity_id] = max(_floor.get(entity_id, 0.0), known)
        floor = _floor.get(entity_id)
        if floor is not None and publicado < floor:
            publicado = floor
        _floor[entity_id] = publicado

        data[entity_id] = {"last_total": float(total), "published": publicado}
        _save(data)
        return publicado


def resync(entity_id: str, total: float) -> None:
    """Realinea sin publicar nada -- para cuando el contador de HA se ha
    reiniciado de verdad y se quiere volver a partir del total interno."""
    with _lock:
        data = _load()
        data[entity_id] = {"last_total": float(total), "published": float(total)}
        _floor[entity_id] = float(total)
        _floor_checked.add(entity_id)
        _save(data)

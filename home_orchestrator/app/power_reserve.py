"""
Reserva de potencia ANTES de encender una carga grande (12-dic, peticion del
usuario: "todo debe estar comunicado con todo").

El tope por potencia contratada (cycle_planner.cap_grid_charge_for_contract)
solo reacciona cuando el consumo ya ha subido: con las baterias cargando a tope
y un aire + un radiador arrancando a la vez, la casa llego a 6,3 kW (12-dic,
01:09). Quien va a encender algo lo pide aqui; mientras la reserva dure, la
carga de las baterias baja lo que ese aparato va a gastar.

La reserva se va consumiendo sola: lo que el consumo de la casa (sin baterias)
sube desde que se pidio ya esta en el contador y no se descuenta dos veces.
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("battery_orchestrator")

TARGET_FRACTION = 0.95   # mismo objetivo que cap_grid_charge_for_contract
TOLERANCE_W = 100.0
MAX_WAIT_S = 20.0        # pasado esto se enciende igual: nunca se bloquea
HOLD_S = 90.0            # lo que tarda el aparato en aparecer en el contador
MIN_CHARGE_W = 50.0      # por debajo no hay carga que quitar


class PowerReserve:
    def __init__(self, read, wake, clock=time.monotonic, sleep=time.sleep) -> None:
        """`read()` -> {"contracted_w", "grid_w", "charge_w", "grid_charging"};
        `wake()` pide un ciclo de reparto ya."""
        self._read, self._wake, self._clock, self._sleep = read, wake, clock, sleep
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def _prune(self, now: float) -> None:
        for who in [w for w, i in self._items.items() if now >= i["until"]]:
            del self._items[who]

    def pending_w(self, base_w: float | None) -> float:
        """Vatios reservados que aun no han aparecido en el consumo `base_w`
        (red menos carga de baterias)."""
        with self._lock:
            self._prune(self._clock())
            if not self._items:
                return 0.0
            total = sum(i["watts"] for i in self._items.values())
            bases = [i["base"] for i in self._items.values() if i["base"] is not None]
            grown = max(0.0, base_w - min(bases)) if bases and base_w is not None else 0.0
            return max(0.0, total - grown)

    def ready(self, who: str, watts: float) -> bool:
        """Reserva (si no lo estaba) y dice si ya se puede encender. No espera."""
        now, live = self._clock(), self._read()
        grid, charge = live.get("grid_w"), live.get("charge_w") or 0.0
        base = None if grid is None else grid - charge
        with self._lock:
            self._prune(now)
            item = self._items.get(who)
            if item is None:
                item = self._items[who] = {"watts": float(watts), "since": now, "base": base, "until": 0.0}
                fresh = True
            else:
                fresh = False
            item["until"] = now + HOLD_S
            since = item["since"]
        if fresh:
            self._wake()
        if not live.get("contracted_w") or grid is None or not live.get("grid_charging") or charge < MIN_CHARGE_W:
            return True
        if grid + self.pending_w(base) <= live["contracted_w"] * TARGET_FRACTION + TOLERANCE_W:
            if not fresh:
                log.info("Hueco hecho para %s (~%.0f W) en %.1f s: red %.0f W", who, watts, now - since, grid)
            return True
        if now - since >= MAX_WAIT_S:
            log.warning("Sin hueco completo para %s (~%.0f W) tras %.0f s: red %.0f W, baterias %.0f W -- se enciende igual",
                        who, watts, now - since, grid, charge)
            return True
        return False

    def wait(self, who: str, watts: float) -> None:
        """Como `ready`, pero espera (MAX_WAIT_S como mucho). Nunca desde el
        ciclo de Energy: es el quien baja la carga."""
        while not self.ready(who, watts):
            self._sleep(0.5)

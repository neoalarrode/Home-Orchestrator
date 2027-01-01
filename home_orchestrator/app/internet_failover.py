"""
Starlink de respaldo encendida SOLO cuando cae la fibra (decision del usuario,
11-dic: ~37 W fijos para un equipo que casi nunca se usa).

La antena cuelga de un enchufe de una bateria EcoFlow (por defecto el 2 de la
STREAM Ultra X). Este hilo:
  - comprueba internet cada CHECK_SECONDS (conexion TCP a varios servidores
    publicos; basta con que responda uno);
  - si internet lleva caido DOWN_SECONDS seguidos, la despierta y ENCIENDE el enchufe;
  - con el enchufe encendido, solo lo apaga cuando internet vuelve POR LA FIBRA
    (el trafico no sale por la red de Starlink, AS14593) de forma estable
    FIBER_STABLE_SECONDS. Si no se puede saber por donde sale, se deja
    encendido: ante la duda, respaldo disponible.
Tras un arranque no se sabe como esta el enchufe: no se apaga nada hasta ver
la fibra estable el mismo tiempo; si al arrancar no hay internet, se enciende.
Si el usuario lo enciende a mano (app EcoFlow) fuera de un corte, no se toca
hasta el siguiente corte. Nada de esto se publica en Home Assistant.

Reposo (decision del usuario, 29-dic): si la antena tiene puesto su horario de
reposo, en un corte se le quita para que de internet y, con la fibra estable, se
le vuelve a poner el mismo horario en vez de cortarle el enchufe. El horario se
guarda en disco: si HO se reinicia a mitad de un corte, no se pierde.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import urllib.request

import starlink_sleep

log = logging.getLogger("internet_failover")

CHECK_SECONDS = 5
CHECK_DOWN_SECONDS = 2        # sin internet se mira mas a menudo
DOWN_SECONDS = 15             # decision del usuario, 29-dic (antes 120)
EGRESS_SECONDS = 20           # la web que dice por donde se sale no se consulta mas a menudo
FIBER_STABLE_SECONDS = 15 * 60
# La web que dice por donde sale el trafico falla a ratos: un "no se sabe" suelto
# no borra lo ya contado de fibra estable (28-dic, simulado: con un 5 % de fallos
# la antena seguia horas encendida). Para APAGAR hace falta un "fibra" en ese momento.
UNKNOWN_TOLERANCE_SECONDS = 3 * 60
# Encendida segun nosotros y seguimos sin internet: la orden pudo no llegar.
RESEND_ON_SECONDS = 10 * 60
PROBES = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))
STARLINK_ASN = "AS14593"
ORG_URL = "https://ipinfo.io/org"
DEFAULTS = {"enabled": True, "battery_id": "4ffb569f", "outlet": 2}


def internet_ok(timeout: float = 3.0) -> bool:
    """Los tres servidores a la vez: sin internet se sabe en `timeout`, no en el triple."""
    done, left = threading.Event(), [len(PROBES)]
    found, lock = [], threading.Lock()

    def probe(addr):
        try:
            with socket.create_connection(addr, timeout=timeout):
                found.append(addr)
        except OSError:
            pass
        with lock:
            left[0] -= 1
            if found or not left[0]:
                done.set()

    for addr in PROBES:
        threading.Thread(target=probe, args=(addr,), daemon=True).start()
    done.wait(timeout + 1)
    return bool(found)


def egress_is_starlink(timeout: float = 6.0) -> bool | None:
    """True si el trafico sale por Starlink, False si por otra red (la fibra),
    None si no se puede saber."""
    try:
        req = urllib.request.Request(ORG_URL, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            org = r.read(200).decode("utf-8", "replace").strip()
    except Exception:
        return None
    if not org:
        return None
    return org.upper().startswith(STARLINK_ASN) or "SPACE EXPLORATION" in org.upper()


class InternetFailover:
    def __init__(self, load_config, battery_from_cfg):
        self._load_config = load_config
        self._battery_from_cfg = battery_from_cfg
        self.outlet_on: bool | None = None      # None = desconocido (tras arrancar)
        self._down_since: float | None = None
        self._fiber_since: float | None = None
        self._fiber_seen: float | None = None   # ultimo "sale por la fibra"
        self._on_sent: float | None = None
        self._wake_warned = False
        self._gave_up = False   # no contesto al volver la fibra: no insistir hasta otro corte
        self._last_ok: float | None = None
        self._egress_at: float | None = None
        self.status: dict = {}

    def _wake(self) -> None:
        """En un corte: si la antena tiene horario de reposo, se guarda y se quita."""
        self._gave_up = False
        sleep = starlink_sleep.read()
        if sleep is None:
            if not self._wake_warned:
                self._wake_warned = True
                log.warning("Respaldo de internet: la antena no contesta todavia, se reintenta")
            return
        self._wake_warned = False
        if not sleep["enabled"]:
            return
        starlink_sleep.save(sleep)   # antes de quitarlo: nunca se pierde el horario
        if starlink_sleep.write(0, 1, False):
            log.warning("Respaldo de internet: Starlink DESPERTADA (reposo %d+%d min UTC guardado)",
                        sleep["start"], sleep["duration"])
        else:
            log.warning("Respaldo de internet: la antena no acepta quitar el reposo, se reintenta")

    def _back_to_sleep(self) -> bool | None:
        """Con la fibra estable. True: queda en reposo y no hay que cortar el enchufe.
        False: no contesta o no se pudo reponer el horario (reintentar). None: no usa reposo."""
        sleep, saved = starlink_sleep.read(), starlink_sleep.saved()
        if sleep and sleep["enabled"]:
            starlink_sleep.save(None)   # ya tiene horario (el suyo o uno nuevo del usuario)
            return True
        if sleep is None:
            return False   # no contesta: no se sabe si duerme
        if saved is None:
            return None
        if not starlink_sleep.write(saved["start"], saved["duration"], True):
            return False
        starlink_sleep.save(None)
        log.info("Respaldo de internet: fibra estable -> Starlink vuelve al REPOSO (%d+%d min UTC)",
                 saved["start"], saved["duration"])
        return True

    def _settings(self, cfg: dict) -> dict:
        s = dict(DEFAULTS)
        s.update((cfg.get("general") or {}).get("internet_failover") or {})
        return s

    def _set_outlet(self, cfg: dict, s: dict, enable: bool) -> bool:
        b = next((x for x in cfg.get("batteries") or [] if x.get("id") == s["battery_id"]), None)
        if b is None:
            log.warning("Respaldo de internet: no existe la bateria %s", s["battery_id"])
            return False
        try:
            ok = bool(self._battery_from_cfg(b, cfg).ecoflow_set_outlet(int(s["outlet"]), enable))
        except Exception:
            log.exception("Respaldo de internet: fallo al %s el enchufe", "encender" if enable else "apagar")
            return False
        if ok:
            self.outlet_on = enable
        return ok

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        cfg = self._load_config()
        s = self._settings(cfg)
        if not s.get("enabled"):
            return
        up = internet_ok()
        if not up:
            self._fiber_since = None
            if self._down_since is None:
                # Se cuenta desde la ultima vez que se vio bien, no desde que se nota.
                recent = self._last_ok is not None and 0 <= now - self._last_ok <= 3 * CHECK_SECONDS
                self._down_since = self._last_ok if recent else now
            if now - self._down_since >= DOWN_SECONDS:
                self._wake()   # antes del enchufe: despertarla es mas rapido que la orden a la bateria
            if self.outlet_on is True and self._on_sent is not None and now - self._on_sent >= RESEND_ON_SECONDS:
                self._on_sent = now
                if self._set_outlet(cfg, s, True):
                    log.warning("Respaldo de internet: seguimos sin conexion, se repite el encendido de Starlink")
            elif self.outlet_on is not True and (now - self._down_since >= DOWN_SECONDS or self.outlet_on is None):
                if self._set_outlet(cfg, s, True):
                    self._on_sent = now
                    log.warning("Respaldo de internet: sin conexion %.0f s -> Starlink ENCENDIDA", now - self._down_since)
        else:
            self._down_since = None
            self._last_ok = now
            if self.outlet_on is False and (self._gave_up or starlink_sleep.saved() is None):
                # Con un horario guardado hay que seguir aunque el enchufe conste apagado: sin
                # internet su orden puede fallar y la antena estar despierta igualmente.
                self._fiber_since = None
            elif self._egress_at is None or not 0 <= now - self._egress_at < EGRESS_SECONDS:
                self._egress_at = now
                via_starlink = egress_is_starlink()
                if via_starlink is False:
                    self._fiber_seen = now
                    self._fiber_since = self._fiber_since or now
                    if now - self._fiber_since >= FIBER_STABLE_SECONDS:
                        slept = self._back_to_sleep()
                        if slept is False and now - self._fiber_since >= 2 * FIBER_STABLE_SECONDS:
                            slept, self._gave_up = None, True   # no contesta: se corta el enchufe, como siempre
                        if slept:
                            # Enchufe encendido y antena en reposo: nada mas que hacer hasta el proximo corte.
                            self.outlet_on = False
                            self._fiber_since = None
                        elif slept is None and self._set_outlet(cfg, s, False):
                            log.info("Respaldo de internet: fibra estable %.0f min -> Starlink APAGADA",
                                     (now - self._fiber_since) / 60)
                            self._fiber_since = None
                elif via_starlink or self._fiber_seen is None or now - self._fiber_seen > UNKNOWN_TOLERANCE_SECONDS:
                    self._fiber_since = None   # sale por Starlink o no se sabe: se mantiene
        self.status = {"internet": up, "outlet_on": self.outlet_on,
                       "down_since": self._down_since, "fiber_since": self._fiber_since}

    def run(self) -> None:
        log.info("Respaldo de internet activo (Starlink en el enchufe de respaldo)")
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("Respaldo de internet: fallo en la comprobacion")
            time.sleep(CHECK_DOWN_SECONDS if self._down_since else CHECK_SECONDS)

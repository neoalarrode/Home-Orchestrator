"""
Enlace Bluetooth de las baterias EcoFlow (18-dic-2026, peticion del usuario).

Cada minuto pregunta a HA (websocket, API `bluetooth/*`) que proxy tiene abierta
la conexion con cada bateria, con que senal se la oye desde cada proxy y cuantos
huecos de conexion le quedan a cada proxy. Lo publica como sensores y deja en el
registro cada cambio (bateria que cambia de proxy o se queda sin conexion, proxy
que se llena). Solo observa: no conecta ni desconecta nada.

El nombre de cada proxy es el AREA de su dispositivo en HA (conexion
"bluetooth" del registro de dispositivos); si no tiene area, el nombre del
escaner.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

import ha_client

log = logging.getLogger("battery_orchestrator")

WS_URL = "ws://supervisor/core/websocket"
POLL_S = 60
LISTEN_S = 6.0
RSSI_MAX_AGE_S = 15 * 60   # una senal oida hace mas de esto ya no cuenta

_last_holder: dict[str, str | None] = {}
_last_full: dict[str, bool] = {}
_rssi_seen: dict[str, dict[str, tuple[int, float]]] = {}   # mac -> {proxy: (rssi, ts)}


def _slug(s: str) -> str:
    s = s.lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def _snapshot(token: str) -> tuple[dict, list, list, dict] | None:
    import websocket  # websocket-client
    try:
        ws = websocket.create_connection(WS_URL, timeout=10)
    except Exception as e:
        log.warning("[BLE] no se pudo abrir el websocket de HA: %s", e)
        return None
    try:
        json.loads(ws.recv())
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            log.warning("[BLE] autenticacion del websocket fallida")
            return None
        plain = {1: "config/device_registry/list", 2: "config/area_registry/list"}
        subs = {3: "bluetooth/subscribe_scanner_details", 4: "bluetooth/subscribe_connection_allocations",
                5: "bluetooth/subscribe_advertisements"}
        for i, t in {**plain, **subs}.items():
            ws.send(json.dumps({"id": i, "type": t}))
        results: dict[int, object] = {}
        scanners: list = []
        allocs: dict[str, dict] = {}
        adverts: list = []
        end = time.monotonic() + LISTEN_S
        ws.settimeout(1.0)
        while time.monotonic() < end:
            try:
                msg = json.loads(ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            mid = msg.get("id")
            if msg.get("type") == "result":
                if not msg.get("success", True):
                    log.warning("[BLE] HA rechazo %s: %s", plain.get(mid) or subs.get(mid), msg.get("error"))
                elif mid in plain:
                    results[mid] = msg.get("result")
            elif msg.get("type") == "event":
                ev = msg.get("event")
                if mid == 3 and isinstance(ev, dict):
                    scanners.extend(ev.get("add") or [])
                elif mid == 4 and isinstance(ev, list):
                    for a in ev:
                        allocs[a.get("source")] = a
                elif mid == 5 and isinstance(ev, dict):
                    adverts.extend(ev.get("add") or [])
        areas = {a["area_id"]: a["name"] for a in (results.get(2) or [])}
        names: dict[str, str] = {}
        for d in results.get(1) or []:
            for kind, val in d.get("connections") or []:
                if kind == "bluetooth" and d.get("area_id") in areas:
                    names[str(val).upper()] = areas[d["area_id"]]
        for s in scanners:
            src = str(s.get("source", "")).upper()
            local = s.get("scanner_type") in ("usb", "uart", "local") or not s.get("connectable", True) and s.get("scanner_type") != "remote"
            names.setdefault(src, "adaptador USB de HA" if local else (s.get("name") or src))
        return names, scanners, adverts, allocs
    except Exception as e:
        log.warning("[BLE] fallo leyendo el estado Bluetooth de HA: %s", e)
        return None
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _ble_fresh(mac: str) -> bool:
    """HO tiene un estado por Bluetooth de menos de 3 min de esta bateria."""
    try:
        import ecoflow_ble
        for addr in (mac, mac.lower()):
            if ecoflow_ble._cached(addr) is not None:
                return True
    except Exception:
        pass
    return False


def poll_once(batteries: list[dict]) -> None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    snap = _snapshot(token)
    if snap is None:
        return
    names, _scanners, adverts, allocs = snap
    now = time.time()
    by_mac = {str(b.get("ecoflow_ble_address")).upper(): b.get("name") or b.get("ecoflow_ble_address")
              for b in batteries if b.get("ecoflow_ble_address")}
    for a in adverts:
        mac = str(a.get("address", "")).upper()
        if mac in by_mac and a.get("rssi") is not None:
            proxy = names.get(str(a.get("source", "")).upper(), a.get("source"))
            _rssi_seen.setdefault(mac, {})[proxy] = (int(a["rssi"]), now)

    holder: dict[str, str] = {}
    for src, a in allocs.items():
        proxy = names.get(str(src).upper(), src)
        for mac in a.get("allocated") or []:
            holder[str(mac).upper()] = proxy
        slots, free = a.get("slots"), a.get("free")
        if slots is None or free is None:
            continue
        used = [by_mac.get(str(m).upper(), m) for m in a.get("allocated") or []]
        full = free <= 0 and slots > 0
        if full != _last_full.get(proxy, False) and slots > 0:
            if full:
                log.warning("[BLE] el proxy de %s se ha quedado sin huecos de conexion (%s)", proxy, ", ".join(used))
            else:
                log.info("[BLE] el proxy de %s vuelve a tener huecos libres (%d de %d)", proxy, free, slots)
        _last_full[proxy] = full
        try:
            ha_client.publish_sensor(
                f"sensor.battery_orchestrator_ble_proxy_{_slug(proxy)}", free,
                {"friendly_name": f"Proxy Bluetooth {proxy} — huecos libres", "icon": "mdi:bluetooth-connect",
                 "unit_of_measurement": "huecos", "huecos_totales": slots, "conectados": used,
                 "state_class": "measurement"})
        except Exception as e:
            log.debug("[BLE] no se pudo publicar el proxy %s: %s", proxy, e)

    for mac, name in by_mac.items():
        cur = holder.get(mac)
        if cur is None and _ble_fresh(mac):
            # HA no siempre apunta la conexion en la tabla de huecos (18-dic: la
            # del Despacho conectada desde las 19:29 por la antena USB sin
            # figurar). Si HO tiene datos frescos por Bluetooth, ESTA conectada.
            cur = "conectada (proxy sin identificar)"
        if mac in _last_holder and cur != _last_holder[mac]:
            if cur is None:
                log.warning("[BLE] %s se ha quedado sin conexion Bluetooth (antes por el proxy de %s)", name, _last_holder[mac])
            elif _last_holder[mac] is None:
                log.info("[BLE] %s conectada por el proxy de %s", name, cur)
            else:
                log.warning("[BLE] %s cambia de proxy: %s -> %s", name, _last_holder[mac], cur)
        _last_holder[mac] = cur
        heard = {p: r for p, (r, ts) in (_rssi_seen.get(mac) or {}).items() if now - ts <= RSSI_MAX_AGE_S}
        try:
            ha_client.publish_sensor(
                f"sensor.battery_orchestrator_ble_{_slug(name)}", cur or "sin conexión",
                {"friendly_name": f"{name} — conexión Bluetooth", "icon": "mdi:bluetooth" if cur else "mdi:bluetooth-off",
                 "proxy": cur, "senal_por_proxy_db": heard,
                 "mejor_senal_db": max(heard.values()) if heard else None})
        except Exception as e:
            log.debug("[BLE] no se pudo publicar %s: %s", name, e)


def run(load_config) -> None:
    time.sleep(20)
    while True:
        try:
            cfg = load_config() or {}
            poll_once([b for b in cfg.get("batteries") or [] if b.get("ecoflow_ble_address")])
        except Exception:
            log.exception("[BLE] fallo vigilando el enlace Bluetooth")
        time.sleep(POLL_S)

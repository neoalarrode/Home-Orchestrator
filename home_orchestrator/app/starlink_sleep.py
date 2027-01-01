"""
Reposo de la antena Starlink: leerlo, quitarlo y volver a ponerlo.

Habla con la antena por gRPC-web (puerto 9201) con la misma orden que usa la
integracion de Home Assistant (dish_power_save). Mensajes montados a mano para
no añadir dependencias. Las horas de la antena van en minutos UTC.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request

log = logging.getLogger("starlink_sleep")

URL = "http://192.168.100.1:9201/SpaceX.API.Device.Device/Handle"
SAVED_PATH = os.environ.get("STARLINK_SLEEP_PATH", "/data/starlink_sleep.json")
_GET_CONFIG, _POWER_SAVE = 2011, 2013
_UNSET = object()
_mem = _UNSET   # lo ultimo guardado, solo si el disco no dejo escribirlo


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | 0x80]) if n else bytes([b])
        if not n:
            return out


def _msg(field: int, body: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(body)) + body


def _fields(buf: bytes) -> dict:
    out, i = {}, 0

    def varint():
        nonlocal i
        n = shift = 0
        while True:
            b = buf[i]
            i += 1
            n |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return n
    while i < len(buf):
        key = varint()
        kind = key & 7
        if kind == 0:
            val = varint()
        elif kind == 2:
            size = varint()
            val, i = buf[i:i + size], i + size
        else:
            size = {1: 8, 5: 4}[kind]
            val, i = buf[i:i + size], i + size
        if i > len(buf):
            raise ValueError("mensaje de la antena cortado")
        out[key >> 3] = val
    return out


def _call(field: int, body: bytes, timeout: float) -> dict:
    req = _msg(field, body)
    r = urllib.request.Request(URL, data=b"\0" + len(req).to_bytes(4, "big") + req, headers={
        "Content-Type": "application/grpc-web+proto", "X-Grpc-Web": "1"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        raw, status = resp.read(1_000_000), resp.headers.get("grpc-status")
    data, i = b"", 0
    while i + 5 <= len(raw):
        size = int.from_bytes(raw[i + 1:i + 5], "big")
        part = raw[i + 5:i + 5 + size]
        if len(part) != size:
            raise OSError("respuesta de la antena cortada")
        if raw[i] & 0x80:
            for line in part.decode("utf-8", "replace").lower().splitlines():
                if line.startswith("grpc-status:"):
                    status = line.split(":", 1)[1].strip()
        else:
            data = part
        i += 5 + size
    if status != "0":
        raise OSError(f"la antena responde grpc-status {status}")
    return _fields(data)


def read(timeout: float = 4.0) -> dict | None:
    """{'start', 'duration', 'enabled'} o None si la antena no contesta."""
    try:
        cfg = _fields(_fields(_call(_GET_CONFIG, b"", timeout)[_GET_CONFIG])[1])
        return {"start": int(cfg.get(4, 0)), "duration": int(cfg.get(5, 0)), "enabled": bool(cfg.get(6, 0))}
    except Exception:
        return None


def write(start: int, duration: int, enabled: bool, timeout: float = 4.0) -> bool:
    """True solo si al releerlo la antena tiene lo pedido."""
    if not enabled:
        start, duration = 0, 1   # la antena no admite duracion 0 ni al quitarlo
    body = _varint(1 << 3) + _varint(start) + _varint(2 << 3) + _varint(duration) + _varint(3 << 3) + _varint(int(enabled))
    try:
        _call(_POWER_SAVE, body, timeout)
    except Exception:
        return False
    now = read(timeout)
    return bool(now) and now["enabled"] == enabled and (not enabled or (now["start"], now["duration"]) == (start, duration))


def saved() -> dict | None:
    if _mem is not _UNSET:
        return dict(_mem) if _mem else None
    try:
        with open(SAVED_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return {"start": int(d["start"]), "duration": int(d["duration"])}
    except Exception:
        return None


def save(schedule: dict | None) -> None:
    """Nunca lanza: sin disco se recuerda en memoria. Un fallo aqui no puede impedir despertar la antena."""
    global _mem
    keep = None if schedule is None else {"start": schedule["start"], "duration": schedule["duration"]}
    try:
        if keep is None:
            try:
                os.remove(SAVED_PATH)
            except FileNotFoundError:
                pass
        else:
            tmp = SAVED_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(keep, f)
            os.replace(tmp, SAVED_PATH)
        _mem = _UNSET
    except OSError as e:
        if _mem is _UNSET:
            log.warning("No se pudo guardar el horario de reposo de Starlink (%s): se recuerda en memoria", e)
        _mem = keep

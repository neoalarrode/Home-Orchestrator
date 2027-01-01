"""
Reconstruccion del consumo del hueco en que el addon estuvo parado.

EL PROBLEMA
-----------
`grid_energy_store.accumulate` integra usando el tiempo transcurrido desde la
ULTIMA llamada, y esa marca se persiste en disco. Al reiniciar, la primera
llamada se encuentra un "antes" de hace 40 minutos (o dos horas) y multiplica
ese hueco entero por la potencia instantanea de ESE momento, como si hubiera
sido constante todo el rato.

Su propio docstring dice que la primera llamada tras un reinicio no integra
nada. El codigo si lo hacia: la marca sobrevive al reinicio, asi que "no hay
antes" nunca se cumplia. Y el resultado no es un hueco (que se veria), sino un
numero verosimil y equivocado -- reiniciar de noche a 600 W tras un rato de
2 kW se apunta como si hubieran sido 600 W.

LA SOLUCION
-----------
Home Assistant SI estuvo grabando mientras nosotros no. Asi que el hueco no
hay que estimarlo: se lee. Se pide el historico real de los sensores de origen
para esos minutos y se integra de verdad, punto a punto.

Solo se reconstruye lo que se puede leer. Si no hay sensor de red declarado, o
HA no devuelve historico de ese rango, no se inventa nada -- se deja el hueco y
se dice en el log, que es mejor que un numero que nadie puede verificar.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger("energy_recovery")

# Por debajo de esto no es un reinicio, es el ritmo normal de ciclo: no hay
# nada que reconstruir.
MIN_GAP_SECONDS = 120
# Por encima de esto no se reconstruye: HA purga su historico (10 dias por
# defecto) y, sobre todo, un hueco asi ya no es "un reinicio" sino un addon
# apagado. Se avisa y se deja constancia, en vez de rellenar a ciegas.
MAX_GAP_HOURS = 48.0

# BUG REAL, noche del 30-31/08: un reinicio del addon (justo para desplegar el
# blindaje de `_plausible_power_w` en main.py) volvio a disparar el mismo
# salto de miles de kWh -- esta vez en la reconstruccion del hueco, no en el
# ciclo en vivo. `_plausible_power_w` filtra lecturas EN VIVO, pero esta
# funcion integra el HISTORICO CRUDO de HA (`ws.get_history`), que sigue
# teniendo la lectura disparatada del sensor de origen tal cual la grabo el
# propio recorder de HA en su momento -- nadie la habia filtrado nunca. Mismo
# techo que `IMPLAUSIBLE_POWER_CEILING_W` en main.py (deliberadamente muy
# holgado: ningun sensor real de esta instalacion puede dar mas), duplicado
# aqui porque `main.py` importa este modulo y no al reves. Si se cambia uno,
# cambiar el otro.
IMPLAUSIBLE_POWER_CEILING_W = 30000.0

# Una potencia se da por buena como mucho este rato sin otra lectura. 28-dic
# (simulado): con el medidor sin conexion, o con HA tambien parado (un apagon), la
# ultima potencia se alargaba todo el hueco: 2 h a 4 kW, 7,9 kWh que no existieron.
MAX_HOLD_SECONDS = 900
# Sin conexion mas de esto: ese rato no se cuenta (un corte breve si se rellena).
MAX_UNAVAILABLE_SECONDS = 300


def integrate_series(points: list[dict], start: datetime, end: datetime) -> float:
    """Wh integrados de una serie de potencia (W) entre `start` y `end`.

    Integracion por rectangulos: cada lectura vale hasta la siguiente, que es
    como se comporta un sensor de estado en HA (solo publica cuando cambia).
    Los puntos anteriores a `start` no se descartan: el ultimo de ellos es el
    que dice con que potencia se ENTRA al hueco.

    Los negativos se acotan a cero: quien llama ya ha separado importacion de
    vertido, y aqui un signo raro solo restaria de un acumulado que se publica
    como `total_increasing`.
    """
    if end <= start:
        return 0.0

    muestras: list[tuple[datetime, float | None]] = []      # None = sin dato
    for p in points:
        ts = _parse_ts(p.get("last_updated"))
        if ts is None:
            continue
        try:
            valor = float(p.get("state"))
        except (TypeError, ValueError):
            muestras.append((ts, None))  # "unavailable", "unknown"... no es una lectura
            continue
        if abs(valor) > IMPLAUSIBLE_POWER_CEILING_W:
            log.warning(
                "Lectura histórica descartada por inverosímil al reconstruir el hueco: "
                "%s W a las %s (techo %s W) -- se ignora esta muestra, no se integra",
                valor, ts.isoformat(), IMPLAUSIBLE_POWER_CEILING_W,
            )
            continue
        muestras.append((ts, max(0.0, valor)))
    if not muestras:
        return 0.0
    muestras.sort(key=lambda x: x[0])

    # Cada lectura con su final: la siguiente, el corte de conexion (si fue largo) o el tope.
    tramos: list[tuple[datetime, float, datetime]] = []
    for ts, valor in muestras:
        if valor is not None:
            if tramos and tramos[-1][2] > ts:
                tramos[-1] = (*tramos[-1][:2], ts)
            tramos.append((ts, valor, ts + timedelta(seconds=MAX_HOLD_SECONDS)))
        elif tramos and tramos[-1][2] > ts + timedelta(seconds=MAX_UNAVAILABLE_SECONDS):
            tramos[-1] = (*tramos[-1][:2], ts + timedelta(seconds=MAX_UNAVAILABLE_SECONDS))

    return sum(v * max(0.0, (min(hasta, end) - max(desde, start)).total_seconds()) / 3600.0
               for desde, v, hasta in tramos)


def _parse_ts(valor) -> datetime | None:
    """HA manda la marca de tiempo como epoch (float) o como ISO."""
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return datetime.fromtimestamp(valor, tz=timezone.utc)
    try:
        ts = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def detect_gap(last_iso: str | None, now: datetime) -> tuple[datetime, datetime] | None:
    """(inicio, fin) del hueco a reconstruir, o None si no hay que hacer nada."""
    if not last_iso:
        return None  # instalacion nueva: no hay hueco, hay ausencia de pasado
    try:
        last = datetime.fromisoformat(last_iso)
    except ValueError:
        return None
    # Una fecha sin huso es hora LOCAL, no UTC: el resto del addon trabaja con
    # `datetime.now()` a secas. Etiquetarla como UTC desplazaria el hueco
    # entero por el huso -- dos horas en verano peninsular, o sea inventarse
    # dos horas de consumo o dar un hueco negativo. `astimezone()` sobre una
    # fecha naive ya asume local, que es justo lo que hace falta.
    last = last.astimezone() if last.tzinfo is None else last
    now = now.astimezone() if now.tzinfo is None else now
    segundos = (now - last).total_seconds()
    if segundos < MIN_GAP_SECONDS:
        return None
    if segundos > MAX_GAP_HOURS * 3600:
        log.warning(
            "El addon lleva parado %.1f h: demasiado para reconstruir el consumo con "
            "garantias (el historico de HA se purga, y un hueco asi no es un reinicio). "
            "Ese periodo se queda sin contabilizar, a proposito.", segundos / 3600.0,
        )
        return None
    return last, now


def reconstruct(ws, cfg: dict, now: datetime | None = None) -> dict | None:
    """Lee de HA lo que paso mientras estabamos parados y lo devuelve en Wh.

    Devuelve None si no habia hueco o no se pudo leer. NUNCA lanza: un fallo
    aqui no puede impedir que el addon arranque.
    """
    import grid_energy_store

    now = now or datetime.now(timezone.utc)
    try:
        hueco = detect_gap(grid_energy_store.totals().get("last_update"), now)
    except Exception:
        log.exception("Fallo mirando si hay hueco que reconstruir")
        return None
    if hueco is None:
        return None
    inicio, fin = hueco

    net_sensor = cfg.get("net_grid_sensor")
    import_sensor = cfg.get("grid_power_sensor")
    export_sensor = cfg.get("export_sensor")
    if not (net_sensor or import_sensor):
        log.info(
            "Addon parado %.0f min, pero no hay sensor de red declarado: no se puede "
            "reconstruir ese consumo sin inventarlo.", (fin - inicio).total_seconds() / 60,
        )
        return None

    start_iso = inicio.isoformat()
    try:
        if net_sensor:
            # Un medidor con signo: positivo importa, negativo vierte. Se
            # separan las dos direcciones ANTES de integrar -- integrar el neto
            # y luego partirlo daria mal las horas en que se alterna.
            puntos = ws.get_history(net_sensor, start_iso)
            importado = integrate_series(_signo(puntos, positivo=True), inicio, fin)
            vertido = integrate_series(_signo(puntos, positivo=False), inicio, fin)
        else:
            importado = integrate_series(ws.get_history(import_sensor, start_iso), inicio, fin)
            vertido = (
                integrate_series(ws.get_history(export_sensor, start_iso), inicio, fin)
                if export_sensor else 0.0
            )
    except Exception:
        log.exception("Fallo leyendo el historico de HA para reconstruir el hueco")
        return None

    minutos = (fin - inicio).total_seconds() / 60
    log.info(
        "Addon parado %.0f min: reconstruidos %.3f kWh importados y %.3f kWh vertidos "
        "desde el historico de HA (medidos, no estimados)",
        minutos, importado / 1000, vertido / 1000,
    )
    return {
        "gap_minutes": round(minutos, 1),
        "imported_wh": importado,
        "exported_wh": vertido,
        "from": start_iso,
        "to": fin.isoformat(),
    }


def run_at_startup(ws, cfg: dict, now: datetime | None = None) -> dict | None:
    """Reconstruye el hueco y lo aplica al acumulado. Se llama UNA vez al
    arrancar, antes del primer ciclo.

    Pase lo que pase se reposiciona el punto de partida: si el hueco se ha
    reconstruido, para no contarlo dos veces; y si no se ha podido, para que
    la primera integracion no lo rellene extrapolando la potencia del momento
    sobre un intervalo que nadie midio.
    """
    import grid_energy_store

    now = now or datetime.now(timezone.utc)
    try:
        datos = reconstruct(ws, cfg, now)
        if datos:
            # Lo que tiene contador de energia (grid_import/export_energy_sensor)
            # recupera su hueco SOLO: `from_counters` suma el incremento del
            # contador desde la ultima lectura guardada. Sumarlo tambien aqui
            # lo contaria dos veces.
            # Solo si el contador ya esta anclado: sin ancla (primera activacion)
            # su hueco no se recuperaria y se perderia.
            anclas = (grid_energy_store.totals().get("counters") or {})
            import grid_flow
            imp_wh = 0.0 if (cfg.get("grid_import_energy_sensor") and not grid_flow.shared_solar(cfg) and anclas.get("imported_kwh") is not None) else datos["imported_wh"]
            exp_wh = 0.0 if (cfg.get("grid_export_energy_sensor") and anclas.get("exported_kwh") is not None) else datos["exported_wh"]
            grid_energy_store.add_energy(imp_wh, exp_wh, now)
            return datos
        grid_energy_store.reset_baseline(now)
    except Exception:
        log.exception("Fallo reconstruyendo el consumo del reinicio -- se sigue arrancando")
    return None


def _signo(puntos: list[dict], positivo: bool) -> list[dict]:
    """Un medidor con signo partido en sus dos direcciones."""
    salida = []
    for p in puntos:
        try:
            v = float(p.get("state"))
        except (TypeError, ValueError):
            salida.append(p)            # el corte de conexion tambien se tiene en cuenta
            continue
        valor = v if positivo else -v
        salida.append({**p, "state": max(0.0, valor)})
    return salida

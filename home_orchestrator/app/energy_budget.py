"""
Presupuesto de energia hasta la proxima hora barata, para que Climate gaste en
consecuencia (12-dic, peticion del usuario: Energy manda sobre Climate segun la
energia disponible).

Sale del PLAN ya calculado (consumo previsto -- con la calefaccion --, sol, SOC
real y reparto de las baterias): de lo que la casa va a necesitar en las horas
caras que quedan, que parte NO cubren ni el sol ni las baterias, pesada por lo
que cuesta de mas cada kWh. 0 = llega de sobra, 1 = no llega nada.
"""

from __future__ import annotations

MIN_EXTRA_PRICE = 0.02   # EUR/kWh sobre la hora mas barata para llamar cara a una hora
MIN_NEED_WH = 200.0
ENOUGH, TIGHT = 0.1, 0.5


def uncovered_w(hp) -> float:
    """Vatios que esa hora saldran de la red para la casa (sin cargar baterias)."""
    return max(0.0, hp.load_w - hp.pv_w - hp.discharge_w)


def compute(plan: list) -> dict:
    """{"severity": 0..1, "level", "until": inicio de la proxima hora barata}."""
    if not plan:
        return {"severity": 0.0, "level": "sin datos", "until": None}
    cheap = min(h.price for h in plan)
    need = missing = need_wh = 0.0
    until = None
    for h in plan:
        extra = h.price - cheap
        if extra < MIN_EXTRA_PRICE:
            until = h.dt
            break
        wanted = max(0.0, h.load_w - h.pv_w)
        need_wh += wanted
        need += wanted * extra
        missing += min(wanted, uncovered_w(h)) * extra
    if until is plan[0].dt:
        return {"severity": 0.0, "level": "hora barata", "until": None}
    severity = round(round(20 * missing / need) / 20, 2) if need_wh >= MIN_NEED_WH and need > 0 else 0.0
    level = "sobra" if severity < ENOUGH else "va justo" if severity < TIGHT else "no llega"
    return {"severity": severity if severity >= ENOUGH else 0.0, "level": level,
            "until": until.isoformat() if until is not None else None}

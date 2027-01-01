"""
Motor de planificacion de carga/descarga de baterias.

Nada de programacion lineal ni parametros ocultos: dos pasadas simples,
explicables y deterministas.

  PASADA A (hacia atras): cuanta energia hace falta reservar para cubrir
  las horas caras (punta) que quedan por delante, dado el consumo previsto
  y la produccion solar prevista.

  PASADA B (hacia adelante): simula hora a hora. Carga siempre gratis con
  excedente solar. Carga desde red SOLO en horas valle y SOLO lo que falte
  para llegar a la reserva calculada en la pasada A (nunca de mas). Descarga
  en horas punta (y llano si sobra) para cubrir el deficit previsto — y
  tambien en valle, pero solo con lo que sobre por encima de esa reserva
  (p.ej. tras un dia de mucho sol con buena previsión para el siguiente).

El resultado es un plan hora a hora, mas la accion concreta a ejecutar YA
en la hora actual.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

# Margen sobre la potencia sostenida calculada (carga_pausada): la prevision
# de consumo/solar puede fallar un poco, asi que apuntamos a llegar con un
# 20% de mas potencia de la estrictamente necesaria, no al filo.
PACED_CHARGE_SAFETY_MARGIN = 1.2
# Minimo de la carga repartida en LLANO (W, total de las baterias): por debajo se
# alargaria horas a una potencia minima por bateria.
PACED_LLANO_MIN_W = 2400.0
# Suelo de la carga sostenida en VALLE (total, W). Medido en casa el 30-dic comparando
# los mismos tramos de SOC: a ~3400 W entra en la bateria el 90 % de lo comprado, a
# ~1500 W el 84,5 %, a 300-600 W el 64 % y a menos de 300 W el 57 % (el gasto propio
# del equipo pesa mas cuanto mas dura la carga). 2400 W deja sitio a la casa.
PACED_VALLE_MIN_W = 3350.0     # 31-dic: tres a plena potencia; el recorte por contrato quita las que no quepan

# Por debajo de esto no hay descarga que planificar: lo que queda disponible es
# un resto de coma flotante (la bateria justo en su reserva), y el plan mostraba
# "descarga para cubrir consumo" con 0 W.
MIN_DISCHARGE_W = 1.0

# Banda muerta de la descarga en VALLE (28-dic, visto en simulacion): se cargaba por
# debajo de la reserva y se descargaba por encima, sin hueco entre medias. La
# reserva se mueve con cada previsión de sol (fines de semana y festivos), asi que
# cargaba y descargaba cada pocos minutos perdiendo un ~28 % en cada ida y vuelta.
VALLE_DISCHARGE_BAND = 0.10    # fraccion de la capacidad util

# Cuanto del excedente solar PREVISTO se da por seguro al decidir si hace falta
# cargar de red en llano para la punta (ver `_llano_emergency_target`).
SOLAR_CONFIDENCE = 0.7
# Reserva de fin de semana (11-dic, criterio del usuario): un bloque de valle de
# al menos estas horas seguidas (fin de semana/festivo en 2.0TD) llena las
# baterias, salvo lo que el sol previsto vaya a meter antes de que acabe.
WEEKEND_VALLE_MIN_HOURS = 16


@dataclass
class HourPlan:
    dt: datetime
    price: float
    tier: str
    pv_w: float
    load_w: float
    charge_w: float = 0.0
    discharge_w: float = 0.0
    soc_wh: float = 0.0
    reason: str = ""
    charge_source: str | None = None  # "solar" | "grid" | None — de donde sale la carga de esta hora
    # Parte de `charge_w` que sale del excedente solar cuando la hora mezcla
    # sol y red (`charge_source == "grid"` con algo de excedente). 0 en una
    # hora de carga solo desde red. Lo usa `cycle_planner.ac_charge_for_now`.
    solar_charge_w: float = 0.0


def build_plan(
    now: datetime,
    pv_forecast_w: list[float],
    load_forecast_w: list[float],
    current_soc_wh: float,
    total_capacity_wh: float,
    max_charge_w: float,
    max_discharge_w: float,
    min_soc_wh: float,
    prices_tiers: list[tuple[float, str]],
    contracted_power_w: float = 0,
    max_usable_wh: float | None = None,
    allow_grid_charging: bool = True,
    paced_charging: bool = False,
    reserve_safety_margin_wh: float = 0.0,
    roundtrip_eff: float | None = None,
    wear_eur_per_kwh: float = 0.0,
) -> tuple[list[HourPlan], float]:
    """
    roundtrip_eff (11-dic): eficiencia REAL de ida y vuelta de las baterias
    (aprendida, ver efficiency_store). Descargar en una hora de llano solo
    compensa si precio_llano x eficiencia - desgaste > precio_valle; si no, NO
    se descarga y la energia se guarda (criterio del usuario, 11-dic): la
    bateria llega mas llena al final del dia, el siguiente valle carga menos y
    queda reserva para una emergencia. La carga en valle no cambia. Excepcion:
    lo que el excedente solar previsto no dejaria caber antes del proximo valle
    si se usa (es gratis). None = comportamiento anterior.

    pv_forecast_w / load_forecast_w: listas de potencia media (W) para cada
    una de las proximas horas, empezando por la hora actual (indice 0).
    Ambas listas deben tener la misma longitud (el horizonte, tipicamente 24-36h).

    prices_tiers: lista de (precio EUR/kWh, tramo) para cada hora del mismo
    horizonte, ya calculada por el modulo `tariff_source` (tarifa fija o
    PVPC dinamica) — a este motor le da igual de donde vengan los precios.

    contracted_power_w: potencia contratada de la vivienda (0 = sin limite).
    Solo se aplica a la carga desde RED (en valle) — la carga con excedente
    solar no consume potencia contratada porque no tira de red.

    max_usable_wh: techo real de carga (p.ej. si tus baterias tienen un
    SOC maximo declarado por debajo del 100% nominal, como 97%, para
    alargar su vida util). Si no se indica, se usa total_capacity_wh
    (100% nominal). total_capacity_wh se sigue usando tal cual para
    calcular el % de SOC en el plan.

    allow_grid_charging: si es False, la bateria SOLO carga con excedente
    solar — nunca desde red, ni en valle ni en emergencia de llano (modo
    "autoconsumo"). Si es True (por defecto), tambien carga desde red en
    valle (y en llano de emergencia) lo justo para cubrir la punta que
    quede por delante (modo "ahorro").

    paced_charging: si es True, la carga deliberada desde red (valle y
    emergencia en llano) NO va siempre a maxima potencia: se reparte a lo
    largo de las horas que quedan hasta que la bateria vaya a hacer falta
    de verdad (la proxima hora, sea llano o punta, en la que se prevea
    consumo por encima de la produccion solar), con un margen de seguridad.
    Menos calor/estres en la bateria a cambio de, a veces, no acabar de
    cargar tan rapido. Si el tiempo se echa encima, la potencia calculada
    sube sola (mismo calculo, menos horas) hasta el maximo si hace falta —
    no es una rama de emergencia aparte, es el mismo numero.

    reserve_safety_margin_wh: colchon extra (Wh) que se suma a CUALQUIER
    objetivo de reserva calculado (punta/llano futuros) antes de decidir si
    cargar en valle o si descargar el sobrante en valle/llano — nunca se
    toca en la descarga de EMERGENCIA de punta (rama 3), que siempre puede
    llegar hasta min_soc_wh de verdad si hace falta. Sin margen, la reserva
    apunta exactamente a lo que la previsión dice que hara falta; si la
    previsión falla un poco (sol real por debajo de lo previsto, consumo
    real por encima), la bateria puede acabar tocando el suelo de verdad
    varias horas seguidas sin colchon ninguno — sobre todo en bloques de
    valle largos (p.ej. fin de semana entero) donde no se ve ningun tramo
    caro dentro del horizonte y la reserva calculada es minima o nula. 0.0
    (por defecto) reproduce el comportamiento de siempre, al filo.

    Devuelve (plan, reserve_wh): el plan hora a hora, y el nivel de SOC
    absoluto (Wh) que el motor esta intentando alcanzar AHORA MISMO para
    cubrir punta y llano futuros — util para mostrar "cuanto falta para
    la reserva" en la interfaz sin duplicar esta cuenta en otro sitio.
    """
    # BUG REAL, confirmado por fuzzing adversarial: sin esta guarda, un
    # horizonte vacio (`pv_forecast_w=[]`) o unas listas descuadradas entre
    # si (p.ej. `load_forecast_w`/`prices_tiers` mas cortas que
    # `pv_forecast_w`, que es quien define `horizon`) tiran `IndexError`
    # sin capturar en tres puntos distintos mas abajo (linea 183 con
    # horizonte 0, y dentro de las comprensiones/bucles de la Pasada A con
    # listas descuadradas) -- el ciclo de planificacion entero se caia en
    # vez de fallar con un mensaje claro o degradar con gracia. Horizonte 0
    # es un caso legitimo (p.ej. una fuente de datos momentaneamente sin
    # nada que ofrecer) y se resuelve solo, sin plan que hacer; longitudes
    # descuadradas SON un bug de quien llama y merecen un error explicito,
    # no un IndexError críptico. `prices_tiers` mas LARGO que el horizonte
    # no es un problema (se ignoran los sobrantes, como ya pasaba antes).
    horizon = len(pv_forecast_w)
    if horizon == 0:
        return [], min_soc_wh
    if len(load_forecast_w) < horizon or len(prices_tiers) < horizon:
        raise ValueError(
            "build_plan: pv_forecast_w/load_forecast_w/prices_tiers deben cubrir "
            f"al menos el mismo horizonte ({horizon}h) -- longitudes recibidas: "
            f"pv={horizon}, load={len(load_forecast_w)}, prices={len(prices_tiers)}."
        )
    hours = [now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=i) for i in range(horizon)]
    ceiling_wh = max_usable_wh if max_usable_wh is not None else total_capacity_wh
    usable_capacity_wh = ceiling_wh - min_soc_wh

    # Perdidas (12-dic): guardar o sacar energia cuesta. Sin contarlas, el plan
    # reservaba de menos y las baterias se vaciaban antes de acabar la punta de
    # la tarde (8, 9 y 10-dic: 1,6-4,2 kWh comprados en punta cada dia). La mitad
    # de las perdidas medidas al cargar y la otra al descargar.
    one_way = max(0.5, min(1.0, float(roundtrip_eff))) ** 0.5 if roundtrip_eff else 1.0
    # Fraccion de la hora en curso que aun queda.
    frac0 = max(0.1, 1.0 - (now.minute * 60 + now.second) / 3600.0)

    deficit_w = [max(0.0, load_forecast_w[i] - pv_forecast_w[i]) for i in range(horizon)]
    # Lo que cada deficit le quita a la bateria (Wh almacenados).
    deficit_wh = [d / one_way * (frac0 if i == 0 else 1.0) for i, d in enumerate(deficit_w)]
    surplus_w = [max(0.0, pv_forecast_w[i] - load_forecast_w[i]) for i in range(horizon)]

    # --- PASADA A: cuanto deficit de punta y de llano quedan por delante
    # desde cada hora i, SOLO hasta la proxima hora valle (sin incluirla)
    # — un valle es una nueva oportunidad de recarga barata, asi que lo
    # que venga DESPUES de ese valle ya se cubrira entonces, no hace falta
    # reservarlo ahora mismo. Sin este corte (el bug que arreglaba la
    # version anterior de esto), una punta o llano de mañana se sumaba a
    # la de hoy y el motor cargaba de mas en valle esta noche, dejando
    # menos hueco para el sol de mañana — o forzaba cargas de emergencia
    # en llano, o se negaba a descargar en llano/valle, aunque un valle
    # previo ya fuera a recargar de sobra.
    future_punta_after = [0.0] * (horizon + 1)
    future_llano_after = [0.0] * (horizon + 1)
    surplus_before_valle = [0.0] * (horizon + 1)
    for i in range(horizon - 1, -1, -1):
        surplus_before_valle[i] = 0.0 if prices_tiers[i][1] == "valle" else surplus_before_valle[i + 1] + surplus_w[i] * one_way
    # Bloques de valle: longitud (lo visible del horizonte) y excedente solar
    # que queda hasta su final, para la reserva de fin de semana.
    valle_block_len = [0] * horizon
    solar_left_in_block = [0.0] * (horizon + 1)
    i0 = 0
    while i0 < horizon:
        if prices_tiers[i0][1] != "valle":
            i0 += 1
            continue
        j0 = i0
        while j0 < horizon and prices_tiers[j0][1] == "valle":
            j0 += 1
        for k in range(i0, j0):
            valle_block_len[k] = j0 - i0
        acc = 0.0
        for k in range(j0 - 1, i0 - 1, -1):
            acc += surplus_w[k] * one_way
            solar_left_in_block[k] = acc
        i0 = j0
    valle_prices = [p for p, t in prices_tiers[:horizon] if t == "valle"]
    ref_valle_price = min(valle_prices) if valle_prices else None
    llano_worth = [
        roundtrip_eff is None or ref_valle_price is None or tier != "llano"
        or price * roundtrip_eff - wear_eur_per_kwh > ref_valle_price
        for price, tier in prices_tiers[:horizon]
    ]
    for i in range(horizon - 1, -1, -1):
        if prices_tiers[i][1] == "valle":
            future_punta_after[i] = 0.0
            future_llano_after[i] = 0.0
        else:
            future_punta_after[i] = future_punta_after[i + 1] + (deficit_wh[i] if prices_tiers[i][1] == "punta" else 0.0)
            future_llano_after[i] = future_llano_after[i + 1] + (deficit_wh[i] if prices_tiers[i][1] == "llano" else 0.0)
    # future_punta_after[i] / future_llano_after[i] = deficit en ese tramo
    # desde la hora i (inclusive) hasta la proxima hora valle (sin pasar de ahi)

    # Las dos lineas de arriba resetean a 0 EN CADA hora de valle (por
    # diseño: sirven para llano/punta, que preguntan "cuanto queda hasta
    # el proximo valle" y ahi mismo, en un valle, la respuesta es "nada,
    # ya estoy en uno"). Pero para decidir CUANTO CARGAR mientras se esta
    # EN valle (ramas 2 y 5, mas abajo) hace falta lo contrario: todas las
    # horas de un mismo bloque de valle seguido deben apuntar al MISMO
    # objetivo — lo que haga falta para el tramo no-valle que viene justo
    # despues — para poder repartir la carga a lo largo de todo el valle,
    # no solo en su ultima hora (que es donde future_*_after[i] deja de
    # estar a 0). Se propaga hacia atras el valor de la primera hora
    # no-valle que se encuentre.
    valle_target_punta = [0.0] * (horizon + 1)
    valle_target_llano = [0.0] * (horizon + 1)
    for i in range(horizon - 1, -1, -1):
        if prices_tiers[i][1] == "valle":
            valle_target_punta[i] = valle_target_punta[i + 1] if i + 1 < horizon else 0.0
            valle_target_llano[i] = valle_target_llano[i + 1] if i + 1 < horizon else 0.0
        else:
            valle_target_punta[i] = future_punta_after[i]
            valle_target_llano[i] = future_llano_after[i]

    def _reserve_target(i: int) -> float:
        """
        Nivel ABSOLUTO de SOC (Wh) que hace falta alcanzar, visto desde la
        hora valle i, para cubrir el punta y llano del tramo no-valle que
        viene justo despues de este bloque de valle — punta primero, y
        con la capacidad que quede, llano. Es el objetivo que usa tanto la
        carga en valle (rama 2) como la descarga de excedente en valle
        (rama 5); solo tiene sentido llamarla en horas de valle.
        """
        energy_needed = min(valle_target_punta[i], usable_capacity_wh)
        energy_needed += min(valle_target_llano[i], max(0.0, usable_capacity_wh - energy_needed))
        # BUG REAL DE SEGURIDAD, confirmado por fuzzing adversarial: si
        # `max_usable_wh` (via `ceiling_wh`) queda por DEBAJO de
        # `min_soc_wh` -- config contradictoria pero perfectamente posible
        # por error de usuario (p.ej. bajar el techo de SOC desde la
        # interfaz sin subir antes el suelo) -- `usable_capacity_wh` sale
        # NEGATIVO y el `min(ceiling_wh, ...)` de abajo podia devolver un
        # objetivo de reserva por DEBAJO del propio suelo declarado. La
        # rama 5 (descarga en valle) usa este valor tal cual como limite
        # de cuanto puede vaciar la bateria, asi que un objetivo mal
        # saturado la mandaba a descargar por debajo de `min_soc_wh` de
        # verdad -- confirmado en pruebas: 200 Wh por debajo del suelo. El
        # `max(min_soc_wh, ...)` de fuera garantiza que el objetivo NUNCA
        # cae por debajo del suelo fisico, pase lo que pase con la config.
        target = max(min_soc_wh, min(ceiling_wh, min_soc_wh + energy_needed + reserve_safety_margin_wh))
        if valle_block_len[i] >= WEEKEND_VALLE_MIN_HOURS:
            # Reserva de fin de semana: llenas, menos lo que meta el sol que queda
            # en el bloque (con descuento de confianza). Con sol de sobra, nada
            # de red. El excedente por encima sigue disponible (rama 5).
            solar_fill = solar_left_in_block[i + 1] * SOLAR_CONFIDENCE if i + 1 < horizon else 0.0
            target = max(target, min(ceiling_wh, max(min_soc_wh, ceiling_wh - solar_fill)))
        return target

    def _llano_emergency_target(i: int, soc_now: float) -> float:
        """SOC que hace falta tener AHORA (hora de llano `i`) para que la punta
        que queda antes del proximo valle quede cubierta.

        BUG REAL de la version anterior: el objetivo era
        `min_soc + toda la punta que queda`, sin mirar el excedente solar
        previsto ENTRE ahora y esa punta. Un llano de las 14:00 con sol sobrante
        a las 15-17 h y punta a las 18 h cargaba de red (a precio de llano) una
        energia que el sol iba a meter gratis, y luego ese sol se quedaba sin
        hueco. Se simula hacia delante lo que pasaria SIN cargar ahora: el sol
        sobrante carga, la punta descarga, y lo que la punta no llegue a cubrir
        es lo unico que hay que cargar.

        El sol previsto se cuenta con descuento (`SOLAR_CONFIDENCE`): fiarse del
        todo de la prevision y quedarse corto cuesta precio de punta; el
        descuento cuesta, como mucho, precio de llano. Sin excedente previsto
        el resultado es exactamente el de antes.
        """
        s_sim = soc_now
        shortfall = 0.0
        for j in range(i + 1, horizon):
            tier_j = prices_tiers[j][1]
            if tier_j == "valle":
                break
            if surplus_w[j] > 0:
                s_sim += min(min(surplus_w[j] * SOLAR_CONFIDENCE, max_charge_w) * one_way, max(0.0, ceiling_wh - s_sim))
            elif tier_j == "punta" and deficit_w[j] > 0:
                wanted = min(deficit_w[j], max_discharge_w)
                given = min(wanted, max(0.0, s_sim - min_soc_wh) * one_way)
                s_sim -= given / one_way
                shortfall += (wanted - given) / one_way
        return min(ceiling_wh, soc_now + shortfall)

    # reserve_wh (para mostrar "cuanto hace falta ahora mismo"): si la
    # hora actual es valle, usa el objetivo propagado del bloque de valle
    # (lo de arriba); si no, el corte normal hasta el proximo valle.
    if prices_tiers[0][1] == "valle":
        reserve_wh = _reserve_target(0)
    else:
        energy_needed_now = min(future_punta_after[0], usable_capacity_wh)
        energy_needed_now += min(future_llano_after[0], max(0.0, usable_capacity_wh - energy_needed_now))
        reserve_wh = min(ceiling_wh, min_soc_wh + energy_needed_now + reserve_safety_margin_wh)

    # Para la carga sostenida (paced_charging): en que hora, de aqui en
    # adelante, va a hacer falta de verdad la bateria por primera vez — sea
    # llano o punta, nos da igual el tramo, solo que haya consumo por
    # encima del solar previsto (en valle nunca se descarga, se paga barato
    # directo de red, asi que no cuenta como "necesidad").
    needs_battery = [prices_tiers[i][1] != "valle" and deficit_w[i] > 0 for i in range(horizon)]
    next_need_idx: list[int | None] = [None] * (horizon + 1)
    for i in range(horizon - 1, -1, -1):
        next_need_idx[i] = i if needs_battery[i] else next_need_idx[i + 1]

    # BUG REAL (14-dic, 14:00): la carga en LLANO existe para la PUNTA que viene,
    # pero el plazo contaba tambien las horas de llano intermedias, en las que no
    # se va a descargar (esta todo reservado para esa punta). Con la punta a las
    # 18 h el plazo salia "a las 15 h" y se cargaba todo en una hora a 1,3 kW.
    next_punta_idx: list[int | None] = [None] * (horizon + 1)
    for i in range(horizon - 1, -1, -1):
        is_need = prices_tiers[i][1] == "punta" and deficit_w[i] > 0
        next_punta_idx[i] = i if is_need else next_punta_idx[i + 1]

    def _paced_charge_limit(i: int, soc_now: float, target_wh: float) -> float:
        """Potencia sostenida que reparte lo que falta hasta que la bateria
        haga falta por primera vez. Si esa necesidad es AHORA MISMO (o no
        se ve ninguna en el horizonte), no hay margen que repartir: maxima
        potencia disponible, sin rodeos."""
        # BUG REAL, confirmado por fuzzing adversarial: mirar `next_need_idx[i]`
        # (en vez de `[i + 1]`) hacia la propia hora `i` que se esta
        # decidiendo AHORA MISMO -- si `i` es una hora de llano con deficit
        # (justo el caso de la rama 2b, carga de emergencia), `needs_battery[i]`
        # sale True para esa MISMA hora en la que se esta cargando, asi que
        # `deadline == i`, `hours_remaining == 0` y la funcion devuelve
        # `max_charge_w` sin repartir nada -- justo el escenario limite que
        # `paced_charging` deberia cubrir mejor (0h de valle antes de la
        # punta, toda la carga cae en la rama de emergencia). Mirar desde
        # `i + 1` pregunta "cuando hace falta la bateria DESPUES de esta
        # hora", que es la pregunta correcta cuando la hora actual es
        # precisamente la que esta cargando. Para la rama 2 (carga en
        # valle) esto no cambia nada: `needs_battery[i]` ya es False en
        # cualquier hora de valle por construccion (linea de `needs_battery`
        # de arriba exige tramo != "valle"), asi que `next_need_idx[i]` y
        # `next_need_idx[i+1]` ya coincidian siempre ahi.
        in_llano = prices_tiers[i][1] == "llano"
        deadline = (next_punta_idx if in_llano else next_need_idx)[i + 1]
        if deadline is None:
            return max_charge_w
        # BUG REAL, medido en simulacion: el plan trabaja en pasos de una hora
        # entera, pero "ahora" casi nunca es en punto. Con `deadline - i` a
        # secas, a las 07:50 aun quedaban "1 h" hasta la punta de las 08:00 y
        # cada minuto se cargaba solo 1/1.2 de lo que faltaba: el SOC se acerca
        # a la reserva de forma asintotica y llega a la punta sin ella (SOC 94.6 %
        # a las 08:00 con reserva al 100 %). Se descuenta lo que ya ha pasado de
        # la hora en curso.
        elapsed_h = (now.minute * 60 + now.second) / 3600.0 if i == 0 else 0.0
        hours_remaining = deadline - i - elapsed_h
        if hours_remaining <= 0.05:
            return max_charge_w
        energy_needed_wh = max(0.0, target_wh - soc_now) / one_way
        paced_w = (energy_needed_wh / hours_remaining) * PACED_CHARGE_SAFETY_MARGIN
        if in_llano:
            paced_w = max(paced_w, PACED_LLANO_MIN_W)
        else:
            paced_w = max(paced_w, PACED_VALLE_MIN_W)
        return min(max_charge_w, paced_w)

    # Fraccion de la hora en curso que AUN queda: la orden de carga que se emite
    # ahora es una POTENCIA, y para llenar `headroom` Wh en lo que resta de hora
    # hace falta headroom/frac0 W, no headroom W (con eso, ciclo a ciclo, el SOC
    # se acercaba de forma asintotica a la reserva sin llegar a ella).
    # (`frac0`, calculada arriba.)

    # --- PASADA B: simulacion hacia adelante ---
    plan: list[HourPlan] = []
    soc = current_soc_wh

    for i in range(horizon):
        price, tier = prices_tiers[i]
        hp = HourPlan(dt=hours[i], price=price, tier=tier, pv_w=pv_forecast_w[i], load_w=load_forecast_w[i])

        # 1) Carga gratis con excedente solar, siempre.
        if surplus_w[i] > 0:
            headroom = (ceiling_wh - soc) / one_way
            ef = frac0 if i == 0 else 1.0
            charge = min(surplus_w[i], max_charge_w, headroom / ef)
            if charge > 0:
                soc += charge * ef * one_way
                hp.charge_w = charge
                hp.charge_source = "solar"
                hp.reason = "carga con excedente solar"
            # BUG REAL: esta rama es un `if` y las de carga desde red de abajo
            # cuelgan de su `elif`, asi que CUALQUIER excedente solar -- aunque
            # fueran 5 W -- anulaba la carga desde red de esa hora entera. Una
            # hora de valle con un hilo de sol (amanecer de verano, o un fin de
            # semana, que es valle todo el dia) se quedaba cargando 5 W en vez
            # de lo que hacia falta para la reserva. El excedente se sigue
            # aprovechando primero; lo que falte hasta el objetivo se completa
            # desde red con la potencia que quede libre.
            if allow_grid_charging and tier in ("valle", "llano"):
                target = _reserve_target(i) if tier == "valle" else _llano_emergency_target(i, soc)
                if soc < target:
                    solar_w = max(0.0, hp.charge_w)
                    headroom = min(ceiling_wh - soc, target - soc) / one_way
                    charge_limit = _paced_charge_limit(i, soc, target) if paced_charging else max_charge_w
                    charge_limit = min(charge_limit, max(0.0, max_charge_w - solar_w))
                    if contracted_power_w > 0:
                        # con excedente la casa no importa nada: toda la potencia
                        # contratada queda para la carga
                        charge_limit = min(charge_limit, contracted_power_w)
                    ef = frac0 if i == 0 else 1.0
                    extra = min(charge_limit, headroom / ef)
                    if extra > 0:
                        soc += extra * ef * one_way
                        hp.charge_w = solar_w + extra
                        hp.solar_charge_w = solar_w
                        hp.charge_source = "grid"
                        hp.reason = (
                            f"carga en valle con excedente solar y red (objetivo reserva {target/1000:.2f} kWh)"
                            if tier == "valle"
                            else "carga en llano con excedente solar y red (no llegaba a cubrir la punta que queda)"
                        )

        # 2) Carga desde red en VALLE, oportunista, hasta la reserva completa
        #    (punta + llano que quepa). Respetando la potencia contratada.
        #    Se salta por completo en modo "autoconsumo" (allow_grid_charging=False).
        elif allow_grid_charging and tier == "valle" and soc < _reserve_target(i):
            target = _reserve_target(i)
            headroom = min(ceiling_wh - soc, target - soc) / one_way
            charge_limit = _paced_charge_limit(i, soc, target) if paced_charging else max_charge_w
            if contracted_power_w > 0:
                grid_headroom = max(0.0, contracted_power_w - load_forecast_w[i])
                charge_limit = min(charge_limit, grid_headroom)
            ef = frac0 if i == 0 else 1.0
            charge = min(charge_limit, headroom / ef)
            if charge > 0:
                soc += charge * ef * one_way
                hp.charge_w = charge
                hp.charge_source = "grid"
                if paced_charging and charge_limit < max_charge_w:
                    hp.reason = f"carga sostenida en valle (objetivo reserva {target/1000:.2f} kWh)"
                else:
                    hp.reason = f"carga en valle (objetivo reserva {target/1000:.2f} kWh)"
            elif charge_limit <= 0:
                hp.reason = "sin carga: al limite de potencia contratada"

        # 2b) Carga de EMERGENCIA en LLANO: si con lo que hay no va a llegar
        #     a cubrir toda la punta que queda por delante, compensa cargar
        #     en llano aunque sea mas caro que valle — sigue siendo mas
        #     barato que dejar esa punta sin cubrir (llano < punta siempre).
        #     Solo carga lo justo para tapar ese hueco, no la reserva completa.
        #     Tambien se salta en modo "autoconsumo".
        # BUG REAL, confirmado por fuzzing adversarial: la condicion
        # comparaba `soc` contra `min_soc_wh + future_punta_after[i]` SIN
        # capar al techo real de la bateria (`ceiling_wh`) -- `target`,
        # dos lineas mas abajo, SI lo capa. Con un deficit de punta futuro
        # que excede la capacidad util (facil: un pico de consumo grande
        # en un dia sin apenas sol), la condicion salia True aunque la
        # bateria ya estuviera al 100% y no hubiera ningun hueco real que
        # cargar (`charge` acababa siendo 0) -- y al entrar en esta rama
        # `elif` sin poder cargar nada, la rama 4 (descarga en llano) NUNCA
        # se evaluaba para esa hora, dejando un deficit real de llano sin
        # cubrir con bateria disponible, comprado a red sin necesidad.
        elif allow_grid_charging and tier == "llano" and soc < _llano_emergency_target(i, soc) - MIN_DISCHARGE_W:
            target = _llano_emergency_target(i, soc)
            headroom = min(ceiling_wh - soc, target - soc) / one_way
            charge_limit = _paced_charge_limit(i, soc, target) if paced_charging else max_charge_w
            if contracted_power_w > 0:
                grid_headroom = max(0.0, contracted_power_w - load_forecast_w[i])
                charge_limit = min(charge_limit, grid_headroom)
            ef = frac0 if i == 0 else 1.0
            charge = min(charge_limit, headroom / ef)
            if charge > 0:
                soc += charge * ef * one_way
                hp.charge_w = charge
                hp.charge_source = "grid"
                if paced_charging and charge_limit < max_charge_w:
                    hp.reason = "carga sostenida en llano (no llegaba a cubrir la punta que queda)"
                else:
                    hp.reason = "carga en llano (no llegaba a cubrir la punta que queda)"
            elif charge_limit <= 0:
                hp.reason = "sin carga: al limite de potencia contratada"

        # 3) Descarga en PUNTA: siempre prioritaria, cubre el deficit previsto.
        elif deficit_w[i] > 0 and tier == "punta":
            available = max(0.0, soc - min_soc_wh)
            hour_left = frac0 if i == 0 else 1.0
            discharge = min(deficit_w[i], max_discharge_w, available * one_way / hour_left)
            if discharge >= MIN_DISCHARGE_W:
                soc -= discharge * hour_left / one_way
                hp.discharge_w = discharge
                hp.reason = "descarga para cubrir consumo en punta"

        # 4) Descarga en LLANO: solo con lo que sobre por encima de lo que
        #    haga falta reservar para TODA la punta que quede por delante.
        elif deficit_w[i] > 0 and tier == "llano":
            reserved_for_future_punta = future_punta_after[i + 1]
            # Sin punta por delante antes del valle, y pudiendo cargar de red en
            # el valle, el colchon no protege nada: lo que se gaste ahora se
            # repone mas barato y a mas potencia (decision del usuario, 2-nov:
            # a las 23:00 se paraba con un 17 % y se compraba esa hora en llano).
            cushion = 0.0 if (reserved_for_future_punta <= 0 and allow_grid_charging) else reserve_safety_margin_wh
            available = max(0.0, soc - min_soc_wh - reserved_for_future_punta - cushion)
            solar_room_only = False
            if not llano_worth[i]:
                # No compensa (eficiencia real): la energia se GUARDA -- llega mas
                # llena al final del dia, el proximo valle carga menos y queda de
                # reserva. Solo se usa lo que el sol previsto no dejaria caber.
                overflow = soc + surplus_before_valle[i + 1] * SOLAR_CONFIDENCE - ceiling_wh
                solar_room_only = True
                available = min(available, max(0.0, overflow))
            hour_left = frac0 if i == 0 else 1.0
            discharge = min(deficit_w[i], max_discharge_w, available * one_way / hour_left)
            if discharge >= MIN_DISCHARGE_W:
                soc -= discharge * hour_left / one_way
                hp.discharge_w = discharge
                hp.reason = ("descarga en llano para dejar sitio al excedente solar previsto" if solar_room_only
                             else "descarga para cubrir consumo en llano")
            elif solar_room_only and soc - min_soc_wh >= MIN_DISCHARGE_W:
                hp.reason = "sin descargar en llano: con la eficiencia real no compensa, se guarda"
            elif soc - min_soc_wh < MIN_DISCHARGE_W:
                # Antes decia "reservado para punta posterior" tambien aqui, sin
                # punta por delante antes del proximo valle (2-nov, 23:00).
                hp.reason = "sin descargar en llano: bateria en su minimo"
            elif reserved_for_future_punta > 0:
                hp.reason = "sin descargar en llano: reservado para punta posterior"
            else:
                hp.reason = "sin descargar en llano: reservado como colchon de seguridad"

        # 5) Descarga en VALLE con lo que sobre por encima de la reserva:
        #    si ya hay mas SOC del que hace falta para cubrir toda la punta
        #    y llano futuros (p.ej. tras un dia de mucho sol, con previsión
        #    de que el dia siguiente tambien se cubra bien solo), no tiene
        #    sentido comprar a red ese consumo — aunque valle ya sea barato,
        #    es dinero de mas gastado en energia que ya tienes almacenada.
        #    Ademas libera hueco para no desperdiciar el excedente solar de
        #    mañana. Nunca toca la reserva: solo gasta lo que sobra de ella.
        elif deficit_w[i] > 0 and tier == "valle":
            available = max(0.0, soc - _reserve_target(i) - VALLE_DISCHARGE_BAND * max(0.0, usable_capacity_wh))
            hour_left = frac0 if i == 0 else 1.0
            discharge = min(deficit_w[i], max_discharge_w, available * one_way / hour_left)
            if discharge >= MIN_DISCHARGE_W:
                soc -= discharge * hour_left / one_way
                hp.discharge_w = discharge
                hp.reason = "descarga en valle: reserva de punta/llano ya cubierta, evita comprar de mas"

        if not hp.reason:
            hp.reason = "sin accion (no compensa)"

        hp.soc_wh = soc
        plan.append(hp)

    return plan, reserve_wh


if __name__ == "__main__":
    # Prueba rapida con datos simulados: un domingo por la tarde, poca
    # bateria, punta manana laborable.
    from tariff_source import FixedTariffConfig, fixed_tariff_prices

    now = datetime(2026, 8, 2, 18, 0)  # domingo 18:00, como en la conversacion real
    horizon = 24

    # Consumo tipico: base ~250W, pico tarde 15-17h laborable no incluido aqui.
    load = [340, 782, 489, 552, 372, 283, 259, 246, 225, 267, 226, 212, 192, 195,
            359, 553, 790, 933, 689, 554, 438, 1373, 2465, 1012][:horizon]
    pv = [298, 76, 26, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
          9, 45, 171, 303, 397, 421, 390, 404, 409, 292][:horizon]

    cfg = FixedTariffConfig()
    prices_tiers = fixed_tariff_prices(now, horizon, cfg)
    plan, reserve_wh = build_plan(
        now=now,
        pv_forecast_w=pv,
        load_forecast_w=load,
        current_soc_wh=0.50 * 9600,
        total_capacity_wh=9600,
        max_charge_w=1200,
        max_discharge_w=1200,
        min_soc_wh=0.03 * 9600,
        prices_tiers=prices_tiers,
    )

    print(f"{'Hora':>16} {'Tramo':>6} {'Precio':>7} {'PV':>6} {'Carga':>7} {'Carga_W':>8} {'Desc_W':>7} {'SOC%':>6}  Motivo")
    for hp in plan:
        print(f"{hp.dt.strftime('%a %d %H:%M'):>16} {hp.tier:>6} {hp.price:>7.3f} {hp.pv_w:>6.0f} "
              f"{hp.load_w:>7.0f} {hp.charge_w:>8.0f} {hp.discharge_w:>7.0f} {100*hp.soc_wh/9600:>5.1f}%  {hp.reason}")

"""Motor de alarmas por umbral (Etapa 14 — Historia 005).

Cada vez que entran mediciones nuevas (servicio_mediciones), se comparan con los
umbrales ACTIVOS de su circuito:
- corriente: la fase más cargada supera el máximo           → alarma 'umbral_corriente'
- voltaje:   alguna fase baja del mínimo o sube del máximo  → alarma 'umbral_voltaje'
- potencia:  la potencia activa (W) supera el máximo        → alarma 'umbral_potencia'

Reglas:
- Una sola alarma abierta por circuito y tipo: si el problema sigue, no se repite.
- Se resuelve sola cuando el valor vuelve a la normalidad con un margen del 2 %
  (histéresis: evita que un valor que oscila justo en el límite abra y cierre alarmas sin parar).
  Ejemplo: umbral 16 A → abre sobre 16 A, se resuelve recién bajo 15,68 A.
- Si el umbral se desactiva, la alarma abierta se resuelve con la siguiente medición.
- Severidad: 'critica' si el valor pasa el límite en 10 % o más; si no, 'moderada'.
- Las mediciones se revisan en orden de tiempo: si en un mismo envío hay un pico
  y luego vuelve a lo normal, queda registrada la alarma y su resolución.

Temperatura ESTIMADA del conductor (Etapa 19b) → alarma 'temperatura_alta' del circuito:
- No necesita umbral configurado: se revisa en todo circuito con calibre asignado,
  contra lo que aguanta ESE cable (no contra el automático). Así detecta un cable mal
  dimensionado aunque la corriente esté bajo el automático.
- Advertencia ('moderada') desde TEMPERATURA_ADVERTENCIA (60 °C); 'critica' desde
  TEMPERATURA_MAX_AISLACION (70 °C, la temperatura con que la norma define la tabla).
- Si una advertencia abierta llega a crítica, se ACTUALIZA la misma alarma (sigue habiendo
  una sola por circuito) y se avisa como 'actualizada'. No vuelve a bajar de crítica.
- Se resuelve sola bajo la advertencia con el mismo margen del 2 % (60 °C → bajo 58,8 °C).
- Si al circuito se le quita el calibre, la alarma abierta se resuelve con la siguiente medición.
La temperatura del tablero (PT100, Historia 009) queda para el final.
"""
import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Alarma, CalibreCable, Circuito, UmbralConfigurado
from app.temperatura import corriente_mayor, estimar_temperatura

MARGEN = Decimal("0.02")    # histéresis para resolver
CRITICO = Decimal("0.10")   # exceso desde el que la alarma es crítica
TIPO_ALARMA = {"corriente": "umbral_corriente", "voltaje": "umbral_voltaje", "potencia": "umbral_potencia"}
TIPO_TEMPERATURA = "temperatura_alta"
FASES = ("a", "b", "c")
log = logging.getLogger("electromap.auditoria")


def _txt(valor: Decimal) -> str:
    return f"{valor:.1f}".replace(".", ",")


def _fases(fila: dict, variable: str) -> list[tuple[str, Decimal]]:
    return [(f.upper(), Decimal(str(fila[f"{variable}_{f}"]))) for f in FASES if fila.get(f"{variable}_{f}") is not None]


def _revisar(umbral: UmbralConfigurado, fila: dict):
    """Devuelve (fuera_de_rango, dentro_con_margen, detalle) o None si no hay datos de esa variable.

    detalle = (valor, limite, mensaje) cuando está fuera de rango.
    """
    maximo, minimo = umbral.valor_umbral, umbral.valor_minimo
    if umbral.tipo_variable == "potencia":
        if fila.get("potencia_activa") is None:
            return None
        valor = Decimal(str(fila["potencia_activa"]))
        if valor > maximo:
            return True, False, (valor, maximo, f"Potencia {_txt(valor / 1000)} kW supera el umbral de {_txt(maximo / 1000)} kW")
        return False, valor <= maximo * (1 - MARGEN), None

    fases = _fases(fila, umbral.tipo_variable)
    if not fases:
        return None
    if umbral.tipo_variable == "corriente":
        fase, valor = max(fases, key=lambda f: f[1])
        if valor > maximo:
            return True, False, (valor, maximo, f"Corriente {_txt(valor)} A en fase {fase} supera el umbral de {_txt(maximo)} A")
        return False, valor <= maximo * (1 - MARGEN), None

    # Voltaje: se busca la fase más alejada de su rango, hacia arriba o hacia abajo.
    peor = None
    for fase, valor in fases:
        if valor > maximo:
            exceso = (valor - maximo) / maximo
            detalle = (valor, maximo, f"Voltaje {_txt(valor)} V en fase {fase} supera el máximo de {_txt(maximo)} V")
        elif minimo is not None and valor < minimo:
            exceso = (minimo - valor) / minimo
            detalle = (valor, minimo, f"Voltaje {_txt(valor)} V en fase {fase} bajo el mínimo de {_txt(minimo)} V")
        else:
            continue
        if peor is None or exceso > peor[0]:
            peor = (exceso, detalle)
    if peor:
        return True, False, peor[1]
    dentro = all(v <= maximo * (1 - MARGEN) and (minimo is None or v >= minimo * (1 + MARGEN)) for _, v in fases)
    return False, dentro, None


def _severidad(valor: Decimal, limite: Decimal) -> str:
    return "critica" if abs(valor - limite) >= limite * CRITICO else "moderada"


def _mm2(calibre: Decimal) -> str:
    return f"{Decimal(calibre).normalize():f}".replace(".", ",")   # 1.50 → "1,5"; 10.00 → "10"


def _revisar_temperatura(fila: dict, calibre: Decimal, ampacidad: float):
    """(temperatura, severidad o None, límite, mensaje) de una medición, o None si falta la corriente."""
    corriente = corriente_mayor(fila)
    temperatura = estimar_temperatura(corriente, ampacidad)
    if temperatura is None:
        return None
    t = Decimal(str(temperatura))
    aviso = Decimal(str(settings.temperatura_advertencia))
    maximo = Decimal(str(settings.temperatura_max_aislacion))
    detalle = (f"cable {_mm2(calibre)} mm²: {_txt(t)} °C estimados, límite {maximo:.0f} °C, "
               f"corriente {_txt(Decimal(str(corriente)))} A")
    if t >= maximo:
        return t, "critica", maximo, f"Temperatura del conductor sobre el límite — {detalle}"
    if t >= aviso:
        return t, "moderada", aviso, f"Temperatura del conductor cerca del límite (aviso desde {aviso:.0f} °C) — {detalle}"
    return t, None, aviso, None


def _cables(db: Session, ids) -> dict[int, tuple[Decimal, float]]:
    """circuito_id → (calibre mm², ampacidad A), solo para circuitos con calibre en la tabla."""
    filas = db.execute(
        select(Circuito.id, Circuito.calibre_cable_mm2, CalibreCable.corriente_maxima)
        .join(CalibreCable, Circuito.calibre_cable_mm2 == CalibreCable.calibre_mm2)
        .where(Circuito.id.in_(ids))
    ).all()
    return {cid: (calibre, float(ampacidad)) for cid, calibre, ampacidad in filas}


def evaluar_mediciones(db: Session, filas: list[dict]) -> list[tuple[int, Alarma, str]]:
    """Revisa las mediciones nuevas y crea o resuelve alarmas (sin commit).

    Devuelve los eventos (tablero_id, alarma, 'creada' | 'resuelta') para avisar en tiempo real.
    """
    if not filas:
        return []
    ids = {f["circuito_id"] for f in filas}
    tablero_de = dict(db.execute(select(Circuito.id, Circuito.tablero_id).where(Circuito.id.in_(ids))).all())
    umbrales = {}
    for u in db.scalars(select(UmbralConfigurado).where(
            UmbralConfigurado.circuito_id.in_(ids), UmbralConfigurado.activo.is_(True))):
        umbrales[(u.circuito_id, u.tipo_variable)] = u
    abiertas = {}
    for a in db.scalars(select(Alarma).where(
            Alarma.circuito_id.in_(ids), Alarma.resuelto.is_(False),
            Alarma.tipo.in_([*TIPO_ALARMA.values(), TIPO_TEMPERATURA]))):
        abiertas[(a.circuito_id, a.tipo)] = a

    cables = _cables(db, ids)

    eventos = []
    for fila in sorted(filas, key=lambda f: f["medido_en"]):
        cid = fila["circuito_id"]
        for variable, tipo in TIPO_ALARMA.items():
            umbral, abierta = umbrales.get((cid, variable)), abiertas.get((cid, tipo))
            if umbral is None:
                if abierta is not None:  # el umbral se desactivó
                    abierta.resuelto, abierta.resuelto_en = True, fila["medido_en"]
                    eventos.append((tablero_de[cid], abierta, "resuelta"))
                    del abiertas[(cid, tipo)]
                continue
            resultado = _revisar(umbral, fila)
            if resultado is None:
                continue
            fuera, dentro, detalle = resultado
            if fuera and abierta is None:
                valor, limite, mensaje = detalle
                alarma = Alarma(dispositivo_id=fila["dispositivo_id"], circuito_id=cid, tipo=tipo,
                                severidad=_severidad(valor, limite), valor_medido=valor, valor_umbral=limite,
                                mensaje=mensaje, generado_en=fila["medido_en"])
                db.add(alarma)
                db.flush()
                abiertas[(cid, tipo)] = alarma
                eventos.append((tablero_de[cid], alarma, "creada"))
                log.warning("ALARMA %s: circuito %s — %s", tipo, cid, mensaje)
            elif dentro and abierta is not None:
                abierta.resuelto, abierta.resuelto_en = True, fila["medido_en"]
                eventos.append((tablero_de[cid], abierta, "resuelta"))
                del abiertas[(cid, tipo)]
                log.info("ALARMA %s resuelta: circuito %s volvió a la normalidad", tipo, cid)
        eventos += _alarma_temperatura(db, fila, cables.get(cid), abiertas, tablero_de[cid])
    return eventos


def _alarma_temperatura(db: Session, fila: dict, cable, abiertas: dict, tablero_id: int) -> list:
    """Crea, sube a crítica o resuelve la alarma de temperatura del conductor de una medición."""
    cid = fila["circuito_id"]
    abierta = abiertas.get((cid, TIPO_TEMPERATURA))
    if cable is None:                       # sin calibre: no se puede estimar
        if abierta is None:
            return []
        abierta.resuelto, abierta.resuelto_en = True, fila["medido_en"]
        del abiertas[(cid, TIPO_TEMPERATURA)]
        return [(tablero_id, abierta, "resuelta")]
    resultado = _revisar_temperatura(fila, *cable)
    if resultado is None:
        return []
    t, severidad, limite, mensaje = resultado

    if severidad and abierta is None:
        alarma = Alarma(dispositivo_id=fila["dispositivo_id"], circuito_id=cid, tipo=TIPO_TEMPERATURA,
                        severidad=severidad, valor_medido=t, valor_umbral=limite,
                        mensaje=mensaje, generado_en=fila["medido_en"])
        db.add(alarma)
        db.flush()
        abiertas[(cid, TIPO_TEMPERATURA)] = alarma
        log.warning("ALARMA %s: circuito %s — %s", TIPO_TEMPERATURA, cid, mensaje)
        return [(tablero_id, alarma, "creada")]
    if severidad == "critica" and abierta is not None and abierta.severidad != "critica":
        abierta.severidad, abierta.valor_medido, abierta.valor_umbral, abierta.mensaje = severidad, t, limite, mensaje
        log.warning("ALARMA %s sube a crítica: circuito %s — %s", TIPO_TEMPERATURA, cid, mensaje)
        return [(tablero_id, abierta, "actualizada")]
    if severidad is None and abierta is not None and t <= limite * (1 - MARGEN):
        abierta.resuelto, abierta.resuelto_en = True, fila["medido_en"]
        del abiertas[(cid, TIPO_TEMPERATURA)]
        log.info("ALARMA %s resuelta: circuito %s volvió a la normalidad", TIPO_TEMPERATURA, cid)
        return [(tablero_id, abierta, "resuelta")]
    return []

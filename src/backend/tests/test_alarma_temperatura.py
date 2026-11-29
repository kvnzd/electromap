"""Pruebas de la alarma de temperatura ESTIMADA del conductor (Etapa 19b).

Caso central (el del taller): cable de 1,5 mm² (admite 15 A) protegido con un automático
de 20 A y umbral de corriente de 20 A. Con 18 A la corriente NO alarma, pero el cable
se estima en ≈ 87,6 °C (> 70 °C) y SÍ salta la alarma de temperatura.

Temperatura estimada = 30 + 40·(I / I_admisible)²  (ambiente 30 °C, máximo 70 °C).
Advertencia ('moderada') desde 60 °C; 'critica' desde 70 °C; se resuelve bajo 58,8 °C.
Ejecutar desde src/backend/:  pytest tests/test_alarma_temperatura.py
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.models import Alarma, CalibreCable, Circuito, Dispositivo, UmbralConfigurado
from app.servicio_mediciones import registrar_mediciones
from tests.conftest import auth

AHORA = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
ADMISIBLE = {"1.5": 15, "2.5": 20, "4": 25}   # NCh Elec 4/2003, Tabla 8.7 (los mismos de la base real)


def _circuito(db, tablero, calibre, codigo="C1", automatico="20"):
    for mm2, amperes in ADMISIBLE.items():
        db.merge(CalibreCable(calibre_mm2=Decimal(mm2), corriente_maxima=Decimal(amperes)))
    equipo = Dispositivo(tablero_id=tablero.id, numero_serie=f"EQ-{codigo}")
    db.add(equipo); db.flush()
    c = Circuito(tablero_id=tablero.id, dispositivo_id=equipo.id, codigo=codigo, nombre="Taller",
                 corriente_automatico=Decimal(automatico),
                 calibre_cable_mm2=None if calibre is None else Decimal(calibre))
    db.add(c); db.flush()
    return c


def _medir(db, circuito, minuto, corriente, avisos=None):
    fila = {"dispositivo_id": circuito.dispositivo_id, "circuito_id": circuito.id,
            "medido_en": AHORA + timedelta(minutes=minuto), "voltaje_a": 220.0, "corriente_a": corriente,
            "potencia_activa": 220.0 * corriente}
    notificar = (lambda t, e: avisos.append(e)) if avisos is not None else None
    registrar_mediciones(db, [fila], notificar=notificar)


def _alarmas(db, circuito, tipo=None):
    consulta = select(Alarma).where(Alarma.circuito_id == circuito.id).order_by(Alarma.id)
    if tipo:
        consulta = consulta.where(Alarma.tipo == tipo)
    return db.scalars(consulta).all()


# ---------- El caso del taller ----------

def test_cable_mal_dimensionado_alarma_temperatura_aunque_la_corriente_no_alarme(db, escenario):
    c = _circuito(db, escenario["tableros"]["TA1"], "1.5", automatico="20")
    db.add(UmbralConfigurado(circuito_id=c.id, tipo_variable="corriente", valor_umbral=Decimal("20"))); db.flush()
    _medir(db, c, 0, 18.0)
    [alarma] = _alarmas(db, c)                                  # una sola: la de temperatura
    assert alarma.tipo == "temperatura_alta" and alarma.severidad == "critica" and not alarma.resuelto
    assert alarma.valor_medido == Decimal("87.60") and alarma.valor_umbral == Decimal("70.00")
    assert alarma.mensaje == ("Temperatura del conductor sobre el límite — cable 1,5 mm²: 87,6 °C estimados, "
                              "límite 70 °C, corriente 18,0 A")
    assert alarma.generado_en == AHORA
    assert _alarmas(db, c, "umbral_corriente") == []           # 18 A < 20 A: la corriente no alarma


def test_misma_corriente_con_cable_correcto_no_alarma(db, escenario):
    c = _circuito(db, escenario["tableros"]["TA1"], "4", automatico="25")
    _medir(db, c, 0, 18.0)                                     # 30 + 40·(18/25)² = 50,7 °C
    assert _alarmas(db, c) == []


def test_cable_justo_da_advertencia_moderada(db, escenario):
    c = _circuito(db, escenario["tableros"]["TA1"], "2.5")
    _medir(db, c, 0, 18.0)                                     # 30 + 40·(18/20)² = 62,4 °C
    [alarma] = _alarmas(db, c)
    assert alarma.severidad == "moderada" and alarma.valor_umbral == Decimal("60.00")
    assert alarma.mensaje.startswith("Temperatura del conductor cerca del límite (aviso desde 60 °C) — cable 2,5 mm²: 62,4 °C")


# ---------- Una sola alarma: sube a crítica, no se repite ----------

def test_advertencia_sube_a_critica_en_la_misma_alarma_y_se_avisa(db, escenario):
    c = _circuito(db, escenario["tableros"]["TA1"], "2.5")
    avisos = []
    _medir(db, c, 0, 18.0, avisos)                             # 62,4 °C → moderada
    _medir(db, c, 1, 22.0, avisos)                             # 78,4 °C → sube a crítica
    _medir(db, c, 2, 23.0, avisos)                             # sigue alto: no se repite ni se avisa
    _medir(db, c, 3, 18.0, avisos)                             # baja a 62,4 °C: sigue abierta y crítica
    [alarma] = _alarmas(db, c)
    assert alarma.severidad == "critica" and not alarma.resuelto and alarma.valor_medido == Decimal("78.40")
    assert alarma.generado_en == AHORA                         # conserva cuándo empezó
    eventos = [(e["accion"], e["severidad"]) for e in avisos if e["tipo"] == "alarma"]
    assert eventos == [("creada", "moderada"), ("actualizada", "critica")]


# ---------- Cierre automático con histéresis ----------

def test_se_resuelve_sola_bajo_la_advertencia_con_margen(db, escenario):
    c = _circuito(db, escenario["tableros"]["TA1"], "1.5")
    _medir(db, c, 0, 18.0)                                     # 87,6 °C → crítica
    _medir(db, c, 1, 13.0)                                     # 30 + 40·(13/15)² = 60,0 °C: sigue abierta
    _medir(db, c, 2, 12.9)                                     # 59,6 °C: bajo 60 pero sobre 58,8 → sigue
    assert not _alarmas(db, c)[0].resuelto
    _medir(db, c, 3, 10.0)                                     # 47,8 °C → se resuelve sola
    [alarma] = _alarmas(db, c)
    assert alarma.resuelto and alarma.resuelto_en == AHORA + timedelta(minutes=3) and alarma.resuelto_por is None
    _medir(db, c, 4, 18.0)                                     # vuelve a calentarse → alarma NUEVA
    assert [a.resuelto for a in _alarmas(db, c)] == [True, False]


def test_sin_calibre_no_hay_alarma_y_quitarlo_resuelve_la_abierta(db, escenario):
    sin = _circuito(db, escenario["tableros"]["TA1"], None, codigo="C2")
    _medir(db, sin, 0, 50.0)
    assert _alarmas(db, sin) == []
    c = _circuito(db, escenario["tableros"]["TA1"], "1.5")
    _medir(db, c, 0, 18.0)
    c.calibre_cable_mm2 = None; db.flush()
    _medir(db, c, 1, 18.0)
    [alarma] = _alarmas(db, c)
    assert alarma.resuelto


def test_no_toca_las_otras_alarmas_del_circuito(db, escenario):
    c = _circuito(db, escenario["tableros"]["TA1"], "1.5", automatico="16")
    db.add(UmbralConfigurado(circuito_id=c.id, tipo_variable="corriente", valor_umbral=Decimal("16"))); db.flush()
    _medir(db, c, 0, 18.0)                                     # supera el umbral Y el cable
    assert sorted(a.tipo for a in _alarmas(db, c)) == ["temperatura_alta", "umbral_corriente"]
    _medir(db, c, 1, 10.0)                                     # ambas se resuelven solas
    assert all(a.resuelto for a in _alarmas(db, c))


# ---------- Lo que ve el navegador ----------

def test_en_vivo_entrega_el_aviso_y_la_alarma_abierta(cliente_http, db, escenario):
    ta1 = escenario["tableros"]["TA1"]
    c = _circuito(db, ta1, "1.5")
    _medir(db, c, 0, 18.0)
    datos = cliente_http.get("/mediciones/estado-actual", params={"tablero_id": ta1.id},
                             headers=auth(escenario["usuarios"]["cli_a1"])).json()
    assert datos["temperatura_advertencia"] == 60.0 and datos["temperatura_max_aislacion"] == 70.0
    [alarma] = datos["alarmas_abiertas"]
    assert alarma["tipo"] == "temperatura_alta" and alarma["severidad"] == "critica" and alarma["circuito_id"] == c.id
    assert "87,6 °C" in alarma["mensaje"]

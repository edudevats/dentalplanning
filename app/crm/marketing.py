"""Estrategia de marketing del CRM: de dónde llegan los pacientes y cuánto rinden.

Cada paciente tiene su origen (`Paciente.estrategia_id`, del mismo catálogo de
estrategias que usan los ingresos). Con eso y la inversión mensual por
estrategia (`MarketingInversion`) se calcula, por estrategia:

  nuevos           pacientes captados en el periodo (primer contacto)
  convertidos      de ellos, los que ya vinieron (visita) o están activos/alta
  ingresos         lo que esos pacientes han pagado en total (valor de vida)
  inversion        lo invertido en la estrategia en los meses del periodo
  costo_paciente   inversion / convertidos
  roi              (ingresos - inversion) / inversion

Es una atribución de primer contacto: el paciente cuenta para la estrategia
por la que llegó, aunque después cada ingreso tenga su propia estrategia. El
reporte de Marketing de Reportes mide lo otro (ingresos por la estrategia del
ingreso); los dos se complementan.

Los montos solo los ve quien tiene acceso a ingresos (`ver_montos`).
"""
from collections import Counter, defaultdict
from datetime import date, timedelta, timezone

from sqlalchemy import func

from app.extensions import db
from app.crm.models import (
    MarketingInversion, Paciente, PacienteSeguimiento, PacienteVisita,
)
from app.crm.services import CrmError, CrmNotFound, sumar_meses
from app.facturacion.timezone_helper import MEXICO_TIMEZONE

SIN_ORIGEN = "Sin registrar"
# Mínimos para que una recomendación no salga de uno o dos pacientes.
MIN_CONVERTIDOS_ROI = 2
MIN_NUEVOS_CONVERSION = 3
UMBRAL_SIN_ORIGEN = 0.2


def parsear_mes(texto):
    """'2026-03' → date(2026, 3, 1)."""
    try:
        anio, mes = (int(x) for x in (texto or "").split("-"))
        return date(anio, mes, 1)
    except (TypeError, ValueError):
        raise CrmError("Mes inválido; usa el formato AAAA-MM")


def periodo(desde_txt, hasta_txt, hoy=None):
    """(primer día de `desde`, último día de `hasta`). Por defecto, los últimos 12 meses."""
    hoy = hoy or date.today()
    try:
        hasta = parsear_mes(hasta_txt) if hasta_txt else date(hoy.year, hoy.month, 1)
        desde = parsear_mes(desde_txt) if desde_txt else sumar_meses(hasta, -11)
        fin = sumar_meses(hasta, 1) - timedelta(days=1)
    except ValueError:  # años fuera de rango (0001, 9999-12…)
        raise CrmError("Periodo fuera de rango")
    if desde > hasta:
        raise CrmError("El inicio del periodo es posterior al final")
    return desde, fin


def _fecha_captacion(p, primera_visita):
    """Cuándo llegó el paciente.

    Los pacientes nuevos siempre traen fecha_primer_contacto. Los que no la
    tienen son históricos (anteriores a este campo o importados): para ellos
    vale su primera visita, y solo si no tienen ninguna, el día que se dieron
    de alta (en hora de México, no UTC).
    """
    if p.fecha_primer_contacto:
        return p.fecha_primer_contacto
    alta = (p.created_at.replace(tzinfo=timezone.utc).astimezone(MEXICO_TIMEZONE).date()
            if p.created_at else None)
    candidatos = [f for f in (primera_visita, alta) if f]
    return min(candidatos) if candidatos else None


def _estrategias(tenant_id):
    from app.ajustes.models import EstrategiaMarketing
    return EstrategiaMarketing.query.filter_by(tenant_id=tenant_id).order_by(
        EstrategiaMarketing.nombre
    ).all()


def _div(a, b, dec=2):
    return round(a / b, dec) if b else None


def reporte(tenant_id, desde, hasta, ver_montos):
    from app.edr.models import Ingreso

    estrategias = _estrategias(tenant_id)
    nombres = {e.id: e.nombre for e in estrategias}

    todos = Paciente.query.filter_by(tenant_id=tenant_id, eliminado=False).all()
    primera_visita = dict(db.session.query(
        PacienteVisita.paciente_id, func.min(PacienteVisita.fecha)
    ).filter(PacienteVisita.tenant_id == tenant_id).group_by(PacienteVisita.paciente_id).all())
    captados = [
        p for p in todos
        if (f := _fecha_captacion(p, primera_visita.get(p.id))) is not None
        and desde <= f <= hasta
    ]
    ids = [p.id for p in captados]

    ingresos_por_paciente = {}
    if ids:
        ingresos_por_paciente = dict(db.session.query(
            Ingreso.paciente_id, func.coalesce(func.sum(Ingreso.monto), 0.0)
        ).filter(
            Ingreso.tenant_id == tenant_id, Ingreso.paciente_id.in_(ids),
        ).group_by(Ingreso.paciente_id).all())

    inversion_por_estrategia = dict(db.session.query(
        MarketingInversion.estrategia_id, func.sum(MarketingInversion.monto)
    ).filter(
        MarketingInversion.tenant_id == tenant_id,
        MarketingInversion.mes >= desde, MarketingInversion.mes <= hasta,
    ).group_by(MarketingInversion.estrategia_id).all())

    acum = defaultdict(lambda: {"nuevos": 0, "convertidos": 0, "ingresos": 0.0})
    for p in captados:
        a = acum[p.estrategia_id]
        ingreso = float(ingresos_por_paciente.get(p.id) or 0.0)
        a["nuevos"] += 1
        # Convertido: ya vino, ya pagó o está en tratamiento/alta.
        if p.id in primera_visita or ingreso > 0 or p.estatus_crm in ("activo", "alta"):
            a["convertidos"] += 1
        a["ingresos"] += ingreso

    claves = [e.id for e in estrategias]
    if None in acum:
        claves.append(None)

    filas = []
    for eid in claves:
        a = acum.get(eid, {"nuevos": 0, "convertidos": 0, "ingresos": 0.0})
        inversion = float(inversion_por_estrategia.get(eid) or 0.0)
        filas.append({
            "estrategia_id": eid,
            "nombre": nombres.get(eid, SIN_ORIGEN),
            "nuevos": a["nuevos"],
            "convertidos": a["convertidos"],
            "tasa_conversion": _div(a["convertidos"] * 100, a["nuevos"], 1),
            "ingresos": round(a["ingresos"], 2),
            "ingreso_promedio": _div(a["ingresos"], a["convertidos"]),
            "inversion": round(inversion, 2),
            # Sin inversión capturada no hay costo que calcular (no es "gratis").
            "costo_paciente": _div(inversion, a["convertidos"]) if inversion else None,
            "roi": _div(a["ingresos"] - inversion, inversion) if inversion else None,
        })
    filas.sort(key=lambda f: (f["estrategia_id"] is None, -f["nuevos"], f["nombre"].lower()))

    tot_nuevos = sum(f["nuevos"] for f in filas)
    tot_conv = sum(f["convertidos"] for f in filas)
    tot_ing = sum(f["ingresos"] for f in filas)
    tot_inv = sum(f["inversion"] for f in filas)
    # Costo y ROI totales solo con las estrategias en las que se invirtió: los
    # pacientes sin origen o de canales sin costo no los "pagó" la publicidad.
    pagadas = [f for f in filas if f["estrategia_id"] is not None and f["inversion"] > 0]
    conv_pagadas = sum(f["convertidos"] for f in pagadas)
    ing_pagadas = sum(f["ingresos"] for f in pagadas)
    totales = {
        "nuevos": tot_nuevos,
        "convertidos": tot_conv,
        "tasa_conversion": _div(tot_conv * 100, tot_nuevos, 1),
        "ingresos": round(tot_ing, 2),
        "inversion": round(tot_inv, 2),
        "ingresos_con_inversion": round(ing_pagadas, 2),
        "costo_paciente": _div(tot_inv, conv_pagadas) if tot_inv else None,
        "roi": _div(ing_pagadas - tot_inv, tot_inv) if tot_inv else None,
        "sin_origen": acum[None]["nuevos"] if None in acum else 0,
    }

    resultado = {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "montos_visibles": bool(ver_montos),
        "estrategias": filas,
        "totales": totales,
        "referidores": _referidores(captados, todos),
        "motivos_baja": _motivos_baja(todos),
        "seguimientos": _efectividad_seguimientos(tenant_id, desde, hasta),
    }
    resultado["recomendaciones"] = _recomendaciones(filas, totales, resultado["referidores"],
                                                    ver_montos)
    if not ver_montos:
        for f in filas:
            for k in ("ingresos", "ingreso_promedio", "inversion", "costo_paciente", "roi"):
                f[k] = None
        for k in ("ingresos", "inversion", "ingresos_con_inversion", "costo_paciente", "roi"):
            totales[k] = None
    return resultado


def _referidores(captados, todos):
    """Pacientes que más refirieron a otros captados en el periodo (top 10)."""
    conteo = Counter(p.referido_por_id for p in captados if p.referido_por_id)
    nombres = {p.id: p.nombre for p in todos}
    return [
        {"paciente_id": pid, "nombre": nombres.get(pid, "—"), "referidos": n}
        for pid, n in conteo.most_common(10)
        if pid in nombres
    ]


def _motivos_baja(todos):
    conteo = Counter(
        p.motivo_baja or "sin_motivo" for p in todos if p.estatus_crm == "baja"
    )
    return [{"motivo": m, "pacientes": n} for m, n in conteo.most_common()]


def _efectividad_seguimientos(tenant_id, desde, hasta):
    """Por motivo: seguimientos cerrados en el periodo y cuántos terminaron en cita."""
    filas = db.session.query(
        PacienteSeguimiento.motivo, PacienteSeguimiento.resultado, func.count()
    ).join(Paciente, Paciente.id == PacienteSeguimiento.paciente_id).filter(
        PacienteSeguimiento.tenant_id == tenant_id,
        PacienteSeguimiento.completado.is_(True),
        PacienteSeguimiento.fecha_completado >= desde,
        PacienteSeguimiento.fecha_completado <= hasta,
        Paciente.eliminado.is_(False),
    ).group_by(PacienteSeguimiento.motivo, PacienteSeguimiento.resultado).all()
    acum = defaultdict(lambda: {"total": 0, "agendo": 0, "sin_resultado": 0})
    for motivo, res, n in filas:
        a = acum[motivo or "otro"]
        a["total"] += n
        if res == "agendo":
            a["agendo"] += n
        elif res is None:
            a["sin_resultado"] += n
    return sorted((
        {"motivo": m, **a, "tasa_cita": _div(a["agendo"] * 100, a["total"], 1)}
        for m, a in acum.items()
    ), key=lambda x: -x["total"])


def _recomendaciones(filas, totales, referidores, ver_montos):
    """Lecturas simples del reporte, en orden de importancia."""
    recs = []
    con_origen = [f for f in filas if f["estrategia_id"] is not None]

    if ver_montos:
        rentables = [f for f in con_origen
                     if f["roi"] is not None and f["convertidos"] >= MIN_CONVERTIDOS_ROI]
        if rentables:
            mejor = max(rentables, key=lambda f: f["roi"])
            if mejor["roi"] > 0:
                recs.append({
                    "tipo": "potenciar",
                    "texto": (f"Potencia {mejor['nombre']}: cada $1 invertido ha regresado "
                              f"${mejor['roi'] + 1:,.2f} en ingresos de sus pacientes."),
                })
        for f in con_origen:
            if f["inversion"] > 0 and f["convertidos"] == 0:
                recs.append({
                    "tipo": "revisar",
                    "texto": (f"Revisa {f['nombre']}: se invirtieron ${f['inversion']:,.2f} "
                              "y aún no llega ningún paciente."),
                })
            elif f["roi"] is not None and f["roi"] < 0 and f["convertidos"] > 0:
                recs.append({
                    "tipo": "revisar",
                    "texto": (f"Revisa {f['nombre']}: sus pacientes han dejado menos de lo "
                              "invertido (ROI negativo)."),
                })

    convierten = [f for f in con_origen
                  if f["nuevos"] >= MIN_NUEVOS_CONVERSION and f["tasa_conversion"] is not None]
    if convierten:
        mejor = max(convierten, key=lambda f: f["tasa_conversion"])
        recs.append({
            "tipo": "potenciar",
            "texto": (f"{mejor['nombre']} es la que mejor convierte: "
                      f"{mejor['tasa_conversion']:g}% de sus contactos ya vinieron a consulta."),
        })
        peor = min(convierten, key=lambda f: f["tasa_conversion"])
        if peor is not mejor and peor["tasa_conversion"] < 50:
            recs.append({
                "tipo": "revisar",
                "texto": (f"De {peor['nombre']} solo {peor['tasa_conversion']:g}% llega a "
                          "consulta: dales seguimiento rápido (mismo día) a esos contactos."),
            })

    if referidores:
        top = referidores[0]
        recs.append({
            "tipo": "potenciar",
            "texto": (f"{top['nombre']} te ha referido {top['referidos']} paciente(s). "
                      "Un programa de referidos (descuento o regalo) suele ser el canal más barato."),
        })

    if totales["nuevos"] and totales["sin_origen"] / totales["nuevos"] > UMBRAL_SIN_ORIGEN:
        pct = round(totales["sin_origen"] * 100 / totales["nuevos"])
        recs.append({
            "tipo": "dato",
            "texto": (f"{pct}% de los pacientes nuevos no tienen origen registrado. "
                      "Pregunta \"¿cómo nos conociste?\" en la primera llamada para medir mejor."),
        })
    return recs


# ── Inversión mensual por estrategia ──

def listar_inversiones(tenant_id, desde, hasta):
    filas = MarketingInversion.query.filter(
        MarketingInversion.tenant_id == tenant_id,
        MarketingInversion.mes >= desde, MarketingInversion.mes <= hasta,
    ).order_by(MarketingInversion.mes.desc()).all()
    return [_dump_inversion(i) for i in filas]


def _dump_inversion(i):
    return {
        "id": i.id,
        "estrategia_id": i.estrategia_id,
        "estrategia_nombre": i.estrategia.nombre if i.estrategia else None,
        "mes": i.mes.strftime("%Y-%m"),
        "monto": i.monto,
        "notas": i.notas,
    }


def guardar_inversion(tenant_id, data, usuario_id=None):
    """Alta o reemplazo de la inversión de una estrategia en un mes (una por mes)."""
    from app.ajustes.models import EstrategiaMarketing
    if not EstrategiaMarketing.query.filter_by(
        id=data["estrategia_id"], tenant_id=tenant_id
    ).first():
        raise CrmError("Estrategia de marketing no encontrada")
    mes = parsear_mes(data["mes"])
    inv = MarketingInversion.query.filter_by(
        tenant_id=tenant_id, estrategia_id=data["estrategia_id"], mes=mes
    ).first()
    if not inv:
        inv = MarketingInversion(
            tenant_id=tenant_id, estrategia_id=data["estrategia_id"], mes=mes,
            created_by=usuario_id,
        )
        db.session.add(inv)
    inv.monto = round(float(data["monto"]), 2)
    inv.notas = (data.get("notas") or "").strip() or None
    db.session.commit()
    return _dump_inversion(inv)


def eliminar_inversion(tenant_id, inversion_id):
    inv = MarketingInversion.query.filter_by(id=inversion_id, tenant_id=tenant_id).first()
    if not inv:
        raise CrmNotFound("Inversión no encontrada")
    db.session.delete(inv)
    db.session.commit()

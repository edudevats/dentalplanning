from datetime import date
from io import BytesIO

from flask import Blueprint, request, jsonify, g, send_file
from marshmallow import ValidationError
from sqlalchemy import extract, func
from sqlalchemy.orm import joinedload
from app.extensions import db
from app.auth.models import Tenant
from app.middleware.tenant import require_auth
from app.edr.models import Ingreso, GastoOperativo, PagoDoctor
from app.tratamientos.models import Tratamiento
from app.configuracion.models import ConfigConsultorio
from app.ajustes.models import DistribucionConfig, DistribucionCategoria, DIST_CATEGORIAS_DEFAULT, EstrategiaMarketing
from app.engine.pricing_engine import generar_dashboard_ganancias
# parse_mes y el Estado de Resultados canónico viven en el núcleo contable
from app.engine.accounting import parse_mes as _parse_mes, estado_resultados, filtro_mes, reparto_iva
from app.edr.recurrentes import generar_pendientes_seguro
from app.facturacion.iva import iva_de

dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/api/v1")


# ── DASHBOARD GANANCIAS (réplica hoja Ganancias del Excel PRECIOS) ──

@dashboard_bp.route("/dashboard/ganancias", methods=["GET"])
@require_auth
def ganancias():
    config = ConfigConsultorio.query.filter_by(tenant_id=g.tenant_id).first()
    if not config:
        return jsonify({"error": "Configuración del consultorio no encontrada"}), 404
    tratamientos = Tratamiento.query.filter_by(tenant_id=g.tenant_id).all()

    comisiones_str = request.args.get("comision", "0,20,30")
    comisiones = [int(c) / 100 for c in comisiones_str.split(",")]

    tx_con_materiales = [(tx, tx.materiales) for tx in tratamientos]
    result = generar_dashboard_ganancias(config, tx_con_materiales, comisiones)
    return jsonify(result)


# ── RESUMEN MENSUAL (réplica hoja RESUMEN del Excel EDR) ──

def venta_ajustada(ingreso):
    """(venta_contable, iva_al_sat) de un ingreso.

    El IVA de un facturable gravado NO timbrado se queda como ingreso; si está
    timbrado, el IVA se va al SAT (no es ingreso). Requiere `ingreso.ticket`.
    """
    iva = iva_de(ingreso.monto or 0.0, ingreso.tipo_servicio, ingreso.factura)
    timbrado = bool(ingreso.ticket and ingreso.ticket.estado == "timbrada")
    return reparto_iva(ingreso.monto or 0.0, iva, timbrado)


@dashboard_bp.route("/reportes/resumen-mensual", methods=["GET"])
@require_auth
def resumen_mensual():
    year, month = _parse_mes(request.args.get("mes"))
    return jsonify(calcular_resumen_mensual(g.tenant_id, year, month))


def calcular_resumen_mensual(tenant_id, year, month):
    """Resumen mensual (hoja RESUMEN del EDR). Lo usan la pantalla y el MCP."""
    generar_pendientes_seguro(tenant_id)

    # Ingresos
    # eager-load metodo_pago (efectivo vs banco) y ticket (estado timbrado para el IVA)
    ingresos = Ingreso.query.options(
        joinedload(Ingreso.metodo_pago),
        joinedload(Ingreso.ticket),
    ).filter(
        Ingreso.tenant_id == tenant_id,
        *filtro_mes(Ingreso.fecha, year, month),
    ).all()

    venta_por_ingreso = {}
    iva_por_regresar_al_sat = 0.0
    for i in ingresos:
        venta, iva_sat = venta_ajustada(i)
        venta_por_ingreso[i.id] = venta
        iva_por_regresar_al_sat += iva_sat

    total_ingresos = sum(venta_por_ingreso.values())
    total_comisiones_bancarias = sum(i.comision_bancaria for i in ingresos)
    total_comisiones_doctores = sum(i.comision_doctor for i in ingresos)

    # Desglose efectivo vs banco (sobre la venta ajustada, para que sumen el total)
    ingresos_efectivo = sum(
        venta_por_ingreso[i.id] for i in ingresos
        if i.metodo_pago and i.metodo_pago.nombre.lower() == "efectivo"
    )
    ingresos_banco = total_ingresos - ingresos_efectivo

    # Gastos operativos
    gastos = GastoOperativo.query.filter(
        GastoOperativo.tenant_id == tenant_id,
        *filtro_mes(GastoOperativo.fecha, year, month),
    ).all()
    def _es_impuesto(g_):
        return bool(g_.concepto and g_.concepto.es_impuesto)
    total_impuestos = sum(g_.monto for g_ in gastos if _es_impuesto(g_))
    # El impuesto es un gasto fijo MÁS: cuenta en los totales de gastos como
    # cualquier otro y reduce la utilidad neta. Solo se separa en una línea del
    # Estado de Resultados para mostrar cuánto se pagó.
    total_gastos_fijos = sum(g_.monto for g_ in gastos if g_.tipo == "fijo")
    total_gastos_variables = sum(g_.monto for g_ in gastos if g_.tipo == "variable")
    # Para la fila "Gastos Fijos" del EdR (sin el impuesto que sea fijo, porque
    # ese va en su propia línea). Nunca negativo: es un subconjunto de los fijos.
    impuestos_fijos = sum(
        g_.monto for g_ in gastos if g_.tipo == "fijo" and _es_impuesto(g_)
    )
    gastos_fijos_edr = total_gastos_fijos - impuestos_fijos

    # Pagos a doctores (unificados: salario + comision)
    pagos = PagoDoctor.query.filter(
        PagoDoctor.tenant_id == tenant_id,
        *filtro_mes(PagoDoctor.fecha, year, month),
    ).all()
    total_pagos_doctores   = sum(p.monto for p in pagos)
    pagos_doctores_salarios  = sum(p.monto for p in pagos if p.tipo == "salario")
    pagos_doctores_comisiones = sum(p.monto for p in pagos if p.tipo == "comision")

    # ── ESTADO DE RESULTADOS (definición ÚNICA en app/engine/accounting.py) ──
    # La misma función calcula utilidad_neta para el resumen, el trimestral y
    # la distribución, así que SIEMPRE significan lo mismo.
    config = ConfigConsultorio.query.filter_by(tenant_id=tenant_id).first()
    tasa_impuesto = config.tasa_impuesto_pct if config else 0

    # Base de caja: la comisión del doctor es gasto SOLO cuando se paga (vía
    # PagoDoctor en su fecha real), no cuando se crea el ingreso. Por eso
    # comisiones_especialistas=0 aquí — igual que el anual y el trimestral —
    # para no contar la comisión dos veces. total_comisiones_doctores se sigue
    # devolviendo abajo como dato informativo (comisión generada del mes).
    er = estado_resultados(
        ventas=total_ingresos,
        comisiones_bancarias=total_comisiones_bancarias,
        comisiones_especialistas=0,
        gastos_variables=total_gastos_variables,
        gastos_fijos=total_gastos_fijos,
        pagos_doctores=total_pagos_doctores,
        tasa_impuesto_pct=tasa_impuesto,
        impuestos=total_impuestos,
    )

    ventas_totales = total_ingresos
    gastos_variables_er = er["gastos_variables_totales"]
    utilidad_bruta = er["utilidad_bruta"]
    pct_utilidad_bruta = er["pct_utilidad_bruta"]
    # El impuesto ya está dentro de gastos_fijos: utilidad_neta queda DESPUÉS de
    # impuestos (ganancia neta y base de distribución). utilidad_antes_impuestos
    # es solo para la fila del reporte.
    utilidad_antes_impuestos = er["utilidad_antes_impuestos"]
    utilidad_neta = er["utilidad_neta"]
    utilidad_despues_impuestos = er["utilidad_despues_impuestos"]
    pct_utilidad = er["pct_utilidad"]

    total_egresos = gastos_variables_er + total_gastos_fijos
    punto_equilibrio = er["punto_equilibrio"]
    cincuenta_pct_ventas = ventas_totales * 0.5

    # Balance diario
    balance_diario = {}
    for i in ingresos:
        day = i.fecha.isoformat()
        if day not in balance_diario:
            balance_diario[day] = {"ingresos": 0, "egresos": 0}
        balance_diario[day]["ingresos"] += venta_por_ingreso[i.id]
        # La comisión del doctor NO es egreso aquí (base de caja): se cuenta
        # como egreso cuando se paga, en el bucle de PagoDoctor de abajo.
        balance_diario[day]["egresos"] += i.comision_bancaria
    for g_ in gastos:
        day = g_.fecha.isoformat()
        if day not in balance_diario:
            balance_diario[day] = {"ingresos": 0, "egresos": 0}
        balance_diario[day]["egresos"] += g_.monto
    for p in pagos:
        day = p.fecha.isoformat()
        if day not in balance_diario:
            balance_diario[day] = {"ingresos": 0, "egresos": 0}
        balance_diario[day]["egresos"] += p.monto

    balance_list = []
    saldo_acum = 0
    for day in sorted(balance_diario.keys()):
        d = balance_diario[day]
        saldo_acum += d["ingresos"] - d["egresos"]
        balance_list.append({
            "fecha": day,
            "ingresos": round(d["ingresos"], 2),
            "egresos": round(d["egresos"], 2),
            "saldo_acumulado": round(saldo_acum, 2),
        })

    return {
        "mes": f"{year}-{month:02d}",
        # ── Ingresos ──
        "total_ingresos": round(total_ingresos, 2),
        "total_comisiones_bancarias": round(total_comisiones_bancarias, 2),
        "total_comisiones_especialistas": round(total_comisiones_doctores, 2),
        "ingresos_efectivo": round(ingresos_efectivo, 2),
        "ingresos_banco": round(ingresos_banco, 2),
        "iva_por_regresar_al_sat": round(iva_por_regresar_al_sat, 2),
        # ── Egresos ──
        "gastos_fijos": round(total_gastos_fijos, 2),
        "gastos_variables": round(total_gastos_variables, 2),
        "impuestos": round(total_impuestos, 2),
        # Pagos a doctores: métrica unificada + desglose por tipo
        "total_pagos_doctores": round(total_pagos_doctores, 2),
        "pagos_doctores_desglose": {
            "salarios":  round(pagos_doctores_salarios, 2),
            "comisiones": round(pagos_doctores_comisiones, 2),
        },
        "total_egresos": round(total_egresos, 2),
        "utilidad_neta": round(utilidad_neta, 2),
        # ── Estado de Resultados ──
        "estado_de_resultados": {
            "ventas_totales": round(ventas_totales, 2),
            "gastos_variables": round(gastos_variables_er, 2),
            "utilidad_bruta": round(utilidad_bruta, 2),
            "pct_utilidad_bruta": round(pct_utilidad_bruta, 4),
            # Gastos Fijos del EdR EXCLUYE el impuesto fijo (el impuesto va en su línea)
            "gastos_fijos": round(gastos_fijos_edr, 2),
            "utilidad_antes_impuestos": round(utilidad_antes_impuestos, 2),
            # Impuestos: monto REAL registrado (su propia línea, no reduce utilidad_neta)
            "tasa_impuesto_pct": tasa_impuesto,
            "impuestos": round(er["impuestos"], 2),
            "impuestos_estimados": round(er["impuestos_estimados"], 2),
            "pct_utilidad": round(pct_utilidad, 4),
            "utilidad_despues_impuestos": round(utilidad_despues_impuestos, 2),
        },
        # ── Punto de Equilibrio ──
        "punto_de_equilibrio": {
            "punto_equilibrio": round(punto_equilibrio, 2),
            "cincuenta_pct_ventas": round(cincuenta_pct_ventas, 2),
        },
        "balance_diario": balance_list,
    }


# ── REPORTES TRIMESTRALES (réplica hoja %TRIMESTRALES) ──

@dashboard_bp.route("/reportes/trimestral", methods=["GET"])
@require_auth
def trimestral():
    generar_pendientes_seguro(g.tenant_id)
    year = request.args.get("year", date.today().year, type=int)

    # Una consulta agregada por tabla con GROUP BY mes (antes: 48 = 4 × 12).
    # El WHERE filtra por rango de TODO el año (sargable, usa el índice
    # (tenant_id, fecha)); extract() se usa SOLO en GROUP BY/SELECT sobre las
    # filas ya seleccionadas, así que NO impide el uso del índice.
    ini = date(year, 1, 1)
    fin = date(year + 1, 1, 1)

    # Ingresos: monto y comisión bancaria en una sola pasada.
    ing_rows = db.session.query(
        extract("month", Ingreso.fecha).label("mes"),
        func.coalesce(func.sum(Ingreso.monto), 0).label("total"),
        func.coalesce(func.sum(Ingreso.comision_bancaria), 0).label("comis"),
    ).filter(
        Ingreso.tenant_id == g.tenant_id,
        Ingreso.fecha >= ini, Ingreso.fecha < fin,
    ).group_by(extract("month", Ingreso.fecha)).all()
    ing_por_mes = {int(r.mes): (float(r.total), float(r.comis)) for r in ing_rows}

    gas_rows = db.session.query(
        extract("month", GastoOperativo.fecha).label("mes"),
        func.coalesce(func.sum(GastoOperativo.monto), 0).label("total"),
    ).filter(
        GastoOperativo.tenant_id == g.tenant_id,
        GastoOperativo.fecha >= ini, GastoOperativo.fecha < fin,
    ).group_by(extract("month", GastoOperativo.fecha)).all()
    gas_por_mes = {int(r.mes): float(r.total) for r in gas_rows}

    pag_rows = db.session.query(
        extract("month", PagoDoctor.fecha).label("mes"),
        func.coalesce(func.sum(PagoDoctor.monto), 0).label("total"),
    ).filter(
        PagoDoctor.tenant_id == g.tenant_id,
        PagoDoctor.fecha >= ini, PagoDoctor.fecha < fin,
    ).group_by(extract("month", PagoDoctor.fecha)).all()
    pag_por_mes = {int(r.mes): float(r.total) for r in pag_rows}

    meses = []
    for month in range(1, 13):
        # Base de caja: solo la comisión bancaria es gasto al crear el ingreso.
        # La comisión del doctor se cuenta cuando se paga (vía PagoDoctor).
        total_ing, total_comisiones = ing_por_mes.get(month, (0.0, 0.0))
        total_gas = gas_por_mes.get(month, 0.0)
        total_pagos_doc = pag_por_mes.get(month, 0.0)

        # utilidad_neta con la MISMA definición que el resumen y la distribución.
        # Aquí los gastos operativos van lumpeados (el trimestral no separa
        # fijo/variable) e INCLUYEN el impuesto como un gasto más, así que
        # utilidad_neta queda después de impuestos igual que en el resumen.
        er = estado_resultados(
            ventas=total_ing,
            comisiones_bancarias=total_comisiones,
            comisiones_especialistas=0,
            gastos_variables=total_gas,
            gastos_fijos=0,
            pagos_doctores=total_pagos_doc,
        )

        meses.append({
            "mes": month,
            "total": round(total_ing, 2),
            "gastos": round(total_gas, 2),
            "utilidad_neta": round(er["utilidad_neta"], 2),
        })

    # Trimestrales
    trimestres = []
    for t in range(4):
        start = t * 3
        meses_trim = meses[start:start + 3]
        total_trim = sum(m["total"] for m in meses_trim)
        total_gas_trim = sum(m["gastos"] for m in meses_trim)
        count_nonzero = sum(1 for m in meses_trim if m["total"] > 0)
        count_gas_nonzero = sum(1 for m in meses_trim if m["gastos"] > 0)
        promedio = total_trim / count_nonzero if count_nonzero > 0 else 0
        promedio_gas = total_gas_trim / count_gas_nonzero if count_gas_nonzero > 0 else 0
        trimestres.append({
            "trimestre": t + 1,
            "total": round(total_trim, 2),
            "promedio": round(promedio, 2),
            "total_gastos": round(total_gas_trim, 2),
            "promedio_gastos": round(promedio_gas, 2),
        })

    # % de crecimiento mes a mes
    crecimiento = []
    for i in range(1, 12):
        prev = meses[i - 1]["total"]
        curr = meses[i]["total"]
        pct = ((curr - prev) / prev) if prev > 0 else 0
        crecimiento.append({
            "de_mes": i,
            "a_mes": i + 1,
            "porcentaje": round(pct, 4),
        })

    total_anual = sum(m["total"] for m in meses)
    count_nonzero = sum(1 for m in meses if m["total"] > 0)

    return jsonify({
        "year": year,
        "meses": meses,
        "trimestres": trimestres,
        "crecimiento": crecimiento,
        "total_anual": round(total_anual, 2),
        "promedio_mensual": round(total_anual / count_nonzero, 2) if count_nonzero > 0 else 0,
    })


# ── DISTRIBUCIÓN DE INGRESOS (réplica sistema de ahorro del Excel) ──

@dashboard_bp.route("/reportes/distribucion", methods=["GET"])
@require_auth
def distribucion():
    generar_pendientes_seguro(g.tenant_id)
    year, month = _parse_mes(request.args.get("mes"))

    total_ingresos = db.session.query(
        func.coalesce(func.sum(Ingreso.monto), 0)
    ).filter(
        Ingreso.tenant_id == g.tenant_id,
        *filtro_mes(Ingreso.fecha, year, month),
    ).scalar()

    total_gastos_var = db.session.query(
        func.coalesce(func.sum(GastoOperativo.monto), 0)
    ).filter(
        GastoOperativo.tenant_id == g.tenant_id,
        GastoOperativo.tipo == "variable",
        *filtro_mes(GastoOperativo.fecha, year, month),
    ).scalar()

    # Base de caja: solo la comisión bancaria es gasto al crear el ingreso.
    # La comisión del doctor se cuenta cuando se paga (vía PagoDoctor).
    total_comisiones = db.session.query(
        func.coalesce(func.sum(Ingreso.comision_bancaria), 0)
    ).filter(
        Ingreso.tenant_id == g.tenant_id,
        *filtro_mes(Ingreso.fecha, year, month),
    ).scalar()

    total_gastos_fijos = db.session.query(
        func.coalesce(func.sum(GastoOperativo.monto), 0)
    ).filter(
        GastoOperativo.tenant_id == g.tenant_id,
        GastoOperativo.tipo == "fijo",
        *filtro_mes(GastoOperativo.fecha, year, month),
    ).scalar()

    total_pagos_doc = db.session.query(
        func.coalesce(func.sum(PagoDoctor.monto), 0)
    ).filter(
        PagoDoctor.tenant_id == g.tenant_id,
        *filtro_mes(PagoDoctor.fecha, year, month),
    ).scalar()

    # ingreso_neto = utilidad_neta canónica (misma función que el resumen). Los
    # gastos INCLUYEN el impuesto (un gasto más), así que ingreso_neto queda
    # después de impuestos, igual que el resumen ⇒ invariante preservada.
    er = estado_resultados(
        ventas=float(total_ingresos),
        comisiones_bancarias=float(total_comisiones),
        comisiones_especialistas=0,
        gastos_variables=float(total_gastos_var),
        gastos_fijos=float(total_gastos_fijos),
        pagos_doctores=float(total_pagos_doc),
    )
    ingreso_neto = er["utilidad_neta"]

    # Use DistribucionCategoria (dynamic) — falls back to DistribucionConfig if not seeded yet
    cats = DistribucionCategoria.query.filter_by(
        tenant_id=g.tenant_id
    ).order_by(DistribucionCategoria.sort_order).all()

    if cats:
        cat_list = [{"id": c.id, "nombre": c.nombre, "color": c.color, "porcentaje": float(c.porcentaje)} for c in cats]
    else:
        # Fallback: read from legacy DistribucionConfig
        dist_cfg = DistribucionConfig.query.filter_by(tenant_id=g.tenant_id).first()
        cat_list = [
            {
                "id": None,
                "nombre": d["nombre"],
                "color": d["color"],
                "porcentaje": float(getattr(dist_cfg, d["clave"], d["porcentaje"])) if dist_cfg else float(d["porcentaje"]),
            }
            for d in DIST_CATEGORIAS_DEFAULT
        ]

    # Build dynamic categorias response
    categorias_resp = [
        {
            "id": c["id"],
            "nombre": c["nombre"],
            "color": c["color"],
            "porcentaje": c["porcentaje"],
            "monto": round(ingreso_neto * c["porcentaje"] / 100, 2),
        }
        for c in cat_list
    ]

    # Legacy keys kept for backward compat with existing consumers
    legacy_pcts = {c["nombre"].lower().replace(" ", "_"): c["porcentaje"] for c in cat_list}
    legacy_dist = {c["nombre"].lower().replace(" ", "_"): round(ingreso_neto * c["porcentaje"] / 100, 2) for c in cat_list}

    return jsonify({
        "mes": f"{year}-{month:02d}",
        "ingreso_neto": round(ingreso_neto, 2),
        "categorias": categorias_resp,
        "distribucion": legacy_dist,
        "porcentajes": legacy_pcts,
    })


# ── MARKETING (réplica reporte por estrategia) ──

@dashboard_bp.route("/reportes/marketing", methods=["GET"])
@require_auth
def marketing():
    year, month = _parse_mes(request.args.get("mes"))

    # eager-load estrategia: se accede por fila al agrupar
    ingresos = Ingreso.query.options(
        joinedload(Ingreso.estrategia)
    ).filter(
        Ingreso.tenant_id == g.tenant_id,
        *filtro_mes(Ingreso.fecha, year, month),
    ).all()

    por_estrategia = {}
    for i in ingresos:
        nombre = i.estrategia.nombre if i.estrategia else "Sin estrategia"
        if nombre not in por_estrategia:
            por_estrategia[nombre] = {"cantidad": 0, "total": 0}
        por_estrategia[nombre]["cantidad"] += 1
        por_estrategia[nombre]["total"] += i.monto

    result = [
        {"estrategia": k, "cantidad": v["cantidad"], "total": round(v["total"], 2)}
        for k, v in sorted(por_estrategia.items(), key=lambda x: -x[1]["total"])
    ]

    return jsonify({"mes": f"{year}-{month:02d}", "por_estrategia": result})


# ── MARKETING ANUAL (12 meses, apilado por estrategia) ──

@dashboard_bp.route("/reportes/marketing/anual", methods=["GET"])
@require_auth
def marketing_anual():
    year = request.args.get("year", date.today().year, type=int)
    ini = date(year, 1, 1)
    fin = date(year + 1, 1, 1)

    # Una sola consulta agregada por (mes, estrategia). outerjoin para
    # conservar ingresos sin estrategia (estrategia_id NULL).
    rows = db.session.query(
        extract("month", Ingreso.fecha).label("mes"),
        EstrategiaMarketing.nombre.label("estrategia"),
        func.count(Ingreso.id).label("cantidad"),
        func.coalesce(func.sum(Ingreso.monto), 0).label("total"),
    ).outerjoin(
        EstrategiaMarketing, Ingreso.estrategia_id == EstrategiaMarketing.id
    ).filter(
        Ingreso.tenant_id == g.tenant_id,
        Ingreso.fecha >= ini, Ingreso.fecha < fin,
    ).group_by(
        extract("month", Ingreso.fecha), EstrategiaMarketing.nombre
    ).all()

    # meses[mes][estrategia] = total ; totales[estrategia] = {cantidad, total}
    meses_map = {m: {} for m in range(1, 13)}
    totales = {}
    for r in rows:
        nombre = r.estrategia or "Sin estrategia"
        mes = int(r.mes)
        total = round(float(r.total), 2)
        meses_map[mes][nombre] = round(meses_map[mes].get(nombre, 0) + total, 2)
        if nombre not in totales:
            totales[nombre] = {"cantidad": 0, "total": 0}
        totales[nombre]["cantidad"] += int(r.cantidad)
        totales[nombre]["total"] = round(totales[nombre]["total"] + total, 2)

    totales_list = [
        {"estrategia": k, "cantidad": v["cantidad"], "total": v["total"]}
        for k, v in sorted(totales.items(), key=lambda x: -x[1]["total"])
    ]
    estrategias = [t["estrategia"] for t in totales_list]
    meses = [{"mes": m, "por_estrategia": meses_map[m]} for m in range(1, 13)]

    return jsonify({
        "anio": year,
        "estrategias": estrategias,
        "meses": meses,
        "totales": totales_list,
    })


# ── TRATAMIENTOS REALIZADOS (réplica hoja TRATAMIENTOS del EDR) ──

@dashboard_bp.route("/reportes/tratamientos-realizados", methods=["GET"])
@require_auth
def tratamientos_realizados():
    year, month = _parse_mes(request.args.get("mes"))

    ingresos = Ingreso.query.filter(
        Ingreso.tenant_id == g.tenant_id,
        *filtro_mes(Ingreso.fecha, year, month),
    ).all()

    por_tx = {}
    for i in ingresos:
        nombre = i.nombre_tratamiento or "Otro"
        if nombre not in por_tx:
            por_tx[nombre] = {"cantidad": 0, "total": 0}
        por_tx[nombre]["cantidad"] += 1
        por_tx[nombre]["total"] += i.monto

    result = [
        {"tratamiento": k, "cantidad": v["cantidad"], "ingreso": round(v["total"], 2)}
        for k, v in sorted(por_tx.items(), key=lambda x: -x[1]["total"])
    ]

    return jsonify({
        "mes": f"{year}-{month:02d}",
        "tratamientos": result,
        "total_general": round(sum(r["ingreso"] for r in result), 2),
    })


# ── GASTOS POR CONCEPTO (dona "Principales gastos" del dashboard) ──

@dashboard_bp.route("/reportes/gastos-por-concepto", methods=["GET"])
@require_auth
def gastos_por_concepto():
    """Gastos operativos del mes agrupados por concepto, de mayor a menor.

    Suma los mismos registros que la tarjeta "Gastos Operativos" del resumen
    mensual (impuestos incluidos); los pagos a doctores van aparte.
    """
    year, month = _parse_mes(request.args.get("mes"))
    generar_pendientes_seguro(g.tenant_id)

    gastos = GastoOperativo.query.options(
        joinedload(GastoOperativo.concepto),
    ).filter(
        GastoOperativo.tenant_id == g.tenant_id,
        *filtro_mes(GastoOperativo.fecha, year, month),
    ).all()

    por_concepto = {}
    for gasto in gastos:
        if gasto.concepto:
            nombre = gasto.concepto.nombre
        else:
            nombre = (gasto.concepto_nombre or "").strip() or "Sin concepto"
        fila = por_concepto.setdefault(nombre, {"monto": 0.0, "movimientos": 0})
        fila["monto"] += gasto.monto or 0.0
        fila["movimientos"] += 1

    total = sum(f["monto"] for f in por_concepto.values())
    conceptos = [
        {
            "concepto": nombre,
            "monto": round(f["monto"], 2),
            "pct_del_total": round(f["monto"] / total * 100, 1) if total else 0,
            "movimientos": f["movimientos"],
        }
        for nombre, f in sorted(por_concepto.items(), key=lambda kv: -kv[1]["monto"])
    ]

    return jsonify({
        "mes": f"{year}-{month:02d}",
        "total_gastos": round(total, 2),
        "conceptos": conceptos,
    })


# Tope del cuerpo del POST del PDF (las gráficas viajan como imágenes base64)
MAX_BYTES_REPORTE_PDF = 20 * 1024 * 1024


@dashboard_bp.route("/reportes/pdf", methods=["POST"])
@require_auth
def reporte_pdf():
    """Genera el PDF de un reporte a partir del contenido ya renderizado en pantalla."""
    from app.dashboard.pdf import pdf_reporte, nombre_archivo_reporte
    from app.dashboard.schemas import ReportePdfSchema

    # Se rechaza por tamaño antes de parsear el JSON
    if request.content_length and request.content_length > MAX_BYTES_REPORTE_PDF:
        return jsonify({"error": "El reporte es demasiado grande"}), 413

    json_body = request.get_json(silent=True)
    if not isinstance(json_body, dict):
        return jsonify({"error": "Se esperaba un cuerpo JSON con el reporte"}), 400

    try:
        datos = ReportePdfSchema().load(json_body)
    except ValidationError as err:
        return jsonify({"error": "Datos del reporte inválidos",
                        "detalles": err.messages}), 400

    # Encabezado (clínica): el propio, salvo superadmin en modo mentoría. El
    # override de require_auth solo aplica a GET, así que se resuelve aquí.
    tenant_id = g.tenant_id
    if g.current_user.is_superuser:
        override = request.args.get("as_tenant", "")
        if override and override.isascii() and override.isdigit():
            if db.session.get(Tenant, int(override)) is None:
                return jsonify({"error": "Clínica no encontrada"}), 404
            tenant_id = int(override)

    contenido = pdf_reporte(datos, tenant_id)
    return send_file(
        BytesIO(contenido),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=nombre_archivo_reporte(datos["titulo"], datos["periodo"]),
        max_age=0,
    )

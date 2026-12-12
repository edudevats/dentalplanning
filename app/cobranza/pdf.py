"""Generación de PDFs de cotización y estado de cuenta."""
import re
import unicodedata

from flask import render_template


def _sanitizar(texto):
    plano = unicodedata.normalize("NFKD", texto or "")
    plano = plano.encode("ascii", "ignore").decode("ascii")
    plano = re.sub(r"[^A-Za-z0-9]+", "-", plano)
    return plano.strip("-")


def nombre_archivo(cot, sufijo=""):
    principal = max(cot.conceptos, key=lambda c: c.importe, default=None)
    concepto = _sanitizar(
        principal.descripcion if principal else "Cotizacion",
    )
    paciente = _sanitizar(
        cot.paciente.nombre if cot.paciente else "Paciente",
    )
    partes = [
        parte for parte in (_sanitizar(sufijo), concepto, paciente) if parte
    ]
    return "-".join(partes) + ".pdf"


def contexto_clinica_tenant(tenant_id):
    """Encabezado de clínica (nombre y logo como data URI) de un tenant."""
    from app.auth.models import Tenant
    from app.configuracion.logo import logo_b64, logo_bytes, logo_mime
    from app.extensions import db
    from app.facturacion.models import ConfiguracionFiscal

    fiscal = ConfiguracionFiscal.query.filter_by(tenant_id=tenant_id).first()
    tenant = db.session.get(Tenant, tenant_id)

    logo_data_uri = None
    crudo = logo_bytes(tenant_id)
    if crudo:
        logo_data_uri = f"data:{logo_mime(crudo)};base64,{logo_b64(tenant_id)}"
    return {
        "clinica_nombre": (
            getattr(fiscal, "razon_social", None)
            or (tenant.name if tenant else "")
            or "Consultorio"
        ),
        "logo": logo_data_uri,
    }


def _contexto_clinica(cot):
    from app.facturacion.models import Sucursal

    sucursal = None
    if cot.sucursal_id:
        sucursal = Sucursal.query.filter_by(
            id=cot.sucursal_id, tenant_id=cot.tenant_id,
        ).first()
    return {**contexto_clinica_tenant(cot.tenant_id), "sucursal": sucursal}


def piezas_texto(concepto):
    """Piezas del concepto: "16 (O,D), 17"; "" si no tiene dientes."""
    from app.crm.odontograma import dientes_por_concepto
    dientes = dientes_por_concepto(
        concepto.tenant_id, [concepto.id],
    ).get(concepto.id, [])
    return ", ".join(
        f"{d['numero']} ({','.join(d['caras'])})" if d["caras"]
        else str(d["numero"])
        for d in dientes
    )


def doctores_texto(cot):
    """Doctores únicos de los conceptos, en orden; si ninguno tiene, el de
    la cabecera."""
    nombres = []
    for c in cot.conceptos:
        nombre = c.especialista.nombre if c.especialista else None
        if nombre and nombre not in nombres:
            nombres.append(nombre)
    if not nombres and cot.especialista:
        nombres.append(cot.especialista.nombre)
    return ", ".join(nombres)


def _render_pdf(plantilla, **contexto):
    import weasyprint
    html = render_template(plantilla, **contexto)
    return weasyprint.HTML(string=html).write_pdf()


def _filas_cotizacion(cot):
    if cot.programados:
        return [
            {
                "numero": p.numero,
                "etiqueta": (
                    "Anticipo" if p.numero == 0 else f"Pago {p.numero}"
                ),
                "fecha": p.fecha_vencimiento,
                "monto": p.monto_programado,
            }
            for p in sorted(cot.programados, key=lambda p: p.numero)
        ]

    if not cot.fecha_primer_pago:
        return []
    from app.cobranza.calculo import PlanInvalido, calcular_plan
    try:
        calculadas = calcular_plan(
            total=cot.total,
            anticipo=cot.anticipo,
            frecuencia=cot.frecuencia,
            fecha_primer_pago=cot.fecha_primer_pago,
            fecha_anticipo=cot.fecha,
            num_parcialidades=(
                cot.num_parcialidades
                if cot.monto_parcialidad is None else None
            ),
            monto_parcialidad=cot.monto_parcialidad,
        )
    except PlanInvalido:
        return []
    return [
        {
            "numero": fila["numero"],
            "etiqueta": (
                "Anticipo"
                if fila["numero"] == 0
                else f"Pago {fila['numero']}"
            ),
            "fecha": fila["fecha_vencimiento"],
            "monto": fila["monto"],
        }
        for fila in calculadas
    ]


def pdf_cotizacion(cot):
    return _render_pdf(
        "cobranza/_pdf_cotizacion.html",
        cot=cot,
        filas=_filas_cotizacion(cot),
        **_contexto_clinica(cot),
    )


def pdf_estado_cuenta(cot, datos):
    return _render_pdf(
        "cobranza/_pdf_estado_cuenta.html",
        cot=cot,
        datos=datos,
        **_contexto_clinica(cot),
    )

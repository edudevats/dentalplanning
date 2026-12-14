"""Lógica de escritura del EDR: alta de ingresos, sueltos o como una visita.

Toda escritura de ingresos pasa por aquí (patrón como inventario/services.py).
Las funciones NO hacen commit; lo hace el llamador.
"""

import secrets

from app.extensions import db
from app.edr.models import Ingreso
from app.ajustes.models import Especialista
from app.tratamientos.models import Tratamiento
from app.facturacion.services import (
    FacturacionError, asignar_ticket, recalcular_total,
)


class EdrError(Exception):
    """Dato inválido en el alta de un ingreso (lo traduce a HTTP el llamador)."""


def hermanos_de_visita(ingreso):
    """Los ingresos capturados junto con éste, ordenados por id.

    Sin `visita_uid` el grupo es él solo: así la visita de un tratamiento y
    todo el histórico recorren exactamente el mismo camino que la de tres.
    Vive aquí (no en crm/services.py) porque agrupar `Ingreso` es un concepto
    del EDR; facturación (Tarea 6) también lo necesita y así no tiene que
    importarlo desde el CRM.
    """
    if not ingreso.visita_uid:
        return [ingreso]
    return Ingreso.query.filter_by(
        tenant_id=ingreso.tenant_id, visita_uid=ingreso.visita_uid
    ).order_by(Ingreso.id).all()


def repartir_proporcional(total, montos):
    """Reparte `total` entre `montos`, proporcional a cada uno.

    El residuo de centavos va a la última línea a propósito: redondear cada
    parte por su cuenta pierde o inventa centavos, y esta cifra alimenta el
    corte de caja. La suma de lo que devuelve es exactamente `round(total, 2)`.

    Con todos los montos en cero no hay proporción que aplicar (y dividir sería
    un ZeroDivisionError), así que el total entero cae en la última línea.
    """
    if not montos:
        return []
    total = round(float(total or 0.0), 2)
    suma = sum(montos)
    if not suma:
        return [0.0] * (len(montos) - 1) + [total]

    partes = [round(total * m / suma, 2) for m in montos[:-1]]
    partes.append(round(total - sum(partes), 2))
    return partes


# Las llaves de la visita que se copian tal cual en cada línea. Se duplican a
# propósito: así el dashboard, el EDR, los pagos a doctores y el corte de caja
# siguen leyendo una sola tabla, sin join ni caso especial para las visitas.
CAMPOS_COMUNES = (
    "fecha", "paciente", "paciente_id", "metodo_pago_id",
    "descuento_pct", "factura", "sucursal_id", "estrategia_id", "comentarios",
)


def _validar_especialistas(tenant_id, ids):
    """Todos los doctores de la visita tienen que ser de este tenant.

    Se comprueban de una sola pasada, antes de escribir nada: son ids que
    llegan del cliente (uno por línea, más el de la visita) y una FK a otro
    consultorio dejaría la comisión colgada de un doctor ajeno.
    """
    ids = {i for i in ids if i}
    if not ids:
        return
    encontrados = {
        e.id for e in Especialista.query.filter(
            Especialista.tenant_id == tenant_id, Especialista.id.in_(ids)
        ).all()
    }
    faltan = ids - encontrados
    if faltan:
        raise EdrError("Especialista no encontrado en este consultorio")


def _resolver_cupon(tenant_id, linea, fecha, descuento_pct, usos_en_lote):
    """(cupon_id, monto, descuento_monto) para una línea que quizá trae cupón.

    Sin cupón devuelve el monto tal cual y cero descuento, que es el camino de
    toda la captura de siempre.

    `usos_en_lote` lleva la cuenta, POR CÓDIGO normalizado, de cuántas veces
    ya se resolvió ese mismo cupón dentro de esta misma visita. Se necesita
    porque las líneas se resuelven todas ANTES del primer `db.session.add`:
    sin este contador, dos líneas con el mismo código leen `usos_de() == 0`
    las dos y un cupón de un solo uso se quema dos veces en la misma
    transacción.
    """
    from app.ajustes.services import (
        DescuentosError, aplicar_cupon, normalizar_codigo, validar_cupon,
    )

    codigo = (linea.get("cupon_codigo") or "").strip()
    monto = float(linea.get("monto") or 0.0)
    if not codigo:
        return None, monto, 0.0

    # Los dos lados del selector de captura son excluyentes: dejar pasar ambos
    # descontaría dos veces sobre la misma línea.
    if descuento_pct:
        raise EdrError(
            "Una línea con cupón no puede llevar además un descuento de visita"
        )
    codigo_norm = normalizar_codigo(codigo)
    try:
        cupon = validar_cupon(
            tenant_id, codigo, linea.get("tratamiento_id"), fecha,
            bloquear=True, usos_extra=usos_en_lote.get(codigo_norm, 0),
        )
        neto, descuento = aplicar_cupon(monto, cupon)
    except DescuentosError as e:
        raise EdrError(str(e))
    usos_en_lote[codigo_norm] = usos_en_lote.get(codigo_norm, 0) + 1
    return cupon.id, neto, descuento


def _tipo_servicio(tenant_id, tratamiento_id):
    """El tipo de servicio sale del tratamiento: de ahí depende el IVA.

    Se resuelve POR LÍNEA, no por visita: en la misma visita puede haber un
    tratamiento clínico y uno estético, y cada uno lleva su propio IVA.
    """
    if not tratamiento_id:
        return "clinico"
    tr = Tratamiento.query.filter_by(id=tratamiento_id, tenant_id=tenant_id).first()
    return (tr.tipo_servicio if tr and tr.tipo_servicio else "clinico")


def _paciente_de_linea(comun, linea, con_crm):
    """El paciente de una línea: el suyo si lo trae, si no el de la visita.

    Devuelve `{"paciente", "paciente_id", "clave"}`. La clave agrupa las líneas
    de una misma persona: el id del CRM si lo hay, si no el nombre normalizado.

    Una línea con nombre propio NO hereda el `paciente_id` de la visita: otro
    nombre es otra persona, y colgarle el expediente del titular mandaría el
    tratamiento del hijo al historial de la mamá.
    """
    nombre = (linea.get("paciente") or "").strip()
    if nombre:
        pid = linea.get("paciente_id") if con_crm else None
    else:
        nombre = comun.get("paciente")
        pid = comun.get("paciente_id")
    clave = ("id", pid) if pid else ("nombre", (nombre or "").strip().lower())
    return {"paciente": nombre, "paciente_id": pid or None, "clave": clave}


def _dientes_de_linea(tenant_id, linea, pac, con_crm):
    """Valida los dientes de una línea contra el odontograma de SU paciente.

    Devuelve [(numero, caras)] o []. No escribe nada: se llama antes de crear
    los ingresos para que un diente inválido no deje media visita capturada.
    """
    dientes = linea.get("dientes") or []
    if not dientes:
        return []
    if not con_crm or not pac["paciente_id"]:
        raise EdrError(
            "Para marcar dientes el paciente debe estar registrado en el CRM."
        )
    from app.crm.odontograma import validar_dientes_concepto
    return validar_dientes_concepto(tenant_id, pac["paciente_id"], dientes)


def crear_ingresos_visita(tenant_id, usuario, comun, lineas, ticket_folio=None):
    """Da de alta la visita completa: un ingreso por tratamiento.

    Devuelve `(ingresos, visita_uid, ticket)`. NO hace commit: si algo falla más
    arriba, la visita entera se va, y nunca queda media visita capturada.

    Levanta CajaError, CrmError o FacturacionError; traducirlas a HTTP es del
    llamador.
    """
    # Imports locales: app.caja.services y app.crm.services importan de
    # app.edr.models, y a nivel de módulo esto sería un ciclo.
    from app.caja import services as caja_services
    from app.crm.services import crm_activo, sincronizar_visita_ingreso

    es_admin = usuario.role == "admin"
    fecha = comun.get("fecha")
    sucursal_id = comun.get("sucursal_id")

    # La sucursal es obligatoria porque el folio del ticket es secuencial POR
    # sucursal: sin ella no hay serie de la que colgar el folio, y el cobro
    # nacería sin número con el que rastrearlo. Se resuelve antes de tocar
    # nada, con la MISMA regla con la que se abre la caja (una sucursal → el
    # servidor la impone; dos o más → hay que elegir), para que capturar y
    # abrir turno no contesten cosas distintas a la misma pregunta.
    sucursal_id = caja_services.resolver_sucursal_del_turno(tenant_id, sucursal_id)
    if not sucursal_id:
        # Aquí sí se separa de `resolver_sucursal_del_turno`: cero sucursales es
        # un valor válido para abrir caja, pero no para cobrar. Es exactamente
        # el hueco por el que el ingreso nacía sin ticket.
        raise FacturacionError(
            "Da de alta una sucursal en Ajustes > Sucursales antes de "
            "registrar ingresos: de ella salen la serie y el folio del ticket."
        )
    comun = dict(comun)
    comun["sucursal_id"] = sucursal_id

    # Los candados se evalúan UNA vez para la visita, no una por línea: es el
    # mismo día, la misma sucursal y el mismo turno para todas.
    #
    # El día va primero. Cerrar el corte cierra también los turnos de ese día,
    # así que quien captura sobre un día cerrado no tiene turno: preguntando
    # primero por el turno, la respuesta sería "abre tu caja" — y abrirla es
    # imposible, porque `abrir_turno` rechaza el día cerrado. El orden inverso
    # da el mensaje que sí lleva a algún lado.
    caja_services.exigir_dia_abierto(tenant_id, sucursal_id, fecha, es_admin=es_admin)
    caja_services.exigir_turno_abierto(
        tenant_id, usuario, fecha, sucursal_id, es_admin=es_admin,
    )

    _validar_especialistas(
        tenant_id,
        [comun.get("especialista_id")] + [l.get("especialista_id") for l in lineas],
    )

    # Sin módulo CRM no se acepta paciente_id (evita FKs cross-tenant sin validar)
    con_crm = crm_activo(tenant_id)
    if comun.get("paciente_id") and not con_crm:
        comun["paciente_id"] = None

    pacientes = [_paciente_de_linea(comun, l, con_crm) for l in lineas]
    dientes_por_linea = [
        _dientes_de_linea(tenant_id, l, p, con_crm) for l, p in zip(lineas, pacientes)
    ]

    # Un `visita_uid` por PACIENTE, no por cobro: la visita del CRM, el
    # historial y el detalle agrupan por esa llave, y si los tres hijos de una
    # familia la compartieran, cada uno vería en su expediente los
    # tratamientos de sus hermanos. Lo que une el cobro de la familia es el
    # ticket (más abajo), no esta llave. Sólo el grupo de VARIOS tratamientos
    # necesita token: con uno solo la fila queda igual que todo el histórico.
    por_paciente = {}
    for p in pacientes:
        por_paciente[p["clave"]] = por_paciente.get(p["clave"], 0) + 1
    uids = {
        clave: secrets.token_hex(16) if n > 1 else None
        for clave, n in por_paciente.items()
    }
    # Lo que devuelve la función: el de la visita cuando todo es de un solo
    # paciente (el caso de siempre); con varios no hay uno que la represente.
    visita_uid = next(iter(uids.values())) if len(uids) == 1 else None

    # El cupón se resuelve ANTES de repartir la comisión bancaria: esa comisión
    # se prorratea sobre lo que el paciente realmente paga, no sobre el precio
    # de lista.
    descuento_pct = comun.get("descuento_pct") or 0
    usos_en_lote = {}
    canjes = [
        _resolver_cupon(tenant_id, l, fecha, descuento_pct, usos_en_lote)
        for l in lineas
    ]
    montos = [monto for _, monto, _ in canjes]
    comisiones = repartir_proporcional(comun.get("comision_bancaria") or 0.0, montos)

    ingresos = []
    esp_visita = comun.get("especialista_id")
    for (cupon_id, _, descuento_monto), linea, monto, com_ban, pac in zip(
        canjes, lineas, montos, comisiones, pacientes
    ):
        datos = {k: comun[k] for k in CAMPOS_COMUNES if k in comun}
        datos["paciente"] = pac["paciente"]
        datos["paciente_id"] = pac["paciente_id"]
        ingreso = Ingreso(
            tenant_id=tenant_id,
            visita_uid=uids[pac["clave"]],
            tipo_servicio=_tipo_servicio(tenant_id, linea.get("tratamiento_id")),
            tratamiento_id=linea.get("tratamiento_id"),
            nombre_tratamiento=linea.get("nombre_tratamiento"),
            monto=monto,
            cupon_id=cupon_id,
            descuento_monto=descuento_monto,
            comision_doctor=linea.get("comision_doctor") or 0.0,
            comision_bancaria=com_ban,
            # El doctor es POR LÍNEA, no de la visita: el de la visita sólo
            # es el default de quien no trajo el suyo. Así los pagos a doctores
            # y el reparto de comisiones siguen leyendo una sola columna.
            especialista_id=linea.get("especialista_id") or esp_visita,
            **datos,
        )
        db.session.add(ingreso)
        ingresos.append(ingreso)
    db.session.flush()

    # Una visita por paciente: `sincronizar_visita_ingreso` ya resuelve los
    # hermanos (los del mismo `visita_uid`), así que basta llamarla una vez con
    # el primer renglón de cada paciente. También es la que rechaza un
    # paciente_id de otro consultorio.
    if con_crm:
        vistos = set()
        for ingreso, pac in zip(ingresos, pacientes):
            if pac["paciente_id"] and pac["clave"] not in vistos:
                vistos.add(pac["clave"])
                sincronizar_visita_ingreso(ingreso)

        # Los dientes trabajados van al odontograma ya como realizados.
        from app.crm.odontograma import crear_dientes_de_ingreso
        for ingreso, validados in zip(ingresos, dientes_por_linea):
            if validados:
                crear_dientes_de_ingreso(tenant_id, usuario.id, ingreso, validados)

    # Todo cobro sale con folio, se facture o no: es el número con el que el
    # paciente reclama. `factura` sólo decide si además se timbra.
    #
    # La primera línea abre (o encuentra) el ticket; las demás caen en ESE
    # folio. Una visita, un ticket.
    ticket = asignar_ticket(ingresos[0], sucursal_id, ticket_folio)
    for extra in ingresos[1:]:
        asignar_ticket(extra, sucursal_id, ticket.folio)
    recalcular_total(ticket)

    return ingresos, visita_uid, ticket

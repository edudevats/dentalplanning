"""Capa de servicios de cobranza: TODAS las escrituras pasan por aquí.

Las rutas validan con Marshmallow y delegan; nunca tocan db.session.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.ajustes.models import Especialista, MetodoPago
from app.cobranza.calculo import (
    MAX_PARCIALIDADES,
    TOLERANCIA,
    PlanInvalido,
    calcular_plan,
)
from app.cobranza.models import (
    CobranzaAuditoria,
    Cotizacion,
    CotizacionConcepto,
    CotizacionDoctor,
    Devolucion,
    CobranzaPagoIngreso,
    Pago,
    PagoProgramado,
)
from app.crm.models import Paciente
from app.tratamientos.models import Tratamiento

VIGENCIA_DIAS_DEFAULT = 30


class CobranzaError(Exception):
    """Error de negocio; las routes lo devuelven como 400."""


class CobranzaNotFound(CobranzaError):
    """Recurso no encontrado; las routes lo devuelven como 404."""


def _hoy():
    from app.facturacion.timezone_helper import get_today
    return get_today()


def obtener_cotizacion(tenant_id, cotizacion_id):
    cot = Cotizacion.query.filter_by(id=cotizacion_id, tenant_id=tenant_id).first()
    if not cot:
        raise CobranzaNotFound("Cotización no encontrada")
    return cot


def siguiente_folio(tenant_id):
    """COT-{año}-{consecutivo} por tenant y por año."""
    anio = _hoy().year
    prefijo = f"COT-{anio}-"
    ultimo = Cotizacion.query.filter(
        Cotizacion.tenant_id == tenant_id,
        Cotizacion.folio.like(f"{prefijo}%"),
    ).order_by(Cotizacion.folio.desc()).first()
    consecutivo = 1
    if ultimo:
        try:
            consecutivo = int(ultimo.folio.rsplit("-", 1)[1]) + 1
        except (IndexError, ValueError):
            consecutivo = Cotizacion.query.filter(
                Cotizacion.tenant_id == tenant_id,
                Cotizacion.folio.like(f"{prefijo}%"),
            ).count() + 1
    return f"{prefijo}{consecutivo:04d}"


def calcular_totales(conceptos, descuento_tipo, descuento_valor):
    """(subtotal, total) a partir de los renglones y el descuento."""
    subtotal = round(sum(
        (c.get("cantidad") or 1) * (c.get("precio_unitario") or 0) for c in conceptos
    ), 2)
    descuento = 0.0
    if descuento_tipo == "porcentaje":
        descuento = round(subtotal * (descuento_valor or 0) / 100, 2)
    elif descuento_tipo == "monto":
        descuento = round(descuento_valor or 0, 2)
    if descuento < 0:
        raise CobranzaError("El descuento no puede ser negativo")
    if descuento > subtotal + TOLERANCIA:
        raise CobranzaError("El descuento no puede ser mayor al subtotal")
    return subtotal, round(subtotal - descuento, 2)


def _validar_paciente(tenant_id, paciente_id):
    p = Paciente.query.filter_by(
        id=paciente_id, tenant_id=tenant_id, eliminado=False,
    ).first()
    if not p:
        raise CobranzaError("Paciente no encontrado")
    return p


def _validar_especialista(tenant_id, especialista_id):
    if especialista_id is None:
        return
    if not Especialista.query.filter_by(id=especialista_id, tenant_id=tenant_id).first():
        raise CobranzaError("Especialista no encontrado")


def _validar_sucursal(tenant_id, sucursal_id, *, activa=False):
    if sucursal_id is None:
        return None
    from app.facturacion.models import Sucursal
    q = Sucursal.query.filter_by(id=sucursal_id, tenant_id=tenant_id)
    if activa:
        q = q.filter_by(activa=True)
    sucursal = q.first()
    if not sucursal:
        raise CobranzaError("Sucursal no encontrada")
    return sucursal


def _sucursal_activa_default(tenant_id):
    from app.facturacion.models import Sucursal
    return Sucursal.query.filter_by(
        tenant_id=tenant_id, activa=True,
    ).order_by(Sucursal.id).first()


def _resolver_cupon_concepto(tenant_id, item, fecha, descuento_tipo):
    """(cupon_id, precio_unitario_neto, descuento_monto) para un concepto.

    El cupón baja el PRECIO UNITARIO. Con cantidad > 1 el monto fijo descuenta
    por unidad: cada unidad es un tratamiento y el cupón es por tratamiento.
    Aplicarlo una sola vez a la línea obligaría a dividir y metería centavos de
    deriva en un plan de pagos.
    """
    from app.ajustes.services import (
        DescuentosError, aplicar_cupon, normalizar_codigo, validar_cupon,
    )

    codigo = (item.get("cupon_codigo") or "").strip()
    precio = float(item.get("precio_unitario") or 0)
    cantidad = item.get("cantidad") or 1
    if not codigo:
        return None, precio, 0.0

    if descuento_tipo:
        raise CobranzaError(
            "Una cotización con cupones no puede llevar además un descuento "
            "sobre el total"
        )
    # Con cantidad > 1 el cupón (uno por tratamiento) descontaría por unidad
    # pero `usos_de()` solo vería UN renglón, es decir un uso -- un cupón de
    # "un solo uso" regalaría N tratamientos. Se rechaza en vez de contar N
    # usos (rompería la lectura "un cupón, un uso" en la tabla de Ajustes) o
    # de aplicarlo una sola vez a la línea (obligaría a prorratear y metería
    # centavos de deriva en el calendario de pagos).
    if cantidad > 1:
        raise CobranzaError(
            f"El cupón {normalizar_codigo(codigo)} es por tratamiento; "
            "captura ese tratamiento en un renglón aparte (cantidad 1) "
            "para aplicarle el cupón"
        )
    try:
        cupon = validar_cupon(
            tenant_id, codigo, item.get("tratamiento_id"), fecha,
            bloquear=True,
        )
        neto, descuento_unitario = aplicar_cupon(precio, cupon)
    except DescuentosError as e:
        raise CobranzaError(str(e))
    return cupon.id, neto, round(descuento_unitario * cantidad, 2)


def _validar_tratamiento(tenant_id, tratamiento_id):
    """None si el concepto es libre (sin tratamiento_id); el tratamiento si
    existe en el tenant. Lanza si viene un tratamiento_id y no existe.

    Se llama ANTES de resolver el cupón (aquí y en _aplicar_datos) a
    propósito: validar_cupon() sólo compara `cupon.tratamiento_id` contra
    este id crudo, sin comprobar que exista. Con un tratamiento_id
    inexistente ese mismatch sale como "el cupón no aplica a este
    tratamiento" cuando el problema real es que el tratamiento no existe.
    """
    if not tratamiento_id:
        return None
    tratamiento = Tratamiento.query.filter_by(
        id=tratamiento_id, tenant_id=tenant_id,
    ).first()
    if not tratamiento:
        raise CobranzaError("Tratamiento no encontrado")
    return tratamiento


def _validar_doctor_principal(tenant_id, especialista_id):
    if especialista_id is None:
        raise CobranzaError("Selecciona el doctor principal")
    _validar_especialista(tenant_id, especialista_id)


def _preparar_concepto(tenant_id, paciente_id, item,
                       mensaje_sin_descripcion="Cada concepto necesita una descripción"):
    """Valida tratamiento, doctor y piezas de un concepto y normaliza la
    cantidad. Devuelve (item_normalizado, tratamiento, descripcion,
    dientes_validados). No escribe nada.

    Con piezas, la cantidad ES el número de piezas (se ignora la enviada) y el
    concepto queda `por_pieza`, aunque sea libre. Un tratamiento por pieza sin
    piezas no se acepta. El item normalizado es el que ven el cupón y
    calcular_totales, así el total cuadra con las piezas.
    """
    from app.crm.odontograma import validar_dientes_concepto
    from app.crm.services import CrmError

    tratamiento = _validar_tratamiento(tenant_id, item.get("tratamiento_id"))
    descripcion = (item.get("descripcion") or "").strip()
    if not descripcion:
        descripcion = tratamiento.nombre if tratamiento else ""
    if not descripcion:
        raise CobranzaError(mensaje_sin_descripcion)

    if item.get("especialista_id") is None:
        raise CobranzaError(f"Falta el doctor de {descripcion}")
    _validar_especialista(tenant_id, item["especialista_id"])

    dientes = item.get("dientes") or []
    if tratamiento is not None and tratamiento.por_pieza and not dientes:
        raise CobranzaError(f"Elige las piezas de {descripcion}")
    try:
        validados = validar_dientes_concepto(tenant_id, paciente_id, dientes)
    except CrmError as e:
        raise CobranzaError(str(e))

    normalizado = dict(item)
    normalizado["por_pieza"] = bool(validados)
    if validados:
        normalizado["cantidad"] = len(validados)
    return normalizado, tratamiento, descripcion, validados


def _construir_conceptos(tenant_id, cotizacion, conceptos_data,
                         descuento_tipo=None, user_id=None):
    """Crea los renglones. Un renglón de catálogo copia precio, tipo de servicio
    y comisión como snapshot; uno libre lleva lo que capturó el doctor. Las
    piezas elegidas se guardan desde ya en el odontograma como `planeado`.
    """
    from app.crm.odontograma import crear_dientes_de_concepto

    if not conceptos_data:
        raise CobranzaError("La cotización necesita al menos un concepto")

    for orden, item in enumerate(conceptos_data):
        item, tratamiento, descripcion, dientes = _preparar_concepto(
            tenant_id, cotizacion.paciente_id, item,
        )
        cantidad = item.get("cantidad") or 1
        cupon_id, precio, descuento_monto = _resolver_cupon_concepto(
            tenant_id, item, cotizacion.fecha, descuento_tipo,
        )

        concepto = CotizacionConcepto(
            tenant_id=tenant_id,
            cotizacion_id=cotizacion.id,
            tratamiento_id=tratamiento.id if tratamiento else None,
            especialista_id=item["especialista_id"],
            por_pieza=item["por_pieza"],
            descripcion=descripcion[:300],
            cantidad=cantidad,
            precio_unitario=precio,
            importe=round(cantidad * precio, 2),
            cupon_id=cupon_id,
            descuento_monto=descuento_monto,
            tipo_servicio=(
                tratamiento.tipo_servicio if tratamiento
                else (item.get("tipo_servicio") or "clinico")
            ),
            comision_especialista_tipo=(
                tratamiento.comision_especialista_tipo if tratamiento
                else (item.get("comision_especialista_tipo") or "porcentaje")
            ),
            comision_especialista_valor=(
                tratamiento.comision_especialista_valor if tratamiento
                else (item.get("comision_especialista_valor") or 0)
            ),
            orden=orden,
        )
        db.session.add(concepto)
        if dientes:
            db.session.flush()
            crear_dientes_de_concepto(tenant_id, user_id, concepto, dientes)


def _aplicar_datos(tenant_id, cot, data):
    """Campos comunes entre crear y actualizar. No hace commit."""
    _validar_paciente(tenant_id, data["paciente_id"])
    _validar_doctor_principal(tenant_id, data.get("especialista_id"))
    _validar_sucursal(tenant_id, data.get("sucursal_id"))

    # calcular_totales necesita el precio YA neto de cupón: se calcula aquí,
    # antes de que _construir_conceptos cree los renglones, así que no puede
    # leer el descuento de las filas (todavía no existen). Se resuelve el
    # mismo cupón dos veces (aquí y en _construir_conceptos) a propósito:
    # validar_cupon es de sólo lectura y así cot.subtotal/cot.total quedan
    # consistentes con el precio_unitario que persiste cada concepto.
    # Se valida el tratamiento antes de resolver el cupón por la misma razón
    # que en _construir_conceptos: si no, un tratamiento_id inexistente sale
    # disfrazado de "el cupón no aplica".
    # Doctor y piezas se validan aquí también, contra el paciente FINAL del
    # payload, para que la cantidad (= piezas) entre al total.
    conceptos_netos = []
    for item in (data.get("conceptos") or []):
        item = _preparar_concepto(tenant_id, data["paciente_id"], item)[0]
        conceptos_netos.append({
            **item,
            "precio_unitario": _resolver_cupon_concepto(
                tenant_id, item, cot.fecha, data.get("descuento_tipo"),
            )[1],
        })
    subtotal, total = calcular_totales(
        conceptos_netos,
        data.get("descuento_tipo"),
        data.get("descuento_valor") or 0,
    )

    cot.paciente_id = data["paciente_id"]
    cot.especialista_id = data.get("especialista_id")
    cot.sucursal_id = data.get("sucursal_id")
    cot.valida_hasta = data.get("valida_hasta") or (
        _hoy() + timedelta(days=VIGENCIA_DIAS_DEFAULT)
    )
    cot.fecha_inicio_tratamiento = data.get("fecha_inicio_tratamiento")
    cot.descuento_tipo = data.get("descuento_tipo")
    cot.descuento_valor = data.get("descuento_valor") or 0
    cot.subtotal = subtotal
    cot.total = total
    cot.frecuencia = data.get("frecuencia") or "mensual"
    cot.num_parcialidades = data.get("num_parcialidades") or 1
    cot.monto_parcialidad = data.get("monto_parcialidad")
    cot.anticipo = data.get("anticipo") or 0
    cot.fecha_primer_pago = data.get("fecha_primer_pago")
    cot.requiere_factura = bool(data.get("requiere_factura"))
    cot.notas = data.get("notas")

    if cot.anticipo > cot.total + TOLERANCIA:
        raise CobranzaError("El anticipo no puede ser mayor al total")


def _calendario_como_dicts(cot):
    return [
        {
            "numero": p.numero,
            "fecha_vencimiento": p.fecha_vencimiento,
            "monto_programado": p.monto_programado,
        }
        for p in sorted(cot.programados, key=lambda p: p.numero)
    ]


def validar_calendario(cot, calendario):
    """Valida un calendario propuesto/editado antes de persistir o aprobar.

    El doctor puede cambiar fechas y montos, pero no crear huecos, duplicar
    números ni cambiar el total económico de la cotización.
    """
    if not calendario:
        raise CobranzaError("El calendario necesita al menos un pago")
    if len(calendario) > MAX_PARCIALIDADES + 1:
        raise CobranzaError(
            f"El calendario admite como máximo {MAX_PARCIALIDADES} parcialidades"
        )

    normalizado = []
    for item in calendario:
        try:
            numero = int(item["numero"])
            fecha = item["fecha_vencimiento"]
            monto = round(float(
                item.get("monto_programado", item.get("monto", 0))
            ), 2)
        except (KeyError, TypeError, ValueError):
            raise CobranzaError("El calendario contiene un pago inválido")
        if numero < 0:
            raise CobranzaError("El número de pago no puede ser negativo")
        if not fecha:
            raise CobranzaError("Cada pago del calendario necesita una fecha")
        if monto <= 0:
            raise CobranzaError("Cada pago del calendario debe ser mayor a cero")
        normalizado.append({
            "numero": numero,
            "fecha_vencimiento": fecha,
            "monto_programado": monto,
        })

    normalizado.sort(key=lambda item: item["numero"])
    numeros = [item["numero"] for item in normalizado]
    if len(numeros) != len(set(numeros)):
        raise CobranzaError("El calendario contiene números de pago repetidos")

    tiene_anticipo = cot.anticipo > TOLERANCIA
    parciales = [n for n in numeros if n >= 1]
    esperados = list(range(1, len(parciales) + 1))
    if parciales != esperados:
        raise CobranzaError("Las parcialidades deben numerarse consecutivamente desde 1")
    if tiene_anticipo != (0 in numeros):
        raise CobranzaError(
            "El calendario debe incluir el anticipo indicado en la cotización"
            if tiene_anticipo else
            "El calendario no debe incluir anticipo cuando su monto es cero"
        )
    if tiene_anticipo:
        fila_anticipo = next(item for item in normalizado if item["numero"] == 0)
        if abs(fila_anticipo["monto_programado"] - cot.anticipo) > TOLERANCIA:
            raise CobranzaError(
                "El monto del anticipo en el calendario no coincide con la cotización"
            )
    if not parciales and cot.total - cot.anticipo > TOLERANCIA:
        raise CobranzaError("El calendario necesita al menos una parcialidad")

    total_calendario = round(
        sum(item["monto_programado"] for item in normalizado), 2,
    )
    if abs(total_calendario - cot.total) > TOLERANCIA:
        raise CobranzaError(
            f"El calendario suma ${total_calendario:,.2f} y debe sumar "
            f"${cot.total:,.2f}"
        )
    return normalizado


def reemplazar_calendario(cot, calendario):
    """Sustituye el calendario propuesto. No hace commit."""
    normalizado = validar_calendario(cot, calendario)
    for programado in list(cot.programados):
        db.session.delete(programado)
    db.session.flush()
    for item in normalizado:
        db.session.add(PagoProgramado(
            tenant_id=cot.tenant_id,
            cotizacion_id=cot.id,
            numero=item["numero"],
            fecha_vencimiento=item["fecha_vencimiento"],
            monto_programado=item["monto_programado"],
        ))
    cot.num_parcialidades = sum(
        1 for item in normalizado if item["numero"] >= 1
    )
    db.session.flush()
    return normalizado


def _es_conflicto_folio(error):
    detalle = str(getattr(error, "orig", error)).lower()
    return (
        "uq_cotizacion_tenant_folio" in detalle
        or (
            "cotizaciones.tenant_id" in detalle
            and "cotizaciones.folio" in detalle
        )
    )


def _crear_cotizacion_intento(tenant_id, user_id, data):
    cot = Cotizacion(
        tenant_id=tenant_id,
        folio=siguiente_folio(tenant_id),
        fecha=_hoy(),
        estatus="borrador",
        created_by=user_id,
        # _aplicar_datos los sobreescribe; se ponen para satisfacer NOT NULL
        # antes del flush que necesitamos para tener cot.id.
        paciente_id=data["paciente_id"],
        valida_hasta=data.get("valida_hasta") or (
            _hoy() + timedelta(days=VIGENCIA_DIAS_DEFAULT)
        ),
    )
    _aplicar_datos(tenant_id, cot, data)
    db.session.add(cot)
    db.session.flush()
    _construir_conceptos(
        tenant_id, cot, data.get("conceptos") or [], data.get("descuento_tipo"),
        user_id=user_id,
    )
    db.session.flush()
    if data.get("calendario") is not None:
        reemplazar_calendario(cot, data["calendario"])
    db.session.commit()
    return cot


def crear_cotizacion(tenant_id, user_id, data):
    # MAX(folio)+1 está protegido por la restricción única. Si dos solicitudes
    # compiten, la perdedora recalcula el consecutivo en una transacción limpia.
    for intento in range(3):
        try:
            return _crear_cotizacion_intento(tenant_id, user_id, data)
        except IntegrityError as error:
            db.session.rollback()
            if not _es_conflicto_folio(error) or intento == 2:
                raise
        except Exception:
            db.session.rollback()
            raise
    raise CobranzaError("No se pudo asignar un folio a la cotización")


def actualizar_cotizacion(tenant_id, cotizacion_id, data, user_id=None):
    try:
        # Con lock, igual que `aprobar_cotizacion`: una edición que corre
        # junto a una aprobación espera a que ésta confirme y entonces ve el
        # estatus nuevo, en vez de reescribir los conceptos de un plan que ya
        # tiene bolsas.
        cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
        if cot.estatus not in ("borrador", "enviada") or cot.doctores:
            raise CobranzaError(
                "Sólo se puede editar una cotización en borrador o enviada"
            )
    except Exception:
        db.session.rollback()
        raise
    try:
        # El borrado de los conceptos viejos va ANTES de _aplicar_datos, y no
        # después (que sería el orden "natural" de leer/validar y luego
        # mutar): _aplicar_datos y _construir_conceptos resuelven el mismo
        # cupón dos veces, y usos_de() cuenta los CotizacionConcepto vivos.
        # Si el borrado quedara después, la resolución de _aplicar_datos
        # todavía contaría el renglón viejo que está a punto de desaparecer,
        # mientras que la de _construir_conceptos ya no lo vería — con un
        # cupón de max_usos=1, volver a guardar la MISMA cotización sin
        # cambiar nada quema el único uso disponible contra sí misma y falla
        # con "ya está agotado". Borrando primero, las dos resoluciones ven
        # exactamente el mismo estado. Es seguro: _aplicar_datos calcula los
        # totales desde data["conceptos"] (el payload), nunca desde
        # cot.conceptos, así que no necesita los renglones viejos vivos; y
        # todo este bloque ya vive dentro de un try/except con rollback, así
        # que un fallo posterior al borrado no deja nada a medias.
        # Las piezas del odontograma se borran antes que los conceptos: la FK
        # es SET NULL y dejaría filas huérfanas.
        from app.crm.odontograma import reemplazar_dientes_de_cotizacion
        reemplazar_dientes_de_cotizacion(tenant_id, cot)
        for concepto in list(cot.conceptos):
            db.session.delete(concepto)
        db.session.flush()
        _aplicar_datos(tenant_id, cot, data)
        _construir_conceptos(
            tenant_id, cot, data.get("conceptos") or [], data.get("descuento_tipo"),
            user_id=user_id,
        )
        db.session.flush()
        if data.get("calendario") is not None:
            reemplazar_calendario(cot, data["calendario"])
        else:
            # Un PUT reemplaza toda la propuesta. No conservamos un calendario
            # viejo si cambiaron total, anticipo o frecuencia.
            for programado in list(cot.programados):
                db.session.delete(programado)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.refresh(cot)
    return cot


def eliminar_cotizacion(tenant_id, user_id, cotizacion_id):
    """Borra una cotización en cualquier estatus, con toda su cascada:
    conceptos, calendario, pagos, ingresos de esos pagos, devoluciones y sus
    ingresos. Bloquea si algún abono ya salió del consultorio (ticket de
    facturación o comisión ya pagada al doctor): esos casos exigen cancelar +
    devolver, no borrar.
    """
    from app.crm.services import eliminar_visita_ingreso
    from app.edr.models import Ingreso, PagoComisionIngreso

    try:
        cot = obtener_cotizacion(tenant_id, cotizacion_id)

        ingreso_ids = [i.id for p in cot.pagos for i in _ingresos_de(p)]
        ingreso_ids += [d.ingreso_id for d in cot.devoluciones if d.ingreso_id]

        for ingreso_id in ingreso_ids:
            ingreso = db.session.get(Ingreso, ingreso_id)
            if ingreso is None:
                continue
            if ingreso.ticket_id:
                raise CobranzaError(
                    "No se puede eliminar: un abono ya está en un ticket de "
                    "facturación. Cancela el plan y registra una devolución."
                )
            if PagoComisionIngreso.query.filter_by(
                tenant_id=tenant_id, ingreso_id=ingreso.id,
            ).first():
                raise CobranzaError(
                    "No se puede eliminar: la comisión de un abono ya se le "
                    "pagó al doctor. Cancela el plan y registra una devolución."
                )

        registrar_auditoria(
            tenant_id, user_id, "eliminar_cotizacion", cot,
            monto=total_pagado(cot),
            detalle={
                "estatus": cot.estatus,
                "pagos": len(cot.pagos),
                "devoluciones": len(cot.devoluciones),
            },
        )

        # El odontograma apunta a los conceptos (FK SET NULL). Hay que soltarlo
        # antes de que la cascada del ORM borre los conceptos.
        from app.crm.odontograma import al_eliminar_origen_cotizacion
        al_eliminar_origen_cotizacion(tenant_id, cot)

        # Desliga los abonos/devoluciones de sus ingresos ANTES de borrar los
        # ingresos: las FKs cobranza_pagos.ingreso_id y
        # cobranza_devoluciones.ingreso_id apuntan a ingresos.id, y en MySQL
        # borrar el Ingreso con esas filas aún ligadas violaría la restricción.
        for pago in list(cot.pagos):
            pago.enlaces.clear()
            pago.ingreso_id = None
        for dev in list(cot.devoluciones):
            dev.ingreso_id = None
        db.session.flush()
        for ingreso_id in ingreso_ids:
            ingreso = db.session.get(Ingreso, ingreso_id)
            if ingreso is not None:
                eliminar_visita_ingreso(tenant_id, ingreso.id)
                db.session.delete(ingreso)
        db.session.flush()

        # Igual que con los ingresos: desliga la devolución de su gasto ANTES de
        # borrarlo. La FK cobranza_devoluciones.gasto_id apunta a
        # gastos_operativos.id, y en MySQL borrar el gasto con la devolución aún
        # ligada violaría la restricción (SQLite no la valida, de ahí el cuidado).
        from app.edr.models import GastoOperativo
        gastos_a_borrar = [dev.gasto_id for dev in list(cot.devoluciones) if dev.gasto_id]
        for dev in list(cot.devoluciones):
            dev.gasto_id = None
        db.session.flush()
        for gasto_id in gastos_a_borrar:
            gasto = db.session.get(GastoOperativo, gasto_id)
            if gasto is not None:
                db.session.delete(gasto)
        # Las devoluciones (y sus ComisionReversion por cascade) se borran con la
        # cotización vía el backref cascade existente.

        # La cascada del ORM (delete-orphan) borra pagos, conceptos, calendario
        # y devoluciones al borrar la cotización.
        db.session.delete(cot)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def comision_de_conceptos(cot, conceptos):
    """Comisión del especialista sobre `conceptos` de la cotización.

    El descuento se prorratea con el factor del plan completo (total / Σ
    importe de TODOS los conceptos) antes de aplicar el porcentaje; las
    comisiones de monto fijo se multiplican por la cantidad.
    """
    suma_conceptos = round(sum(c.importe for c in cot.conceptos), 2)
    factor = (cot.total / suma_conceptos) if suma_conceptos else 0

    comision = 0.0
    for c in conceptos:
        valor = c.comision_especialista_valor or 0
        if c.comision_especialista_tipo == "porcentaje":
            comision += c.importe * factor * valor / 100
        else:
            comision += valor * (c.cantidad or 1)
    return round(comision, 2)


def comision_doctor_total(cot):
    """Comisión del especialista sobre la cotización completa."""
    return comision_de_conceptos(cot, cot.conceptos)


def crear_bolsas(cot):
    """Agrupa los conceptos por doctor en bolsas (orden de primera aparición).

    `monto_asignado` reparte `cot.total` en proporción al importe; la última
    bolsa toma el resto para que Σ == total exacto. `comision_total` es la
    fórmula de `comision_doctor_total` sobre sus conceptos y
    `cot.comision_doctor_total` queda como Σ de las bolsas. No hace commit.
    """
    grupos = {}
    for c in sorted(cot.conceptos, key=lambda c: c.orden):
        grupos.setdefault(c.especialista_id, []).append(c)

    importe_total = round(sum(c.importe for c in cot.conceptos), 2)
    bolsas = []
    acumulado = 0.0
    for orden, (especialista_id, conceptos) in enumerate(grupos.items()):
        if orden == len(grupos) - 1:
            monto = round(cot.total - acumulado, 2)
        elif importe_total:
            importe = sum(c.importe for c in conceptos)
            monto = round(cot.total * importe / importe_total, 2)
        else:
            monto = 0.0
        acumulado = round(acumulado + monto, 2)
        bolsa = CotizacionDoctor(
            tenant_id=cot.tenant_id,
            cotizacion=cot,
            especialista_id=especialista_id,
            monto_asignado=monto,
            comision_total=comision_de_conceptos(cot, conceptos),
            orden=orden,
        )
        db.session.add(bolsa)
        for c in conceptos:
            c.bolsa = bolsa
        bolsas.append(bolsa)

    cot.comision_doctor_total = round(sum(b.comision_total for b in bolsas), 2)
    return bolsas


def _recalcular_comisiones_bolsas(cot):
    """Recalcula la comisión de TODAS las bolsas desde sus conceptos (un
    ajuste manual previo se pierde, igual que antes con el plan completo).
    `cot.comision_doctor_total` queda como Σ de las bolsas."""
    for bolsa in cot.doctores:
        bolsa.comision_total = comision_de_conceptos(
            cot, [c for c in cot.conceptos if c.bolsa is bolsa],
        )
    cot.comision_doctor_total = round(
        sum(b.comision_total for b in cot.doctores), 2,
    )


def _ubicar_en_bolsa(cot, concepto, incremento):
    """Liga el concepto agregado a la bolsa de su doctor si hay exactamente
    una; si no, abre una bolsa nueva al final. La bolsa absorbe el incremento
    del total del plan.

    Un plan aprobado sin bolsas es un dato inconsistente (la aprobación y el
    backfill siempre las crean). No se inventan aquí: una bolsa nueva sólo
    con el incremento dejaría Σ monto_asignado != total, y recrearlas todas
    con `crear_bolsas` repartiría de nuevo el total sin saber qué abonos ya
    cobró cada doctor. Se rechaza y la transacción se revierte."""
    bolsas = list(cot.doctores)
    if not bolsas:
        raise CobranzaError(
            "El plan no tiene doctores asignados (bolsas); requiere revisión "
            "administrativa antes de agregarle conceptos"
        )
    mismas = [b for b in bolsas if b.especialista_id == concepto.especialista_id]
    if len(mismas) == 1:
        bolsa = mismas[0]
    else:
        bolsa = CotizacionDoctor(
            tenant_id=cot.tenant_id,
            cotizacion=cot,
            especialista_id=concepto.especialista_id,
            monto_asignado=0,
            comision_total=0,
            orden=max((b.orden for b in bolsas), default=-1) + 1,
        )
        db.session.add(bolsa)
    bolsa.monto_asignado = round((bolsa.monto_asignado or 0) + incremento, 2)
    concepto.bolsa = bolsa
    return bolsa


def esta_vencida(cot, hoy=None):
    """Una cotización sin aprobar cuya vigencia ya pasó. Derivado, no almacenado."""
    if cot.estatus not in ("borrador", "enviada"):
        return False
    return bool(cot.valida_hasta and cot.valida_hasta < (hoy or _hoy()))


def aprobar_cotizacion(tenant_id, user_id, cotizacion_id, sucursal_id=None):
    """Congela la comisión y genera el calendario. A partir de aquí no se edita."""
    try:
        return _aprobar_cotizacion(tenant_id, user_id, cotizacion_id, sucursal_id)
    except Exception:
        # Suelta el lock de `_cotizacion_para_pago` también cuando la
        # validación rechaza la aprobación.
        db.session.rollback()
        raise


def _aprobar_cotizacion(tenant_id, user_id, cotizacion_id, sucursal_id):
    # Con lock (SELECT ... FOR UPDATE): dos aprobaciones simultáneas se
    # serializan y la segunda ve el estatus "aprobada" de la primera. Sin él,
    # ambas veían "enviada" y cada una creaba su juego de bolsas (monto
    # asignado y comisión duplicados).
    cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
    if cot.estatus not in ("borrador", "enviada"):
        raise CobranzaError("Sólo se puede aprobar una cotización en borrador o enviada")
    if cot.doctores:
        # Defensa adicional: un plan que ya tiene bolsas ya fue aprobado.
        # Crear otras duplicaría el dinero asignado a cada doctor.
        raise CobranzaError("La cotización ya fue aprobada")
    if not cot.conceptos:
        raise CobranzaError("La cotización necesita al menos un concepto")
    if not cot.fecha_primer_pago:
        raise CobranzaError("Captura la fecha del primer pago antes de aprobar")
    for concepto in cot.conceptos:
        if concepto.especialista_id is None:
            raise CobranzaError(f"Falta el doctor de {concepto.descripcion}")

    if sucursal_id is not None:
        _validar_sucursal(tenant_id, sucursal_id, activa=True)
        cot.sucursal_id = sucursal_id
    elif cot.sucursal_id is not None:
        _validar_sucursal(tenant_id, cot.sucursal_id, activa=True)
    else:
        sucursal_default = _sucursal_activa_default(tenant_id)
        if sucursal_default:
            cot.sucursal_id = sucursal_default.id

    hoy = _hoy()
    if not cot.fecha_inicio_tratamiento:
        cot.fecha_inicio_tratamiento = hoy

    if cot.programados:
        filas = validar_calendario(cot, _calendario_como_dicts(cot))
    else:
        try:
            calculadas = calcular_plan(
                total=cot.total,
                anticipo=cot.anticipo,
                frecuencia=cot.frecuencia,
                fecha_primer_pago=cot.fecha_primer_pago,
                # El vencimiento del anticipo nuevo es la fecha de aprobación.
                # Los pagos históricos conservan su propia fecha real.
                fecha_anticipo=hoy,
                num_parcialidades=(
                    cot.num_parcialidades if cot.monto_parcialidad is None else None
                ),
                monto_parcialidad=cot.monto_parcialidad,
            )
            filas = [
                {
                    "numero": fila["numero"],
                    "fecha_vencimiento": fila["fecha_vencimiento"],
                    "monto_programado": fila["monto"],
                }
                for fila in calculadas
            ]
            filas = validar_calendario(cot, filas)
        except PlanInvalido as e:
            raise CobranzaError(str(e))

    try:
        if not cot.programados:
            reemplazar_calendario(cot, filas)
        else:
            for programado in cot.programados:
                programado.monto_pagado = 0
                programado.estatus = "pendiente"

        # El número de parcialidades queda fijo aunque se haya capturado por monto.
        cot.num_parcialidades = sum(1 for f in filas if f["numero"] >= 1)
        # Bolsas por doctor: congelan la comisión (Σ en comision_doctor_total).
        crear_bolsas(cot)
        cot.estatus = "aprobada"
        cot.aprobada_por = user_id
        cot.aprobada_at = datetime.now(timezone.utc)

        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.refresh(cot)
    return cot


def rechazar_cotizacion(tenant_id, cotizacion_id):
    cot = obtener_cotizacion(tenant_id, cotizacion_id)
    if cot.estatus not in ("borrador", "enviada"):
        raise CobranzaError("Sólo se puede rechazar una cotización sin aprobar")
    cot.estatus = "rechazada"
    db.session.commit()
    return cot


def marcar_cotizacion_enviada(tenant_id, cotizacion_id):
    """Registra el envío sin permitir revivir una cotización cerrada."""
    cot = obtener_cotizacion(tenant_id, cotizacion_id)
    if cot.estatus not in ("borrador", "enviada"):
        raise CobranzaError(
            "Sólo se puede enviar una cotización en borrador o ya enviada"
        )
    if cot.estatus == "borrador":
        cot.estatus = "enviada"
        db.session.commit()
    return cot


def cancelar_cotizacion(tenant_id, cotizacion_id):
    """Cierra el plan. Los abonos ya cobrados y sus ingresos quedan intactos:
    ese dinero entró de verdad.
    """
    cot = obtener_cotizacion(tenant_id, cotizacion_id)
    if cot.estatus != "aprobada":
        raise CobranzaError("Sólo se puede cancelar un plan aprobado y abierto")
    for prog in cot.programados:
        if prog.estatus != "pagado":
            prog.estatus = "cancelado"
    from app.crm.odontograma import al_cancelar_cotizacion
    al_cancelar_cotizacion(tenant_id, cot)
    cot.estatus = "cancelada"
    db.session.commit()
    return cot


def editar_calendario(tenant_id, user_id, cotizacion_id, calendario):
    """Reescribe el calendario de un plan aprobado. Las parcialidades con abono
    (y el anticipo si ya recibió pago) son intocables: deben venir idénticas.
    """
    try:
        cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
        if cot.estatus != "aprobada":
            raise CobranzaError(
                "Sólo se pueden editar las mensualidades de un plan aprobado"
            )

        # Filas intocables: las que ya recibieron algo.
        intocables = {
            p.numero: p for p in cot.programados
            if p.monto_pagado > TOLERANCIA
        }
        try:
            propuestos = {int(item["numero"]): item for item in calendario}
        except (KeyError, TypeError, ValueError):
            raise CobranzaError("El calendario contiene un pago inválido")
        for numero, prog in intocables.items():
            item = propuestos.get(numero)
            if item is None:
                raise CobranzaError(
                    f"La parcialidad {numero} ya tiene un abono y no se puede quitar"
                )
            mismo_monto = abs(
                round(float(item["monto_programado"]), 2) - prog.monto_programado
            ) <= TOLERANCIA
            mismo_fecha = item["fecha_vencimiento"] == prog.fecha_vencimiento
            if not (mismo_monto and mismo_fecha):
                raise CobranzaError(
                    f"La parcialidad {numero} ya tiene un abono: no cambies su "
                    "fecha ni su monto"
                )

        # reemplazar_calendario aplica validar_calendario (numeración, suma == total).
        reemplazar_calendario(cot, calendario)
        db.session.flush()
        # reemplazar_calendario recreó las filas por FK cruda, así que la
        # colección cot.programados en memoria quedó apuntando a los objetos
        # viejos ya borrados. La expiramos para que _recalcular_cascada lea las
        # filas nuevas desde la BD y reasigne monto_pagado/estatus sobre ellas.
        db.session.expire(cot, ["programados"])
        _recalcular_cascada(cot)

        registrar_auditoria(
            tenant_id, user_id, "editar_calendario", cot,
            detalle={"parcialidades": cot.num_parcialidades},
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.refresh(cot)
    return cot


def agregar_concepto(tenant_id, user_id, cotizacion_id, data):
    """Agrega un concepto a un plan aprobado. Sube el total y reparte el
    incremento, en partes iguales, entre las parcialidades pendientes.
    """
    from app.cobranza.calculo import PlanInvalido, montos_por_numero

    try:
        cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
        if cot.estatus != "aprobada":
            raise CobranzaError(
                "Sólo se puede agregar un concepto a un plan aprobado y abierto. "
                "Para un plan liquidado, levanta una cotización nueva."
            )

        pendientes = [
            p for p in sorted(cot.programados, key=lambda p: p.numero)
            if p.numero >= 1 and p.monto_pagado <= TOLERANCIA
        ]
        if not pendientes:
            raise CobranzaError(
                "No quedan mensualidades pendientes donde cobrar el concepto. "
                "Edita primero el calendario para abrir una."
            )

        # Snapshot del concepto (reutiliza el criterio de _construir_conceptos).
        # El tratamiento se valida ANTES de resolver el cupón, igual que en
        # _construir_conceptos y _aplicar_datos: si no, un tratamiento_id
        # inexistente sale disfrazado de "el cupón no aplica a este
        # tratamiento" en vez de "Tratamiento no encontrado".
        # Mismas reglas de doctor y piezas que al crear la cotización.
        data, tratamiento, descripcion, dientes = _preparar_concepto(
            tenant_id, cot.paciente_id, data,
            mensaje_sin_descripcion="El concepto necesita una descripción",
        )
        cantidad = data.get("cantidad") or 1
        cupon_id, precio, descuento_monto = _resolver_cupon_concepto(
            tenant_id, data, cot.fecha, cot.descuento_tipo,
        )

        orden = max((c.orden for c in cot.conceptos), default=-1) + 1
        concepto = CotizacionConcepto(
            tenant_id=tenant_id,
            # Se asocia por la relación, no por la FK cruda: así el concepto
            # nuevo entra a la colección `cot.conceptos` ya cargada en memoria
            # (por ejemplo por el cálculo de `orden` de arriba) y el recálculo
            # de totales de abajo lo ve sin necesitar un expire/refresh.
            cotizacion=cot,
            tratamiento_id=tratamiento.id if tratamiento else None,
            especialista_id=data["especialista_id"],
            por_pieza=data["por_pieza"],
            descripcion=descripcion[:300],
            cantidad=cantidad,
            precio_unitario=precio,
            importe=round(cantidad * precio, 2),
            cupon_id=cupon_id,
            descuento_monto=descuento_monto,
            tipo_servicio=(
                tratamiento.tipo_servicio if tratamiento
                else (data.get("tipo_servicio") or "clinico")
            ),
            comision_especialista_tipo=(
                tratamiento.comision_especialista_tipo if tratamiento
                else (data.get("comision_especialista_tipo") or "porcentaje")
            ),
            comision_especialista_valor=(
                tratamiento.comision_especialista_valor if tratamiento
                else (data.get("comision_especialista_valor") or 0)
            ),
            orden=orden,
        )
        db.session.add(concepto)
        db.session.flush()
        if dientes:
            from app.crm.odontograma import crear_dientes_de_concepto
            crear_dientes_de_concepto(tenant_id, user_id, concepto, dientes)

        # Recalcula totales respetando el descuento vigente.
        conceptos_dicts = [
            {"cantidad": c.cantidad, "precio_unitario": c.precio_unitario}
            for c in cot.conceptos
        ]
        subtotal, total_nuevo = calcular_totales(
            conceptos_dicts, cot.descuento_tipo, cot.descuento_valor,
        )
        delta = round(total_nuevo - cot.total, 2)
        if delta <= TOLERANCIA:
            raise CobranzaError("El concepto no incrementa el total del plan")

        # Reparte el delta en partes iguales entre las pendientes.
        # montos_por_numero lanza PlanInvalido (ValueError) si el delta es
        # demasiado chico frente al número de pendientes; se traduce a
        # CobranzaError para que la ruta responda 400 y no 500.
        try:
            incrementos = montos_por_numero(delta, len(pendientes))
        except PlanInvalido as e:
            raise CobranzaError(str(e))
        for prog, extra in zip(pendientes, incrementos):
            prog.monto_programado = round(prog.monto_programado + extra, 2)

        cot.subtotal = subtotal
        cot.total = total_nuevo
        _ubicar_en_bolsa(cot, concepto, delta)
        _recalcular_comisiones_bolsas(cot)
        db.session.flush()
        _recalcular_cascada(cot)

        registrar_auditoria(
            tenant_id, user_id, "agregar_concepto", cot, monto=delta,
            detalle={"descripcion": descripcion[:300], "total": total_nuevo},
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.refresh(cot)
    return cot


# ── Pagos y cascada ──────────────────────────────────────────────────────────

def total_pagado(cot):
    return round(sum(p.monto for p in cot.pagos), 2)


def saldo(cot):
    return round(cot.total - total_pagado(cot), 2)


def parcialidades_pagadas(cot):
    """Cuántas parcialidades están cubiertas; el anticipo no cuenta."""
    return sum(
        1 for p in cot.programados
        if p.numero >= 1 and p.estatus == "pagado"
    )


def _cotizacion_para_pago(tenant_id, cotizacion_id):
    """Carga y bloquea el plan mientras se recalcula su saldo.

    SQLite ignora FOR UPDATE en tests; las bases de producción serializan dos
    cobros concurrentes y evitan que ambos gasten el mismo saldo.
    """
    cot = Cotizacion.query.filter_by(
        id=cotizacion_id, tenant_id=tenant_id,
    ).with_for_update().first()
    if not cot:
        raise CobranzaNotFound("Cotización no encontrada")
    return cot


def _validar_metodo_pago(tenant_id, metodo_pago_id):
    if metodo_pago_id is None:
        return None
    metodo = MetodoPago.query.filter_by(
        id=metodo_pago_id, tenant_id=tenant_id,
    ).first()
    if not metodo:
        raise CobranzaError("Método de pago no encontrado")
    return metodo


def _recalcular_cascada(cot):
    """Reparte todos los pagos del plan sobre el calendario. Idempotente."""
    from app.cobranza.calculo import aplicar_cascada, Sobrepago

    programados = sorted(cot.programados, key=lambda p: p.numero)
    pagos = sorted(cot.pagos, key=lambda p: (p.fecha, p.id or 0))
    try:
        return aplicar_cascada(programados, pagos)
    except Sobrepago as error:
        raise CobranzaError(str(error))


def fechas_abono_por_parcialidad(cot):
    """`{numero: [fecha, ...]}` — cuándo entró el dinero que cubre cada fila.

    `fecha_vencimiento` es la fecha *programada* de la parcialidad y nunca se
    mueve cuando el paciente paga; esta es la fecha *real* de los abonos que la
    cubrieron. Presentarlas juntas evita que se lean como si fueran la misma.

    Usa `repartir`, no `aplicar_cascada`: el detalle es un GET y no debe dejar
    `monto_pagado` ni `estatus` marcados como sucios en la sesión.
    """
    from app.cobranza.calculo import repartir

    programados = sorted(cot.programados, key=lambda p: p.numero)
    pagos = sorted(cot.pagos, key=lambda p: (p.fecha, p.id or 0))
    asignaciones, _cubierto, _sobrantes = repartir(programados, pagos)

    fechas = {}
    for pago, prog, _monto in asignaciones:
        fechas.setdefault(prog.numero, []).append(pago.fecha)
    return fechas


def _etiqueta_abono(cot, pago, asignaciones, bolsa=None):
    """Etiqueta legible del abono en el EDR.

    Un mismo abono puede cubrir el anticipo y una o varias parcialidades; la
    etiqueta lo dice todo en vez de quedarse sólo con el anticipo. Con
    `bolsa` (plan de varios doctores) agrega " · <doctor>".
    """
    etiqueta = _etiqueta_abono_base(cot, pago, asignaciones)
    if bolsa is None:
        return etiqueta
    doctor = bolsa.especialista.nombre if bolsa.especialista else "Sin doctor"
    return f"{etiqueta} · {doctor}"


def _etiqueta_abono_base(cot, pago, asignaciones):
    numeros = [
        programado.numero
        for pago_asignado, programado, _monto in asignaciones
        if pago_asignado is pago
    ]
    parciales = [numero for numero in numeros if numero >= 1]
    if not parciales:
        return f"{cot.folio} · Anticipo"

    primero = min(parciales)
    ultimo = max(parciales)
    if primero == ultimo:
        detalle = f"Abono {primero}/{cot.num_parcialidades}"
    else:
        detalle = f"Abono {primero}–{ultimo}/{cot.num_parcialidades}"
    if 0 in numeros:
        detalle = f"Anticipo + {detalle}"
    return f"{cot.folio} · {detalle}"


def _ingresos_de(pago):
    """Ingresos del abono leídos de los enlaces (siempre al día en la sesión,
    a diferencia de la relación viewonly `Pago.ingresos`)."""
    return [e.ingreso for e in pago.enlaces if e.ingreso is not None]


def _ingresos_de_bolsa(cot, bolsa):
    """Ingresos ya ligados a la bolsa, leídos de los enlaces de los pagos del
    plan (las relaciones viewonly se quedan viejas dentro de la transacción).

    Con una sola bolsa, un enlace sin bolsa (dato heredado) también es suyo:
    no hay otro doctor a quien atribuirlo.
    """
    unica = len(cot.doctores) == 1
    return [
        e.ingreso
        for p in cot.pagos
        for e in p.enlaces
        if e.ingreso is not None
        and (e.bolsa is bolsa or (unica and e.bolsa is None))
    ]


def repartir_abono(cot, monto):
    """Reparte `monto` entre las bolsas en proporción a lo que le falta cobrar
    a cada una (spec §6.6). Pura: no escribe nada.

    Lo histórico cuenta como cobrado (atribuido por `monto_asignado / total`)
    aunque no tenga ingreso. Devuelve `[(bolsa, monto_b)]` sin montos <= 0 y
    con Σ == `monto` exacto al centavo.
    """
    monto = round(monto, 2)
    total = cot.total or 0
    historico = sum(p.monto for p in cot.pagos if p.historico)
    bolsas = sorted(cot.doctores, key=lambda b: b.orden)

    def repartido(b):
        propio = sum(i.monto for i in _ingresos_de_bolsa(cot, b))
        return propio + (historico * b.monto_asignado / total if total else 0)

    # Pendientes a centavos: un residuo de float (1e-13) no debe dejar activa
    # a una bolsa ya cobrada, y un centavo pendiente sí va a quien lo debe.
    pend = [
        (b, round(max(0.0, b.monto_asignado - repartido(b)), 2)) for b in bolsas
    ]
    base = round(sum(p for _, p in pend), 2)
    if base <= 0:
        pend = [(b, b.monto_asignado) for b in bolsas]
        base = sum(p for _, p in pend)
    activos = [(b, p) for b, p in pend if p > 0]

    salida, acumulado = [], 0.0
    for k, (b, p) in enumerate(activos):
        restante = round(monto - acumulado, 2)
        if k == len(activos) - 1:
            m = restante
        else:
            # Topado en lo que queda: el redondeo de varios centavos nunca
            # deja a la última bolsa con un monto negativo.
            m = min(round(monto * p / base, 2), restante)
        acumulado = round(acumulado + m, 2)
        if m > 0:
            salida.append((b, m))
    return salida


def _comision_bolsa(cot, bolsa, monto_nuevo):
    """Comisión del ingreso nuevo de la bolsa: acumulado sobre SU dinero (sin
    históricos) contra su `comision_total`, menos lo ya generado. Nunca
    negativa y nunca pasa del total de la bolsa."""
    if not bolsa.monto_asignado:
        return 0.0
    propios = _ingresos_de_bolsa(cot, bolsa)
    cobrado = round(sum(i.monto for i in propios) + monto_nuevo, 2)
    objetivo = round(
        (bolsa.comision_total or 0) * min(1.0, cobrado / bolsa.monto_asignado), 2,
    )
    ya_generada = round(sum((i.comision_doctor or 0) for i in propios), 2)
    return max(0.0, round(objetivo - ya_generada, 2))


def _comision_doctor_del_pago(cot, pago):
    """Prorrateo acumulado que absorbe centavos sin exceder la comisión total.

    Fórmula del plan completo; sólo la usan los planes sin bolsas (datos
    heredados). Con bolsas, ver `_comision_bolsa`.
    """
    if not cot.total:
        return 0.0
    pagos_normales = [p for p in cot.pagos if not p.historico]
    monto_acumulado = round(sum(p.monto for p in pagos_normales), 2)
    objetivo_acumulado = round(
        (cot.comision_doctor_total or 0) * (monto_acumulado / cot.total), 2,
    )
    ya_generada = round(sum(
        (i.comision_doctor or 0)
        for p in pagos_normales if p is not pago
        for i in _ingresos_de(p)
    ), 2)
    return max(0.0, round(objetivo_acumulado - ya_generada, 2))


def _crear_ingresos(cot, pago, asignaciones, metodo, sucursal_id=None):
    """Registra el abono en el EDR dentro de la transacción del pago: un
    Ingreso por bolsa de doctor (spec §6.6), todos en una misma visita.

    `sucursal_id` llega del turno de quien cobra. Default None para no romper a
    ningún llamador que todavía no la conozca.

    Un plan sin bolsas (datos heredados) genera, como siempre, un solo ingreso
    con el doctor del plan y la fórmula acumulada del plan completo.
    """
    import secrets

    from app.crm.services import sincronizar_visita_ingreso
    from app.edr.services import repartir_proporcional

    comision_bancaria = round(
        pago.monto * ((metodo.comision_pct or 0) if metodo else 0) / 100, 2,
    )
    bolsas = list(cot.doctores)

    if not bolsas:
        renglones = [(None, pago.monto, cot.especialista_id,
                      _comision_doctor_del_pago(cot, pago), cot.conceptos)]
    else:
        varias = len(bolsas) > 1
        renglones = []
        for bolsa, monto in repartir_abono(cot, pago.monto):
            renglones.append((
                bolsa, monto,
                bolsa.especialista_id,
                _comision_bolsa(cot, bolsa, monto),
                [c for c in cot.conceptos if c.bolsa is bolsa]
                if varias else cot.conceptos,
            ))

    if not renglones:
        raise CobranzaError("No se pudo repartir el abono entre los doctores")
    bancarias = repartir_proporcional(
        comision_bancaria, [monto for _, monto, *_ in renglones],
    )
    visita_uid = secrets.token_hex(16) if len(renglones) > 1 else None

    ingresos = []
    for (bolsa, monto, especialista_id, comision, conceptos), bancaria in zip(
        renglones, bancarias,
    ):
        principal = max(conceptos, key=lambda c: c.importe, default=None)
        ingreso = _nuevo_ingreso_de_abono(
            cot, pago,
            nombre_tratamiento=_etiqueta_abono(
                cot, pago, asignaciones,
                bolsa=bolsa if len(bolsas) > 1 else None,
            ),
            especialista_id=especialista_id,
            sucursal_id=sucursal_id,
            monto=monto,
            comision_bancaria=bancaria,
            comision_doctor=comision,
            tipo_servicio=principal.tipo_servicio if principal else "clinico",
            visita_uid=visita_uid,
        )
        db.session.flush()
        pago.enlaces.append(CobranzaPagoIngreso(
            tenant_id=cot.tenant_id, ingreso=ingreso, bolsa=bolsa,
        ))
        ingresos.append(ingreso)
    # Columna deprecada, escrita sólo cuando el abono tiene UN ingreso: así un
    # rollback del código (o el downgrade de la migración) sigue viendo el
    # ingreso de los abonos de un solo doctor. Un abono repartido entre varios
    # doctores no cabe en el esquema viejo y la deja en NULL. Los borrados
    # (`eliminar_pago`, `eliminar_cotizacion`) la sueltan antes de borrar.
    pago.ingreso_id = ingresos[0].id if len(ingresos) == 1 else None
    db.session.flush()
    # Una visita por abono: la función agrupa por `visita_uid`.
    sincronizar_visita_ingreso(ingresos[0])
    return ingresos


def _nuevo_ingreso_de_abono(cot, pago, **campos):
    from app.edr.models import Ingreso

    ingreso = Ingreso(
        tenant_id=cot.tenant_id,
        fecha=pago.fecha,
        tratamiento_id=None,
        paciente=cot.paciente.nombre if cot.paciente else "Paciente",
        paciente_id=cot.paciente_id,
        metodo_pago_id=pago.metodo_pago_id,
        # Todavía no se factura: el ingreso nace sin factura y `agrupar_en_ticket`
        # lo marca al agruparlo. OJO: `factura` NO es el candado del plan (ése lo
        # aplica `ingreso_bloqueado_para_factura`), es la llave del cálculo de
        # IVA en app/facturacion/iva.py.
        factura=False,
        comentarios=f"Plan de pagos {cot.folio}",
        **campos,
    )
    db.session.add(ingreso)
    return ingreso


def _marcar_liquidada(cot):
    """Cierra el saldo; ticket y correo se procesan después del commit."""
    cot.estatus = "liquidada"
    cot.facturacion_error = None
    cot.facturacion_actualizada_at = datetime.now(timezone.utc)
    cot.facturacion_estado = (
        "pendiente" if cot.requiere_factura else "no_requerida"
    )


def registrar_pago(tenant_id, user_id, cotizacion_id, data):
    """Registra un abono de forma atómica e idempotente.

    El pago, la cascada y el Ingreso se confirman primero. Si liquida el plan,
    ticket y correo se intentan después; sus fallos nunca revierten dinero.
    """
    clave = (data.get("idempotency_key") or "").strip() or None
    if clave and len(clave) > 64:
        raise CobranzaError("La clave de idempotencia es demasiado larga")

    try:
        cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
        if clave:
            existente = Pago.query.filter_by(
                tenant_id=tenant_id,
                cotizacion_id=cotizacion_id,
                idempotency_key=clave,
            ).first()
            if existente:
                # Cierra la transacción antes de salir: `_cotizacion_para_pago`
                # dejó un SELECT ... FOR UPDATE que en MySQL sostendría el lock
                # de la fila hasta el teardown del request.
                db.session.rollback()
                existente._idempotent_replay = True
                return existente

        if cot.estatus != "aprobada":
            raise CobranzaError(
                "Sólo se pueden registrar pagos en una cotización aprobada"
            )

        monto = round(float(data.get("monto") or 0), 2)
        if monto <= 0:
            raise CobranzaError("El monto del pago debe ser mayor a cero")
        metodo = _validar_metodo_pago(tenant_id, data.get("metodo_pago_id"))

        # Se asocia por la relación, no por la FK: un flush no agrega la fila a
        # una colección `cot.pagos` que ya estuviera materializada, y todo lo que
        # sigue (cascada, comisión, saldo) lee de ahí.
        pago = Pago(
            tenant_id=tenant_id,
            cotizacion=cot,
            fecha=data["fecha"],
            monto=monto,
            metodo_pago_id=metodo.id if metodo else None,
            historico=bool(data.get("historico")),
            idempotency_key=clave,
            notas=data.get("notas"),
            created_by=user_id,
        )
        db.session.add(pago)
        db.session.flush()

        asignaciones = _recalcular_cascada(cot)
        if not pago.historico:
            _crear_ingresos(cot, pago, asignaciones, metodo,
                            sucursal_id=data.get("sucursal_id"))
        if saldo(cot) <= TOLERANCIA:
            _marcar_liquidada(cot)
        db.session.commit()
    except IntegrityError as error:
        db.session.rollback()
        # Dos reintentos idénticos pueden competir antes de ver la fila del otro.
        if clave:
            existente = Pago.query.filter_by(
                tenant_id=tenant_id,
                cotizacion_id=cotizacion_id,
                idempotency_key=clave,
            ).first()
            if existente:
                existente._idempotent_replay = True
                return existente
        raise error
    except Exception:
        db.session.rollback()
        raise

    pago._idempotent_replay = False
    if cot.estatus == "liquidada" and cot.requiere_factura:
        # Esta función captura y persiste sus propios errores.
        procesar_facturacion_liquidacion(tenant_id, cot.id)
        db.session.refresh(pago)
    return pago


def eliminar_pago(tenant_id, user_id, pago_id):
    """Borra un abono no liquidado, TODOS sus Ingresos (uno por bolsa) con sus
    visitas y recalcula el calendario. Si algún ingreso ya está en un ticket o
    tiene la comisión pagada, no se borra nada."""
    from app.crm.services import eliminar_visita_ingreso
    from app.edr.models import Ingreso, PagoComisionIngreso

    try:
        pago = Pago.query.filter_by(
            id=pago_id, tenant_id=tenant_id,
        ).with_for_update().first()
        if not pago:
            raise CobranzaNotFound("Pago no encontrado")
        cot = _cotizacion_para_pago(tenant_id, pago.cotizacion_id)
        if cot.estatus == "liquidada":
            raise CobranzaError(
                "No se puede eliminar un pago de un plan liquidado"
            )

        ingresos = _ingresos_de(pago)
        for ingreso in ingresos:
            if ingreso.ticket_id:
                raise CobranzaError("Ese abono ya está en un ticket de facturación")
            if PagoComisionIngreso.query.filter_by(
                tenant_id=tenant_id, ingreso_id=ingreso.id,
            ).first():
                raise CobranzaError(
                    "La comisión de ese abono ya fue pagada; revierte primero "
                    "el pago al doctor"
                )

        registrar_auditoria(
            tenant_id, user_id, "eliminar_pago", cot, monto=pago.monto,
            detalle={"pago_id": pago_id},
        )

        # Columna deprecada: suelta la FK vieja antes de borrar los ingresos
        # (en MySQL el orden del DELETE ya no lo impone ninguna relación).
        pago.ingreso_id = None
        db.session.flush()
        db.session.delete(pago)
        for ingreso in ingresos:
            eliminar_visita_ingreso(tenant_id, ingreso.id)
            db.session.delete(ingreso)
        db.session.flush()
        db.session.refresh(cot)
        _recalcular_cascada(cot)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


# ── Devoluciones ─────────────────────────────────────────────────────────────

def devolvible(cot):
    """Lo que aún se puede devolver: cobrado NO histórico menos lo ya devuelto.

    Los pagos históricos se excluyen: nunca generaron Ingreso, así que un
    contra-asiento negativo sobre ellos restaría de las ventas un dinero que
    este módulo jamás sumó.
    """
    cobrado = round(sum(p.monto for p in cot.pagos if not p.historico), 2)
    ya_devuelto = round(sum(d.monto for d in cot.devoluciones), 2)
    return round(cobrado - ya_devuelto, 2)


def _comision_revertida(tenant_id, ingresos):
    """Comisión ya revertida (por devoluciones previas) sobre `ingresos`."""
    from app.cobranza.models import ComisionReversion

    ids = [i.id for i in ingresos]
    if not ids:
        return 0.0
    return round(sum(
        r.monto for r in ComisionReversion.query.filter(
            ComisionReversion.tenant_id == tenant_id,
            ComisionReversion.ingreso_id.in_(ids),
        ).all()
    ), 2)


def reversion_comision_bolsa(cot, bolsa, monto):
    """Comisión de la bolsa a revertir por una devolución de `monto` (spec
    §6.8): prorratea su `comision_total` sobre el total del plan, topada en
    lo que la bolsa devengó menos lo ya revertido de ella."""
    if not cot.total:
        return 0.0
    objetivo = round((bolsa.comision_total or 0) * monto / cot.total, 2)
    ingresos = _ingresos_de_bolsa(cot, bolsa)
    devengada = round(sum((i.comision_doctor or 0) for i in ingresos), 2)
    revertida = _comision_revertida(cot.tenant_id, ingresos)
    return max(0.0, min(objetivo, round(devengada - revertida, 2)))


def reversion_comision(cot, monto):
    """Comisión del doctor a revertir por una devolución de `monto`.

    Con bolsas es la suma de `reversion_comision_bolsa`. Un plan heredado sin
    bolsas prorratea sobre el total del plan, pero nunca revierte más comisión
    de la que el plan llegó a devengar (descontando lo ya revertido por
    devoluciones previas, vía `ComisionReversion`).
    """
    if not cot.total:
        return 0.0
    if cot.doctores:
        return round(sum(
            reversion_comision_bolsa(cot, b, monto) for b in cot.doctores
        ), 2)
    objetivo = round((cot.comision_doctor_total or 0) * (monto / cot.total), 2)
    ingresos_plan = [i for p in cot.pagos for i in _ingresos_de(p)]
    devengada = round(sum((i.comision_doctor or 0) for i in ingresos_plan), 2)
    revertida = _comision_revertida(cot.tenant_id, ingresos_plan)
    return max(0.0, min(objetivo, round(devengada - revertida, 2)))


def registrar_devolucion(tenant_id, user_id, cotizacion_id, data):
    """Registra una devolución sobre un plan cancelado. Crea un GastoOperativo
    (el dinero sale de caja) y revierte la comisión del doctor devengada
    sobre los abonos del plan; NO toca los Pago existentes.
    """
    from app.edr.models import GastoOperativo

    try:
        cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
        if cot.estatus != "cancelada":
            raise CobranzaError(
                "Sólo se puede registrar una devolución en un plan cancelado"
            )
        monto = round(float(data.get("monto") or 0), 2)
        if monto <= 0:
            raise CobranzaError("El monto de la devolución debe ser mayor a cero")
        disponible = devolvible(cot)
        if monto > disponible + TOLERANCIA:
            raise CobranzaError(
                f"La devolución excede lo disponible: hay ${disponible:,.2f} "
                "por devolver."
            )
        metodo = _validar_metodo_pago(tenant_id, data.get("metodo_pago_id"))

        from app.ajustes.models import TIPO_EFECTIVO
        gasto = GastoOperativo(
            tenant_id=tenant_id,
            fecha=data["fecha"],
            tipo="variable",
            monto=monto,
            concepto_nombre=f"Devolución {cot.folio}",
            # El dinero devuelto en efectivo sale del cajón: que baje solo el
            # corte, sin que nadie lo capture dos veces.
            metodo_pago_id=metodo.id if metodo else None,
            sale_de_caja=bool(metodo and metodo.tipo == TIPO_EFECTIVO),
            created_by=user_id,
        )
        db.session.add(gasto)
        db.session.flush()

        devolucion = Devolucion(
            tenant_id=tenant_id,
            cotizacion_id=cot.id,
            fecha=data["fecha"],
            monto=monto,
            metodo_pago_id=metodo.id if metodo else None,
            motivo=(data.get("motivo") or None),
            gasto_id=gasto.id,
            created_by=user_id,
        )
        db.session.add(devolucion)
        db.session.flush()

        _revertir_comision_doctor(tenant_id, cot, devolucion, monto)

        registrar_auditoria(
            tenant_id, user_id, "devolucion", cot, monto=monto,
            detalle={"metodo_pago_id": metodo.id if metodo else None},
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.refresh(devolucion)
    return devolucion


def _revertir_comision_doctor(tenant_id, cot, devolucion, monto_devuelto):
    """Reparte la comisión a revertir (por `monto_devuelto`) sobre los abonos
    del plan, oldest-first, creando filas ComisionReversion. Marca cada tramo
    como pagada_al_revertir según si el ingreso del abono ya estaba liquidado.

    Con bolsas, cada bolsa revierte su `reversion_comision_bolsa` sólo sobre
    sus propios ingresos (spec §6.8). Sin bolsas (plan heredado), el monto de
    `reversion_comision` se reparte sobre todos los ingresos del plan.
    """
    from app.cobranza.models import ComisionReversion
    from app.edr.models import PagoComisionIngreso

    # Calcular antes de escribir: las filas nuevas de esta devolución no deben
    # contar como "ya revertido" (autoflush) al calcular otra bolsa.
    if cot.doctores:
        objetivos = [
            (b, round(reversion_comision_bolsa(cot, b, monto_devuelto), 2))
            for b in cot.doctores
        ]
    else:
        objetivos = [(None, round(reversion_comision(cot, monto_devuelto), 2))]
    if all(R <= 0 for _, R in objetivos):
        return

    pagos = sorted(cot.pagos, key=lambda p: (p.fecha, p.id or 0))
    liquidados = {
        f.ingreso_id
        for f in PagoComisionIngreso.query.filter_by(tenant_id=tenant_id).all()
    }
    # Ya revertido por devoluciones previas, por ingreso.
    previas = {}
    for r in ComisionReversion.query.filter_by(tenant_id=tenant_id).all():
        previas[r.ingreso_id] = previas.get(r.ingreso_id, 0) + r.monto

    for bolsa, R in objetivos:
        if R <= 0:
            continue
        propios = (
            None if bolsa is None
            else {id(i) for i in _ingresos_de_bolsa(cot, bolsa)}
        )
        # Ingresos de abono de la bolsa (con comisión), oldest-first.
        abonos = [
            i for p in pagos for i in _ingresos_de(p)
            if (i.comision_doctor or 0) > 0
            and (propios is None or id(i) in propios)
        ]
        restante = R
        for ing in abonos:
            if restante <= 0:
                break
            disponible = round(
                (ing.comision_doctor or 0) - previas.get(ing.id, 0), 2,
            )
            if disponible <= 0:
                continue
            tramo = round(min(restante, disponible), 2)
            db.session.add(ComisionReversion(
                tenant_id=tenant_id,
                devolucion_id=devolucion.id,
                ingreso_id=ing.id,
                monto=tramo,
                pagada_al_revertir=(ing.id in liquidados),
            ))
            previas[ing.id] = previas.get(ing.id, 0) + tramo
            restante = round(restante - tramo, 2)


def total_pagado_devuelto(cot):
    return round(sum(d.monto for d in cot.devoluciones), 2)


# ── Facturación posterior a la liquidación ───────────────────────────────────

def ingreso_bloqueado_para_factura(ingreso):
    """Mensaje de bloqueo para un abono cuyo plan todavía está abierto."""
    pago = getattr(ingreso, "cobranza_pago", None)
    if pago is None:
        return None
    if pago.cotizacion.estatus in ("liquidada", "cancelada"):
        return None
    return (
        "Este abono pertenece a un plan de pagos que aún no está liquidado. "
        "Podrás facturarlo cuando el tratamiento esté pagado por completo."
    )


def ingreso_bloqueado_para_edicion(ingreso):
    """Mensaje de bloqueo si el ingreso es el abono o la devolución de un plan.

    El monto y la comisión se administran desde la cotización; editar el
    Ingreso suelto los descuadra.
    """
    pago = getattr(ingreso, "cobranza_pago", None)
    if pago is not None:
        return (
            f"Este ingreso es el abono de un plan de pagos ({pago.cotizacion.folio}). "
            "Modifícalo o elimínalo desde la cotización, en Cobranza."
        )
    devolucion = getattr(ingreso, "cobranza_devolucion", None)
    if devolucion is not None:
        return (
            f"Este ingreso es una devolución del plan {devolucion.cotizacion.folio}. "
            "Adminístralo desde la cotización, en Cobranza."
        )
    return None


def absorber_ajuste_de_comision(ingreso, delta):
    """Traslada al plan un ajuste manual de la comisión de uno de sus abonos.

    `_comision_doctor_del_pago` reparte de forma acumulada contra
    `comision_doctor_total`: si el admin sube la comisión de un abono y el
    total se queda igual, los abonos que faltan generan menos para no pasarse
    del total. Subiendo el total por el mismo delta, el ajuste se queda en el
    abono editado y los siguientes siguen generando lo suyo.

    Con bolsas, el delta también sube la `comision_total` de la bolsa del
    ingreso (`_comision_bolsa` reparte contra ella), y Σ bolsas sigue igual al
    total del plan.

    No hace nada si el ingreso no es el abono de un plan.
    """
    pago = getattr(ingreso, "cobranza_pago", None)
    if pago is None or pago.cotizacion is None:
        return None
    cot = pago.cotizacion
    enlace = next((e for e in pago.enlaces if e.ingreso_id == ingreso.id), None)
    if enlace is not None and enlace.bolsa is not None:
        enlace.bolsa.comision_total = max(
            0.0, round((enlace.bolsa.comision_total or 0) + delta, 2),
        )
    cot.comision_doctor_total = max(
        0.0, round((cot.comision_doctor_total or 0) + delta, 2),
    )
    return cot


def agrupar_en_ticket(cot):
    """Crea o reutiliza un único ticket para los ingresos no históricos.

    Es idempotente: reintentar devuelve el ticket existente y sólo adjunta los
    ingresos que falten.
    """
    from app.edr.models import Ingreso
    from app.facturacion.models import TICKET_SIN_TIMBRAR, Ticket
    from app.facturacion.services import asignar_ticket

    # Un plan cancelado también se factura: sus abonos son dinero que el paciente
    # pagó de verdad y tiene derecho a su comprobante.
    if cot.estatus not in ("liquidada", "cancelada"):
        raise CobranzaError(
            "El plan debe estar liquidado o cancelado antes de crear el ticket"
        )
    sucursal = _validar_sucursal(cot.tenant_id, cot.sucursal_id, activa=True)
    if not sucursal:
        raise CobranzaError("Selecciona una sucursal activa para poder facturar")

    # Todos los ingresos de todos los abonos (uno por bolsa), en orden
    # (fecha, pago, bolsa.orden).
    ingresos = [
        enlace.ingreso
        for pago in sorted(cot.pagos, key=lambda p: (p.fecha, p.id or 0))
        for enlace in sorted(
            pago.enlaces,
            key=lambda e: (e.bolsa.orden if e.bolsa is not None else -1,
                           e.ingreso_id or 0),
        )
        if enlace.ingreso is not None
        and enlace.ingreso.tenant_id == cot.tenant_id
    ]
    if not ingresos:
        return None

    ticket_ids = {ingreso.ticket_id for ingreso in ingresos if ingreso.ticket_id}
    if len(ticket_ids) > 1:
        raise CobranzaError(
            "Los abonos del plan están repartidos entre varios tickets; "
            "requieren revisión administrativa"
        )

    # Agrupar en un ticket ES facturar, así que los ingresos se marcan antes de
    # asignarlos: `recalcular_total` (dentro de `asignar_ticket`) lee `factura`
    # para decidir si el concepto grava IVA, y con el flag apagado el CFDI se
    # timbraría en ceros.
    for ingreso in ingresos:
        ingreso.factura = True
    db.session.flush()

    ticket = None
    if ticket_ids:
        ticket = Ticket.query.filter_by(
            id=next(iter(ticket_ids)),
            tenant_id=cot.tenant_id,
            sucursal_id=cot.sucursal_id,
        ).first()
        if not ticket:
            raise CobranzaError("El ticket existente no pertenece a esta cotización")
        faltantes = [ingreso for ingreso in ingresos if not ingreso.ticket_id]
        if faltantes and ticket.estado != TICKET_SIN_TIMBRAR:
            raise CobranzaError(
                "El ticket ya fue timbrado y no admite abonos faltantes"
            )
    else:
        ticket = asignar_ticket(ingresos[0], cot.sucursal_id)
        faltantes = ingresos[1:]

    for ingreso in faltantes:
        asignar_ticket(
            ingreso, cot.sucursal_id, ticket_folio=ticket.folio,
        )
    return ticket


def _aviso_abonos_historicos(cot):
    """Mensaje si el ticket no cubre todo lo cobrado por haber pagos históricos.

    Un pago histórico se capturó como ya cobrado antes de adoptar el módulo, así
    que no generó `Ingreso` y no puede entrar al ticket. Facturar sólo una parte
    de lo cobrado no es un éxito limpio: el paciente recibe el link y se
    encuentra con menos de lo que pagó.
    """
    cubierto = round(sum(p.monto for p in cot.pagos if p.enlaces), 2)
    cobrado = total_pagado(cot)
    faltante = round(cobrado - cubierto, 2)
    if faltante <= TOLERANCIA:
        return None
    return (
        f"Sólo se facturaron los abonos registrados en el sistema: "
        f"${cubierto:,.2f} de ${cobrado:,.2f} cobrados. Los ${faltante:,.2f} "
        "restantes son pagos históricos, capturados como ya cobrados antes de "
        "usar el módulo de cobranza, y no generan un ingreso facturable."
    )


def _guardar_estado_facturacion(cot, estado, error=None):
    cot.facturacion_estado = estado
    cot.facturacion_error = str(error)[:2000] if error else None
    cot.facturacion_actualizada_at = datetime.now(timezone.utc)
    db.session.commit()


def procesar_facturacion_liquidacion(tenant_id, cotizacion_id):
    """Intenta ticket y correo sin poner en riesgo el pago ya confirmado."""
    from flask import current_app

    cot = obtener_cotizacion(tenant_id, cotizacion_id)
    # Un plan cancelado ya no cobrará más, pero lo cobrado sí se factura.
    if cot.estatus not in ("liquidada", "cancelada"):
        raise CobranzaError("El plan todavía no está liquidado")
    if not cot.requiere_factura:
        _guardar_estado_facturacion(cot, "no_requerida")
        return {"estado": cot.facturacion_estado, "ticket_id": None}

    # Si ya se cerró, un retry es una lectura idempotente.
    if cot.facturacion_estado in ("completada", "parcial_historicos"):
        ticket_ids = {
            ingreso.ticket_id
            for pago in cot.pagos
            for ingreso in _ingresos_de(pago)
            if ingreso.ticket_id
        }
        resultado = {
            "estado": cot.facturacion_estado,
            "ticket_id": next(iter(ticket_ids), None),
        }
        if cot.facturacion_error:
            resultado["error"] = cot.facturacion_error
        return resultado

    try:
        ticket = agrupar_en_ticket(cot)
        if ticket is None:
            _guardar_estado_facturacion(
                cot,
                "sin_ingresos",
                "El plan sólo contiene pagos históricos; no hay ingresos "
                "nuevos que agrupar en un ticket.",
            )
            return {
                "estado": cot.facturacion_estado,
                "error": cot.facturacion_error,
                "ticket_id": None,
            }
        _guardar_estado_facturacion(cot, "ticket_creado")
    except Exception as error:
        db.session.rollback()
        cot = obtener_cotizacion(tenant_id, cotizacion_id)
        _guardar_estado_facturacion(cot, "error_ticket", error)
        current_app.logger.exception(
            "No se pudo crear el ticket del plan %s", cot.folio,
        )
        return {
            "estado": cot.facturacion_estado,
            "error": cot.facturacion_error,
            "ticket_id": None,
        }

    # El ticket ya está confirmado. SMTP ocurre fuera de esa transacción.
    try:
        from app.cobranza.correo import enviar_link_facturacion
        enviado = enviar_link_facturacion(cot, ticket)
        if not enviado:
            raise CobranzaError("SMTP no está configurado")
    except Exception as error:
        db.session.rollback()
        cot = obtener_cotizacion(tenant_id, cotizacion_id)
        _guardar_estado_facturacion(cot, "error_correo", error)
        current_app.logger.exception(
            "No se pudo avisar la liquidación del plan %s", cot.folio,
        )
        return {
            "estado": cot.facturacion_estado,
            "error": cot.facturacion_error,
            "ticket_id": ticket.id,
        }

    cot = obtener_cotizacion(tenant_id, cotizacion_id)
    # El correo salió, pero si el ticket dejó fuera abonos históricos el paciente
    # sólo podrá facturar una parte: se distingue del éxito limpio.
    aviso = _aviso_abonos_historicos(cot)
    if aviso:
        _guardar_estado_facturacion(cot, "parcial_historicos", aviso)
        return {
            "estado": cot.facturacion_estado,
            "error": cot.facturacion_error,
            "ticket_id": ticket.id,
        }
    _guardar_estado_facturacion(cot, "completada")
    return {"estado": "completada", "ticket_id": ticket.id}


# ── Auditoría ────────────────────────────────────────────────────────────────

def registrar_auditoria(tenant_id, user_id, accion, cot, *, monto=None, detalle=None):
    """Agrega una fila de bitácora a la sesión. NO hace commit: viaja dentro de
    la transacción de la operación que la origina, así un rollback la deshace.
    """
    db.session.add(CobranzaAuditoria(
        tenant_id=tenant_id,
        usuario_id=user_id,
        accion=accion,
        cotizacion_id=cot.id,
        cotizacion_folio=cot.folio,
        paciente=cot.paciente.nombre if cot.paciente else None,
        monto=monto,
        detalle=detalle,
    ))


def reasignar_especialista(tenant_id, user_id, cotizacion_id, especialista_id,
                           cotizacion_doctor_id=None):
    """Cambia el doctor de una bolsa de un plan ya en cobranza (spec §6.9).

    Mueve la bolsa, sus conceptos y sus dientes `planeado` al doctor nuevo.
    Rellena los Ingresos de esa bolsa que se registraron SIN médico
    (especialista_id NULL): su comisión ya estaba calculada, solo le da dueño.
    Un Ingreso que ya tenga otro médico NO se reescribe (al cambiar de A→B, lo
    cobrado bajo A se conserva) y el acumulado por bolsa evita que el doctor
    nuevo reciba comisión retroactiva. No recalcula comisiones.

    Con una sola bolsa `cotizacion_doctor_id` es opcional; con varias es
    obligatorio. Un plan sin bolsas (heredado) solo cambia el doctor del plan.
    """
    cot = _cotizacion_para_pago(tenant_id, cotizacion_id)
    if cot.estatus not in ("aprobada", "liquidada"):
        raise CobranzaError(
            "Solo se puede asignar el médico en un plan ya aprobado"
        )
    if especialista_id is None:
        raise CobranzaError("Selecciona un especialista")
    _validar_especialista(tenant_id, especialista_id)

    bolsas = list(cot.doctores)
    if cotizacion_doctor_id is not None:
        bolsa = next((b for b in bolsas if b.id == cotizacion_doctor_id), None)
        if bolsa is None:
            raise CobranzaNotFound("Doctor del plan no encontrado")
    elif len(bolsas) > 1:
        raise CobranzaError("Elige qué doctor del plan quieres cambiar")
    else:
        bolsa = bolsas[0] if bolsas else None
    unica = len(bolsas) == 1

    anterior_principal = cot.especialista_id
    anterior_id = (
        bolsa.especialista_id if bolsa is not None else anterior_principal
    )
    huerfanos = _ingresos_sin_medico_del_plan(cot, bolsa)
    # Con una sola bolsa, un concepto sin bolsa (heredado) también es suyo.
    conceptos = [] if bolsa is None else [
        c for c in cot.conceptos
        if c.bolsa is bolsa or (unica and c.bolsa is None)
    ]
    dientes = _dientes_planeados(tenant_id, conceptos)
    a_mover = [
        x for x in conceptos + dientes if x.especialista_id != especialista_id
    ]

    if bolsa is None:
        # Plan heredado sin bolsas: los abonos se acreditan al doctor del plan.
        nuevo_principal = especialista_id
    else:
        ids_movidos = {id(c) for c in conceptos}
        conserva = any(
            c.especialista_id == anterior_principal
            for c in cot.conceptos if id(c) not in ids_movidos
        )
        nuevo_principal = anterior_principal if conserva else especialista_id

    # No-op solo si de verdad no hay nada que hacer: mismo médico y ningún
    # Ingreso huérfano. Si el plan ya tiene médico pero arrastra ingresos sin
    # médico (estado heredado de antes del backfill), re-confirmar el mismo
    # médico SÍ debe rellenarlos.
    if (anterior_id == especialista_id and not huerfanos and not a_mover
            and nuevo_principal == anterior_principal):
        return cot

    def _nombre(eid):
        if eid is None:
            return None
        esp = Especialista.query.filter_by(id=eid, tenant_id=tenant_id).first()
        return esp.nombre if esp else None

    try:
        cot.especialista_id = nuevo_principal
        if bolsa is not None:
            bolsa.especialista_id = especialista_id
        for x in conceptos + dientes:
            x.especialista_id = especialista_id
        for ingreso in huerfanos:
            ingreso.especialista_id = especialista_id
        registrar_auditoria(
            tenant_id, user_id, "reasignar_especialista", cot,
            detalle={
                "de": anterior_id,
                "a": especialista_id,
                "de_nombre": _nombre(anterior_id),
                "a_nombre": _nombre(especialista_id),
                "cotizacion_doctor_id": bolsa.id if bolsa is not None else None,
                "conceptos_movidos": sum(
                    1 for c in conceptos if c in a_mover
                ),
                "dientes_movidos": sum(1 for d in dientes if d in a_mover),
                "principal_de": anterior_principal,
                "principal_a": nuevo_principal,
                "ingresos_rellenados": len(huerfanos),
            },
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return cot


def _dientes_planeados(tenant_id, conceptos):
    """Dientes del odontograma aún `planeado` que nacieron de `conceptos`."""
    from app.crm.models import DienteTratamiento

    ids = [c.id for c in conceptos if c.id is not None]
    if not ids:
        return []
    return DienteTratamiento.query.filter(
        DienteTratamiento.tenant_id == tenant_id,
        DienteTratamiento.cotizacion_concepto_id.in_(ids),
        DienteTratamiento.estatus == "planeado",
    ).all()


def _ingresos_sin_medico_del_plan(cot, bolsa=None):
    """Ingresos del plan (de pagos y devoluciones) con especialista_id NULL.

    Con `bolsa`, de los abonos solo cuentan los ingresos de esa bolsa; las
    devoluciones (sin bolsa) se rellenan como siempre. Sin bolsa (plan
    heredado sin bolsas) cuentan todos los ingresos de abono del plan.
    Los pagos históricos no generan Ingreso, así que quedan fuera solos.
    """
    ingresos = []
    if bolsa is not None:
        ingresos.extend(
            i for i in _ingresos_de_bolsa(cot, bolsa)
            if i.especialista_id is None
        )
    else:
        for pago in cot.pagos:
            ingresos.extend(
                i for i in _ingresos_de(pago) if i.especialista_id is None
            )
    for devolucion in cot.devoluciones:
        if (devolucion.ingreso is not None
                and devolucion.ingreso.especialista_id is None):
            ingresos.append(devolucion.ingreso)
    return ingresos


def listar_auditoria(tenant_id, *, accion=None, fecha_desde=None, fecha_hasta=None):
    q = CobranzaAuditoria.query.filter_by(tenant_id=tenant_id)
    if accion:
        q = q.filter(CobranzaAuditoria.accion == accion)
    if fecha_desde:
        q = q.filter(CobranzaAuditoria.created_at >= fecha_desde)
    if fecha_hasta:
        q = q.filter(CobranzaAuditoria.created_at <= fecha_hasta)
    return q.order_by(CobranzaAuditoria.created_at.desc()).all()


# ── Estado de cuenta y tablero ────────────────────────────────────────────────

def _abonos_por_bloque(cot):
    asignaciones = _recalcular_cascada(cot)
    reparto = {}
    for pago, programado, monto in asignaciones:
        acumulado = reparto.setdefault(
            pago.id, {"anticipo": 0.0, "parcialidades": 0.0},
        )
        clave = "anticipo" if programado.numero == 0 else "parcialidades"
        acumulado[clave] += monto

    anticipo, parcialidades = [], []
    for pago in sorted(cot.pagos, key=lambda p: (p.fecha, p.id or 0)):
        acumulado = reparto.get(
            pago.id, {"anticipo": 0.0, "parcialidades": 0.0},
        )
        fila = {
            "fecha": pago.fecha,
            "monto": pago.monto,
            "metodo": pago.metodo_pago.nombre if pago.metodo_pago else None,
            "historico": pago.historico,
        }
        if acumulado["anticipo"] >= acumulado["parcialidades"]:
            anticipo.append(fila)
        else:
            parcialidades.append(fila)
    return anticipo, parcialidades


def datos_estado_cuenta(tenant_id, cotizacion_id):
    from app.cobranza.estado_cuenta import construir_texto

    cot = obtener_cotizacion(tenant_id, cotizacion_id)
    abonos_anticipo, abonos_parcialidades = _abonos_por_bloque(cot)
    pagado = total_pagado(cot)
    pendiente = saldo(cot)
    fecha_inicio = cot.fecha_inicio_tratamiento or cot.fecha
    pagadas = parcialidades_pagadas(cot)
    devoluciones_data = [
        {
            "fecha": d.fecha,
            "monto": d.monto,
            "metodo": d.metodo_pago.nombre if d.metodo_pago else None,
            "motivo": d.motivo,
        }
        for d in sorted(cot.devoluciones, key=lambda d: (d.fecha, d.id or 0))
    ]
    total_devuelto = round(sum(d.monto for d in cot.devoluciones), 2)
    texto = construir_texto(
        paciente=cot.paciente.nombre if cot.paciente else "su paciente",
        fecha_inicio=fecha_inicio,
        total=cot.total,
        anticipo=cot.anticipo,
        frecuencia=cot.frecuencia,
        num_parcialidades=cot.num_parcialidades,
        parcialidades_pagadas=pagadas,
        abonos_anticipo=abonos_anticipo,
        abonos_parcialidades=abonos_parcialidades,
        pagado=pagado,
        saldo=pendiente,
        devoluciones=devoluciones_data,
    )
    return {
        "texto": texto,
        "folio": cot.folio,
        "paciente": cot.paciente.nombre if cot.paciente else "",
        "fecha_inicio": fecha_inicio,
        "total": cot.total,
        "anticipo": cot.anticipo,
        "pagado": pagado,
        "saldo": pendiente,
        "frecuencia": cot.frecuencia,
        "num_parcialidades": cot.num_parcialidades,
        "parcialidades_pagadas": pagadas,
        "abonos_anticipo": abonos_anticipo,
        "abonos_parcialidades": abonos_parcialidades,
        "devoluciones": devoluciones_data,
        "devuelto": total_devuelto,
    }


def ultima_fecha_pago(cot):
    return max((p.fecha for p in cot.pagos), default=None)


def sin_pagos_recientes(cot, hoy=None):
    from app.cobranza.calculo import DIAS_ALERTA_SIN_PAGO, dias_sin_pago

    if cot.estatus != "aprobada" or saldo(cot) <= TOLERANCIA:
        return False
    referencia = (
        ultima_fecha_pago(cot)
        or cot.fecha_inicio_tratamiento
        or cot.fecha
    )
    dias = dias_sin_pago(referencia, hoy or _hoy())
    return dias is not None and dias > DIAS_ALERTA_SIN_PAGO


def resumen_cobranza(tenant_id):
    hoy = _hoy()
    activas = Cotizacion.query.filter_by(
        tenant_id=tenant_id, estatus="aprobada",
    ).all()
    por_cobrar = 0.0
    alertadas = 0
    saldo_alertado = 0.0
    for cot in activas:
        pendiente = saldo(cot)
        por_cobrar += pendiente
        if sin_pagos_recientes(cot, hoy=hoy):
            alertadas += 1
            saldo_alertado += pendiente

    inicio_mes = hoy.replace(day=1)
    cobrado_mes = round(sum(
        pago.monto
        for pago in Pago.query.filter(
            Pago.tenant_id == tenant_id,
            Pago.fecha >= inicio_mes,
            Pago.fecha <= hoy,
            Pago.historico.is_(False),
        ).all()
    ), 2)
    return {
        "por_cobrar": round(por_cobrar, 2),
        "sin_pagos_recientes": alertadas,
        "saldo_sin_pagos_recientes": round(saldo_alertado, 2),
        "cobrado_mes": cobrado_mes,
        "planes_activos": len(activas),
    }

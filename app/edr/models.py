from datetime import datetime, timezone
from app.extensions import db


class Ingreso(db.Model):
    """Cada tratamiento realizado / ingreso registrado."""
    __tablename__ = "ingresos"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False)
    fecha = db.Column(db.Date, nullable=False)
    tratamiento_id = db.Column(
        db.Integer, db.ForeignKey("tratamientos.id"), nullable=True
    )
    nombre_tratamiento = db.Column(db.String(200))
    paciente = db.Column(db.String(200))
    # FK opcional al CRM. El string `paciente` se llena SIEMPRE (snapshot):
    # el EDR nunca depende del módulo CRM.
    paciente_id = db.Column(db.Integer, db.ForeignKey("pacientes.id"), nullable=True)
    especialista_id = db.Column(
        db.Integer, db.ForeignKey("especialistas.id"), nullable=True
    )
    metodo_pago_id = db.Column(
        db.Integer, db.ForeignKey("metodos_pago.id"), nullable=True
    )
    monto = db.Column(db.Float, nullable=False)
    comision_bancaria = db.Column(db.Float, default=0)
    comision_doctor = db.Column(db.Float, default=0)
    descuento_pct = db.Column(db.Float, default=0.0)
    # Canje del cupón en ESTA línea. `descuento_pct` sigue siendo el porcentaje
    # de la visita entera: son los dos lados del selector y nunca conviven.
    cupon_id = db.Column(db.Integer, db.ForeignKey("cupones.id"), nullable=True)
    descuento_monto = db.Column(db.Float, nullable=False, default=0,
                                server_default="0")
    factura = db.Column(db.Boolean, default=False)
    tipo_servicio = db.Column(db.String(20), default="clinico")  # snapshot: clinico | estetico
    ticket_id = db.Column(db.Integer, db.ForeignKey("tickets.id"), nullable=True)
    sucursal_id = db.Column(db.Integer, db.ForeignKey("sucursales.id"), nullable=True)
    estrategia_id = db.Column(
        db.Integer, db.ForeignKey("estrategias_marketing.id"), nullable=True
    )
    comentarios = db.Column(db.Text)
    # Une los ingresos capturados juntos como una sola visita del paciente.
    # NULL = ingreso suelto: es TODO el histórico y también la visita de un
    # solo tratamiento, que así no necesita caso especial en ninguna lectura.
    # Es un token opaco, no un folio: no se le muestra a nadie.
    visita_uid = db.Column(db.String(32), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    tratamiento = db.relationship("Tratamiento", backref="ingresos")
    especialista = db.relationship("Especialista", backref="ingresos")
    metodo_pago = db.relationship("MetodoPago", backref="ingresos")
    estrategia = db.relationship("EstrategiaMarketing", backref="ingresos")
    cupon = db.relationship("Cupon")
    # Abono del plan de pagos que originó este ingreso (vía tabla puente).
    cobranza_pago = db.relationship(
        "Pago", secondary="cobranza_pago_ingresos", viewonly=True,
        uselist=False,
    )

    # Toda consulta del dashboard/EDR filtra por (tenant_id, fecha-en-un-mes).
    __table_args__ = (
        db.Index("ix_ingresos_tenant_fecha", "tenant_id", "fecha"),
        db.Index("ix_ingresos_tenant_visita", "tenant_id", "visita_uid"),
    )


class GastoOperativo(db.Model):
    __tablename__ = "gastos_operativos"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False)
    fecha = db.Column(db.Date, nullable=False)
    concepto_id = db.Column(
        db.Integer, db.ForeignKey("gastos_conceptos.id"), nullable=True
    )
    concepto_nombre = db.Column(db.String(200))
    tipo = db.Column(db.String(20), default="fijo")  # fijo / variable
    monto = db.Column(db.Float, nullable=False)
    metodo_pago_id = db.Column(
        db.Integer, db.ForeignKey("metodos_pago.id"), nullable=True
    )
    sucursal_id = db.Column(db.Integer, db.ForeignKey("sucursales.id"), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    # True solo cuando el dinero salió del cajón de recepción. Se deriva del
    # tipo del método (efectivo ⇒ True), nunca lo teclea el usuario; el admin
    # puede desmarcarlo para un pago en efectivo que NO salió de ese cajón.
    sale_de_caja = db.Column(db.Boolean, nullable=False, default=False,
                             server_default=db.text("0"))
    # De qué gasto recurrente salió este gasto. NULL = capturado a mano (todo
    # el histórico) o su recurrente ya se borró. Solo lo usa la UI para la
    # etiqueta "Recurrente"; ningún reporte lo necesita.
    recurrente_id = db.Column(
        db.Integer,
        db.ForeignKey("gastos_recurrentes.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    concepto = db.relationship("GastoConcepto", backref="gastos")
    metodo_pago = db.relationship("MetodoPago")

    __table_args__ = (
        db.Index("ix_gastos_operativos_tenant_fecha", "tenant_id", "fecha"),
    )


class GastoRecurrente(db.Model):
    """Plantilla de un gasto que se repite cada mes (renta, internet...).

    app/edr/recurrentes.py la convierte en un GastoOperativo real el día que
    toca. `ultima_fecha_generada` es la marca de hasta dónde ya se generó: por
    eso un gasto generado que el admin borra no vuelve a aparecer.
    """
    __tablename__ = "gastos_recurrentes"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False)
    concepto_id = db.Column(
        db.Integer, db.ForeignKey("gastos_conceptos.id"), nullable=False
    )
    concepto_nombre = db.Column(db.String(200))
    tipo = db.Column(db.String(20), default="fijo")  # fijo / variable
    monto = db.Column(db.Float, nullable=False)
    metodo_pago_id = db.Column(
        db.Integer, db.ForeignKey("metodos_pago.id"), nullable=False
    )
    sucursal_id = db.Column(db.Integer, db.ForeignKey("sucursales.id"), nullable=True)
    # Fecha del primer cargo. Su día es el día de cada mes.
    fecha_inicio = db.Column(db.Date, nullable=False)
    ultima_fecha_generada = db.Column(db.Date, nullable=True)
    activo = db.Column(db.Boolean, nullable=False, default=True,
                       server_default=db.text("1"))
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    concepto = db.relationship("GastoConcepto")
    metodo_pago = db.relationship("MetodoPago")
    sucursal = db.relationship("Sucursal")

    __table_args__ = (
        db.Index("ix_gastos_recurrentes_tenant_activo", "tenant_id", "activo"),
    )


class PagoDoctor(db.Model):
    __tablename__ = "pagos_doctores"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False)
    fecha = db.Column(db.Date, nullable=False)
    especialista_id = db.Column(
        db.Integer, db.ForeignKey("especialistas.id"), nullable=True
    )
    concepto = db.Column(db.String(200))
    tipo = db.Column(db.String(20), default="variable")  # fijo / variable
    monto = db.Column(db.Float, nullable=False)
    # Saldo negativo del doctor aplicado en este pago (por reversiones de
    # comisión ya pagadas). El `monto` de arriba ya es el neto (comisiones − esto).
    descuento_saldo = db.Column(db.Float, nullable=False, default=0)
    # Mismo significado que en GastoOperativo: True solo cuando el efectivo
    # salió del cajón de recepción (pago registrado desde /corte-caja). El
    # corte de caja resta estos pagos del efectivo esperado; los demás pagos
    # (transferencias que hace el admin) no tocan ningún cajón.
    sale_de_caja = db.Column(db.Boolean, nullable=False, default=False,
                             server_default=db.text("0"))
    # La caja que entregó el dinero y quién lo registró. Nulos en los pagos
    # del admin desde /pagos-doctores.
    sucursal_id = db.Column(db.Integer, db.ForeignKey("sucursales.id"), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    especialista = db.relationship("Especialista", backref="pagos")
    sucursal = db.relationship("Sucursal")
    autor = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.Index("ix_pagos_doctores_tenant_fecha", "tenant_id", "fecha"),
        # resumen_dia e historico filtran por (tenant, fecha, sale_de_caja).
        db.Index("ix_pagos_doctores_tenant_fecha_caja",
                 "tenant_id", "fecha", "sale_de_caja"),
    )


class PagoComisionIngreso(db.Model):
    """Liga un PagoDoctor (tipo comisión) con los ingresos cuya comisión liquida.

    Permite el seguimiento por-comisión: un ingreso se considera liquidado si
    tiene al menos una fila aquí. La comisión pendiente = ingresos con
    comision_doctor > 0 sin fila en esta tabla. El pago entra como gasto en la
    fecha del PagoDoctor (base de caja), no en la fecha del ingreso.
    """
    __tablename__ = "pago_comision_ingreso"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False)
    # NULL = liquidación histórica (marcada como pagada en la migración inicial,
    # sin un PagoDoctor asociado). Los pagos nuevos sí llevan pago_id.
    pago_id = db.Column(
        db.Integer, db.ForeignKey("pagos_doctores.id"), nullable=True
    )
    ingreso_id = db.Column(
        db.Integer, db.ForeignKey("ingresos.id"), nullable=False
    )
    # Comisión liquidada de ese ingreso (= Ingreso.comision_doctor al pagar).
    monto = db.Column(db.Float, nullable=False)
    # Por qué se saldó sin un PagoDoctor. La llena el admin al marcar una
    # comisión pendiente como saldada a mano (típicamente porque ya la pagó
    # por fuera con un monto negociado). NULL en las liquidaciones normales y
    # en las históricas de la migración inicial.
    nota = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    pago = db.relationship("PagoDoctor", backref="comisiones_liquidadas")
    ingreso = db.relationship("Ingreso", backref="comision_liquidacion")

    # _ingresos_liquidados_ids carga todas las filas del tenant; índice cubridor.
    __table_args__ = (
        db.Index("ix_pago_comision_ingreso_tenant", "tenant_id", "ingreso_id"),
    )

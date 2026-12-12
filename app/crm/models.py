from datetime import datetime, timezone
from app.extensions import db

ESTATUS_CRM = ("prospecto", "activo", "alta", "baja")
SEGUIMIENTO_TIPOS = ("llamada", "whatsapp", "email", "sms", "otro")
# Para qué es el contacto y cómo terminó: medir qué recupera pacientes.
SEGUIMIENTO_MOTIVOS = (
    "recall", "reactivacion", "post_tratamiento", "cotizacion",
    "primera_cita", "cumpleanos", "otro",
)
SEGUIMIENTO_RESULTADOS = (
    "agendo", "no_contesto", "reagendar", "no_interesado",
    "numero_equivocado", "otro",
)
CANALES_CONTACTO = ("llamada", "whatsapp", "email", "sms")
HORARIOS_CONTACTO = ("manana", "tarde", "noche")
PRIORIDADES = ("alta", "media", "baja")
GENEROS = ("femenino", "masculino", "otro")
# Por qué se pierde un paciente: alimenta el reporte de marketing.
MOTIVOS_BAJA = (
    "precio", "otra_clinica", "insatisfecho", "se_mudo", "sin_respuesta",
    "termino_tratamiento", "otro",
)


class Paciente(db.Model):
    __tablename__ = "pacientes"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    nombre = db.Column(db.String(200), nullable=False)
    telefono = db.Column(db.String(30))
    whatsapp = db.Column(db.String(30))
    email = db.Column(db.String(255))
    fecha_nacimiento = db.Column(db.Date, nullable=True)
    estatus_crm = db.Column(db.String(20), nullable=False, default="prospecto")
    especialista_id = db.Column(db.Integer, db.ForeignKey("especialistas.id"), nullable=True)
    es_problematico = db.Column(db.Boolean, nullable=False, default=False)
    notas_generales = db.Column(db.Text)
    # Número de expediente: código completo ("A000245" / "0000245") y su parte numérica.
    expediente = db.Column(db.String(10), nullable=True)
    expediente_numero = db.Column(db.Integer, nullable=True)

    # ── Perfil y preferencias de contacto ──
    genero = db.Column(db.String(10), nullable=True)
    colonia = db.Column(db.String(120), nullable=True)
    canal_preferido = db.Column(db.String(20), nullable=True)
    horario_preferido = db.Column(db.String(20), nullable=True)
    # Consentimiento para mensajes promocionales (LFPDPPP). NULL = no se ha preguntado.
    acepta_marketing = db.Column(db.Boolean, nullable=True)

    # ── Seguimiento y retorno ──
    motivo_consulta = db.Column(db.String(300), nullable=True)  # tratamiento de interés
    prioridad = db.Column(db.String(10), nullable=True)
    # Recall: cada cuántos meses debe volver (p. ej. limpieza cada 6). El próximo
    # recall se calcula de la última visita; proximo_recall es una fecha manual
    # que manda solo mientras sea posterior a la última visita.
    intervalo_recall_meses = db.Column(db.Integer, nullable=True)
    proximo_recall = db.Column(db.Date, nullable=True)
    motivo_baja = db.Column(db.String(30), nullable=True)

    # ── Origen (marketing) ──
    estrategia_id = db.Column(
        db.Integer, db.ForeignKey("estrategias_marketing.id", ondelete="SET NULL",
                      name="fk_pacientes_estrategia_id"),
        nullable=True, index=True,
    )
    origen_detalle = db.Column(db.String(200), nullable=True)
    referido_por_id = db.Column(
        db.Integer, db.ForeignKey("pacientes.id", ondelete="SET NULL",
                      name="fk_pacientes_referido_por_id"),
        nullable=True,
    )
    fecha_primer_contacto = db.Column(db.Date, nullable=True)

    eliminado = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    especialista = db.relationship("Especialista", backref="pacientes")
    estrategia = db.relationship("EstrategiaMarketing")
    referido_por = db.relationship("Paciente", remote_side=[id])

    __table_args__ = (
        db.Index("ix_pacientes_tenant_estatus", "tenant_id", "estatus_crm"),
        db.UniqueConstraint("tenant_id", "expediente", name="uq_pacientes_tenant_expediente"),
    )


class PacienteVisita(db.Model):
    __tablename__ = "pacientes_visitas"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    paciente_id = db.Column(db.Integer, db.ForeignKey("pacientes.id"), nullable=False)
    fecha = db.Column(db.Date, nullable=False)
    motivo = db.Column(db.String(300))
    # Visita creada automáticamente desde el EDR: una visita por GRUPO de
    # ingresos (visita_uid), anclada a uno solo de sus renglones — el ancla.
    # Los demás hermanos del grupo no tienen fila propia en esta tabla.
    ingreso_id = db.Column(db.Integer, db.ForeignKey("ingresos.id"), nullable=True, unique=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    paciente = db.relationship(
        "Paciente", backref=db.backref("visitas", lazy="dynamic", cascade="all, delete-orphan")
    )

    __table_args__ = (
        db.Index("ix_visitas_tenant_paciente_fecha", "tenant_id", "paciente_id", "fecha"),
    )


class PacienteSeguimiento(db.Model):
    __tablename__ = "pacientes_seguimientos"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    paciente_id = db.Column(db.Integer, db.ForeignKey("pacientes.id"), nullable=False)
    tipo = db.Column(db.String(20), nullable=False, default="llamada")  # llamada | whatsapp | otro
    fecha_programada = db.Column(db.Date, nullable=False)
    notas = db.Column(db.Text)
    motivo = db.Column(db.String(30), nullable=True)
    resultado = db.Column(db.String(30), nullable=True)
    completado = db.Column(db.Boolean, nullable=False, default=False)
    fecha_completado = db.Column(db.Date, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    paciente = db.relationship(
        "Paciente", backref=db.backref("seguimientos", lazy="dynamic", cascade="all, delete-orphan")
    )


class PacienteEvento(db.Model):
    __tablename__ = "pacientes_eventos"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    paciente_id = db.Column(db.Integer, db.ForeignKey("pacientes.id"), nullable=False)
    tipo = db.Column(db.String(20), nullable=False)  # cambio_estatus | nota | expediente
    detalle = db.Column(db.Text)
    usuario_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    paciente = db.relationship(
        "Paciente", backref=db.backref("eventos", lazy="dynamic", cascade="all, delete-orphan")
    )


class CrmConfig(db.Model):
    __tablename__ = "crm_config"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, unique=True)
    meses_inactividad = db.Column(db.Integer, nullable=False, default=4)
    # Numeración de expedientes: None (sin configurar) | "letra" | "numerico".
    expediente_formato = db.Column(db.String(10), nullable=True)
    expediente_letras = db.Column(db.String(60), nullable=True)  # CSV: "A,B"
    expediente_siguiente = db.Column(
        db.Integer, nullable=False, default=100, server_default="100",
    )


class MarketingInversion(db.Model):
    """Lo que la clínica invirtió en una estrategia de marketing en un mes.

    Sirve para el costo por paciente nuevo y el ROI por estrategia. `mes` es
    siempre el día 1 del mes.
    """
    __tablename__ = "marketing_inversiones"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    estrategia_id = db.Column(
        db.Integer, db.ForeignKey("estrategias_marketing.id", ondelete="CASCADE"),
        nullable=False,
    )
    mes = db.Column(db.Date, nullable=False)
    monto = db.Column(db.Float, nullable=False, default=0)
    notas = db.Column(db.String(300), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    estrategia = db.relationship("EstrategiaMarketing")

    __table_args__ = (
        db.UniqueConstraint("tenant_id", "estrategia_id", "mes",
                            name="uq_marketing_inversion_mes"),
    )


class DienteEstado(db.Model):
    """Estado de un diente que se aparta de lo esperado por la edad.

    Sin fila = estado por defecto (ver app/crm/odontograma.estado_por_defecto).
    """
    __tablename__ = "dientes_estado"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    paciente_id = db.Column(db.Integer, db.ForeignKey("pacientes.id"), nullable=False)
    numero = db.Column(db.Integer, nullable=False)  # FDI
    estado = db.Column(db.String(20), nullable=False)
    fecha = db.Column(db.Date, nullable=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        db.UniqueConstraint("paciente_id", "numero", name="uq_dientes_estado_paciente_numero"),
    )


class DienteTratamiento(db.Model):
    """Una unidad de tratamiento puesta en un diente.

    El origen es un concepto de cotización (nace planeado) o un ingreso directo
    (nace realizado). Descripción, tratamiento y especialista son snapshot para
    que el historial sobreviva si el origen se borra (FK SET NULL +
    origen_eliminado).
    """
    __tablename__ = "dientes_tratamientos"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id"), nullable=False, index=True)
    paciente_id = db.Column(db.Integer, db.ForeignKey("pacientes.id"), nullable=False)
    numero = db.Column(db.Integer, nullable=False)  # FDI
    caras = db.Column(db.String(20), nullable=True)  # "O,D"; NULL = diente completo
    estatus = db.Column(db.String(20), nullable=False)  # planeado | realizado
    fecha_realizado = db.Column(db.Date, nullable=True)
    especialista_id = db.Column(db.Integer, db.ForeignKey("especialistas.id"), nullable=True)
    tratamiento_id = db.Column(db.Integer, db.ForeignKey("tratamientos.id"), nullable=True)
    descripcion = db.Column(db.String(300), nullable=False)
    cotizacion_concepto_id = db.Column(
        db.Integer, db.ForeignKey("cotizacion_conceptos.id", ondelete="SET NULL"),
        nullable=True,
    )
    ingreso_id = db.Column(
        db.Integer, db.ForeignKey("ingresos.id", ondelete="SET NULL"), nullable=True,
    )
    origen_eliminado = db.Column(db.Boolean, nullable=False, default=False)
    usuario_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    concepto = db.relationship("CotizacionConcepto")
    ingreso = db.relationship("Ingreso")
    especialista = db.relationship("Especialista")

    __table_args__ = (
        # La misma línea de origen no puede caer dos veces en el mismo diente.
        # En MySQL los NULL no colisionan, así que las filas huérfanas no estorban.
        db.UniqueConstraint("cotizacion_concepto_id", "numero",
                            name="uq_dientes_trat_concepto_numero"),
        db.UniqueConstraint("ingreso_id", "numero", name="uq_dientes_trat_ingreso_numero"),
        db.Index("ix_dientes_trat_tenant_paciente", "tenant_id", "paciente_id"),
    )
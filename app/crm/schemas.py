from marshmallow import Schema, fields, validate, EXCLUDE
from app.crm.models import (
    ESTATUS_CRM, SEGUIMIENTO_TIPOS, SEGUIMIENTO_MOTIVOS, SEGUIMIENTO_RESULTADOS,
    CANALES_CONTACTO, HORARIOS_CONTACTO, PRIORIDADES, GENEROS, MOTIVOS_BAJA,
)


def _opcion(valores):
    """Campo de catálogo opcional: None o uno de `valores`."""
    return fields.Str(allow_none=True, validate=validate.OneOf(valores))


class PacienteSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    id = fields.Int(dump_only=True)
    nombre = fields.Str(required=True, validate=validate.Length(min=1, max=200))
    telefono = fields.Str(allow_none=True, validate=validate.Length(max=30))
    whatsapp = fields.Str(allow_none=True, validate=validate.Length(max=30))
    email = fields.Str(allow_none=True, validate=validate.Length(max=255))
    fecha_nacimiento = fields.Date(allow_none=True)
    estatus_crm = fields.Str(validate=validate.OneOf(ESTATUS_CRM))
    especialista_id = fields.Int(allow_none=True)
    es_problematico = fields.Bool()
    notas_generales = fields.Str(allow_none=True)
    # Perfil y preferencias de contacto
    genero = _opcion(GENEROS)
    colonia = fields.Str(allow_none=True, validate=validate.Length(max=120))
    canal_preferido = _opcion(CANALES_CONTACTO)
    horario_preferido = _opcion(HORARIOS_CONTACTO)
    acepta_marketing = fields.Bool(allow_none=True)
    # Seguimiento y retorno
    motivo_consulta = fields.Str(allow_none=True, validate=validate.Length(max=300))
    prioridad = _opcion(PRIORIDADES)
    intervalo_recall_meses = fields.Int(allow_none=True, validate=validate.Range(min=1, max=36))
    proximo_recall = fields.Date(allow_none=True)
    motivo_baja = _opcion(MOTIVOS_BAJA)
    # Origen (marketing)
    estrategia_id = fields.Int(allow_none=True)
    origen_detalle = fields.Str(allow_none=True, validate=validate.Length(max=200))
    referido_por_id = fields.Int(allow_none=True)
    fecha_primer_contacto = fields.Date(allow_none=True)
    # Expediente: se lee ya formateado; para asignarlo/cambiarlo se envía
    # expediente_cambio = {"modo": "auto"|"manual"|"quitar", "letra"?, "valor"?}
    expediente = fields.Str(dump_only=True)
    expediente_cambio = fields.Dict(load_only=True, allow_none=True)
    # Enriquecidos (solo lectura)
    especialista_nombre = fields.Str(dump_only=True)
    estrategia_nombre = fields.Str(dump_only=True)
    referido_por_nombre = fields.Str(dump_only=True)
    recall = fields.Date(dump_only=True)
    recall_vencido = fields.Bool(dump_only=True)
    ultima_visita = fields.Date(dump_only=True)
    siguiente_seguimiento = fields.Date(dump_only=True)
    inactivo = fields.Bool(dump_only=True)
    created_at = fields.DateTime(dump_only=True)


class VisitaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    id = fields.Int(dump_only=True)
    fecha = fields.Date(required=True)
    motivo = fields.Str(allow_none=True, validate=validate.Length(max=300))
    ingreso_id = fields.Int(dump_only=True)


class SeguimientoSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    id = fields.Int(dump_only=True)
    tipo = fields.Str(load_default="llamada", validate=validate.OneOf(SEGUIMIENTO_TIPOS))
    motivo = _opcion(SEGUIMIENTO_MOTIVOS)
    fecha_programada = fields.Date(required=True)
    notas = fields.Str(allow_none=True)
    resultado = fields.Str(dump_only=True)
    completado = fields.Bool(dump_only=True)
    fecha_completado = fields.Date(dump_only=True)


class CompletarSeguimientoSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    resultado = _opcion(SEGUIMIENTO_RESULTADOS)
    notas = fields.Str(allow_none=True)


class InversionSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    estrategia_id = fields.Int(required=True)
    mes = fields.Str(required=True, validate=validate.Regexp(r"^\d{4}-\d{2}$"))
    monto = fields.Float(required=True, validate=validate.Range(min=0))
    notas = fields.Str(allow_none=True, validate=validate.Length(max=300))


class NotaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    texto = fields.Str(required=True, validate=validate.Length(min=1))


class CrmConfigSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    meses_inactividad = fields.Int(
        required=True, validate=validate.Range(min=1, max=60)
    )


class DienteAsignarSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    numero = fields.Int(required=True)
    caras = fields.List(fields.Str(), load_default=None, allow_none=True)


class AsignarSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    origen_tipo = fields.Str(required=True, validate=validate.OneOf(("concepto", "ingreso")))
    origen_id = fields.Int(required=True)
    dientes = fields.List(fields.Nested(DienteAsignarSchema), required=True,
                          validate=validate.Length(min=1))


class RealizarSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    fecha = fields.Date(load_default=None, allow_none=True)


class CorregirAsignacionSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    numero = fields.Int()
    caras = fields.List(fields.Str(), allow_none=True)
    fecha_realizado = fields.Date(allow_none=True)


class EstadoDienteSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    estado = fields.Str(required=True)
    fecha = fields.Date(load_default=None, allow_none=True)

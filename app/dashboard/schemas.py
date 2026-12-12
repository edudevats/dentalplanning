"""Validación del payload con el que el navegador pide el PDF de un reporte.

El navegador manda lo que se ve en pantalla (textos ya formateados e imágenes
PNG de las gráficas). Aquí se cierra todo lo que luego entra a la plantilla:
tipos de bloque, largos, cantidades y el formato real de las imágenes.
"""
import base64
import binascii
import struct

from marshmallow import Schema, ValidationError, fields, validate, validates_schema, EXCLUDE

TONOS = ("normal", "negativo", "positivo", "muted", "total")
ORIENTACIONES = ("portrait", "landscape")
ALINEACIONES = ("left", "right", "center")

MAX_TEXTO = 200
MAX_BLOQUES = 40
MAX_GRAFICAS = 8
MAX_FILAS = 200
MAX_COLUMNAS = 20
MAX_ITEMS_STATS = 12
MAX_IMAGEN_BYTES = 3 * 1024 * 1024
MAX_IMAGEN_LADO = 4000  # px, ancho y alto máximos de una gráfica
MAX_FILAS_TOTAL = 400  # filas/items sumados de todos los bloques

PREFIJO_PNG = "data:image/png;base64,"
FIRMA_PNG = b"\x89PNG\r\n\x1a\n"


def _texto():
    """Texto corto obligatorio (1 a 200 caracteres)."""
    return fields.Str(required=True, validate=validate.Length(min=1, max=MAX_TEXTO))


def _texto_opcional():
    """Texto corto opcional: admite null y vacío."""
    return fields.Str(
        load_default=None, allow_none=True, validate=validate.Length(max=MAX_TEXTO)
    )


def _tono():
    return fields.Str(load_default="normal", validate=validate.OneOf(TONOS))


def validar_imagen_png(valor):
    """Acepta solo `data:image/png;base64,...` con firma PNG y <= 3 MB."""
    if not valor.startswith(PREFIJO_PNG):
        raise ValidationError("La imagen debe ser un PNG en base64 (data:image/png).")
    b64 = valor[len(PREFIJO_PNG):]
    # Descarte barato antes de decodificar: 4 caracteres base64 = 3 bytes.
    if len(b64) * 3 // 4 > MAX_IMAGEN_BYTES + 3:
        raise ValidationError("La imagen supera el tamaño máximo de 3 MB.")
    try:
        datos = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValidationError("La imagen no es base64 válido.")
    if not datos.startswith(FIRMA_PNG):
        raise ValidationError("La imagen no es un PNG válido.")
    if len(datos) > MAX_IMAGEN_BYTES:
        raise ValidationError("La imagen supera el tamaño máximo de 3 MB.")
    # Cabecera IHDR: ancho y alto (uint32 big-endian) en los bytes 16..24.
    if len(datos) < 24 or datos[12:16] != b"IHDR":
        raise ValidationError("La imagen no es un PNG válido.")
    ancho, alto = struct.unpack(">II", datos[16:24])
    if ancho > MAX_IMAGEN_LADO or alto > MAX_IMAGEN_LADO:
        raise ValidationError(
            f"La imagen supera las dimensiones máximas ({MAX_IMAGEN_LADO} px por lado)."
        )


class _ItemStatsSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    label = _texto()
    valor = _texto()
    sub = _texto_opcional()
    tono = _tono()


class _FilaListaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    label = _texto()
    valor = fields.Str(required=True, validate=validate.Length(max=MAX_TEXTO))
    tono = _tono()


class _ColumnaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    label = fields.Str(required=True, validate=validate.Length(max=MAX_TEXTO))
    align = fields.Str(load_default="left", validate=validate.OneOf(ALINEACIONES))


class _FilaTablaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    celdas = fields.List(
        fields.Str(validate=validate.Length(max=MAX_TEXTO)),
        required=True,
        validate=validate.Length(max=MAX_COLUMNAS),
    )
    tono = _tono()


class _BloqueStatsSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    tipo = fields.Str(required=True)
    items = fields.List(
        fields.Nested(_ItemStatsSchema),
        required=True,
        validate=validate.Length(min=1, max=MAX_ITEMS_STATS),
    )


class _BloqueListaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    tipo = fields.Str(required=True)
    titulo = _texto()
    subtitulo = _texto_opcional()
    filas = fields.List(
        fields.Nested(_FilaListaSchema),
        required=True,
        validate=validate.Length(max=MAX_FILAS),
    )


class _BloqueTablaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    tipo = fields.Str(required=True)
    titulo = _texto()
    subtitulo = _texto_opcional()
    columnas = fields.List(
        fields.Nested(_ColumnaSchema),
        required=True,
        validate=validate.Length(min=1, max=MAX_COLUMNAS),
    )
    filas = fields.List(
        fields.Nested(_FilaTablaSchema),
        required=True,
        validate=validate.Length(max=MAX_FILAS),
    )


class _BloqueGraficaSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    tipo = fields.Str(required=True)
    titulo = _texto()
    imagen = fields.Str(required=True, validate=validar_imagen_png)


_BLOQUES = {
    "stats": _BloqueStatsSchema,
    "lista": _BloqueListaSchema,
    "tabla": _BloqueTablaSchema,
    "grafica": _BloqueGraficaSchema,
}


class _BloqueField(fields.Field):
    """Un bloque del reporte, validado con el schema que corresponde a su `tipo`."""

    def _deserialize(self, value, attr, data, **kwargs):
        if not isinstance(value, dict):
            raise ValidationError("Cada bloque debe ser un objeto.")
        tipo = value.get("tipo")
        # Un `tipo` no hashable (lista, dict) no puede buscarse en el diccionario.
        schema = _BLOQUES.get(tipo) if isinstance(tipo, str) else None
        if schema is None:
            raise ValidationError(
                "Tipo de bloque no permitido. Usa: " + ", ".join(_BLOQUES) + "."
            )
        return schema().load(value)


class ReportePdfSchema(Schema):
    """Payload completo de `POST /api/v1/reportes/pdf`.

    Las claves desconocidas se ignoran (EXCLUDE): el resultado solo contiene
    campos declarados aquí, así que nada extra llega a la plantilla, y un
    cambio menor del frontend no rompe la descarga.
    """

    class Meta:
        unknown = EXCLUDE

    titulo = fields.Str(required=True, validate=validate.Length(min=1, max=80))
    periodo = fields.Str(load_default="", validate=validate.Length(max=120))
    orientacion = fields.Str(load_default="portrait", validate=validate.OneOf(ORIENTACIONES))
    bloques = fields.List(
        _BloqueField(),
        required=True,
        validate=validate.Length(
            max=MAX_BLOQUES,
            error=f"Un reporte admite como máximo {MAX_BLOQUES} bloques.",
        ),
    )

    @validates_schema
    def _limitar_graficas(self, data, **kwargs):
        graficas = sum(1 for b in data.get("bloques", []) if b.get("tipo") == "grafica")
        if graficas > MAX_GRAFICAS:
            raise ValidationError(
                f"Un reporte admite como máximo {MAX_GRAFICAS} gráficas.", "bloques"
            )

    @validates_schema
    def _limitar_filas_totales(self, data, **kwargs):
        """Tope global de filas: acota el costo de render del PDF."""
        total = 0
        for b in data.get("bloques", []):
            if b.get("tipo") in ("lista", "tabla"):
                total += len(b.get("filas", []))
            elif b.get("tipo") == "stats":
                total += len(b.get("items", []))
        if total > MAX_FILAS_TOTAL:
            raise ValidationError(
                f"Un reporte admite como máximo {MAX_FILAS_TOTAL} filas en total.",
                "bloques",
            )

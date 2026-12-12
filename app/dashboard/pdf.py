"""Generación del PDF de reportes a partir del payload validado."""
from flask import render_template

from app.cobranza.pdf import _sanitizar, contexto_clinica_tenant
from app.facturacion.timezone_helper import now_mexico

MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


def _fecha_larga(dt):
    """'24 de noviembre de 2026, 20:59' sin depender del locale del sistema."""
    return f"{dt.day} de {MESES[dt.month - 1]} de {dt.year}, {dt:%H:%M}"


def nombre_archivo_reporte(titulo, periodo):
    """Nombre ASCII del archivo: 'Titulo-Periodo.pdf'."""
    partes = [p for p in (_sanitizar(titulo), _sanitizar(periodo)) if p]
    return "-".join(partes or ["Reporte"]) + ".pdf"


def render_html_reporte(datos, tenant_id):
    """Renderiza el dict validado (ReportePdfSchema) a HTML listo para imprimir."""
    return render_template(
        "reportes/_pdf_reporte.html",
        **contexto_clinica_tenant(tenant_id),
        datos=datos,
        generado=_fecha_larga(now_mexico()),
    )


def _url_fetcher_solo_data(url):
    """Solo permite recursos `data:`; evita que el HTML haga peticiones (SSRF)."""
    if not url.startswith("data:"):
        raise ValueError("Solo se permiten recursos data: en el PDF.")
    import weasyprint
    return weasyprint.default_url_fetcher(url)


def _fetcher_solo_data(weasyprint):
    """Fetcher que solo admite `data:`, compatible con weasyprint nuevo y viejo.

    Las versiones recientes traen `URLFetcher` (con `allowed_protocols`); las
    anteriores usan una función como `url_fetcher`.
    """
    if hasattr(weasyprint, "URLFetcher"):
        return weasyprint.URLFetcher(allowed_protocols={"data"})
    return _url_fetcher_solo_data


def _html_a_pdf(html):
    """Único punto que importa weasyprint."""
    import weasyprint
    return weasyprint.HTML(
        string=html, url_fetcher=_fetcher_solo_data(weasyprint)
    ).write_pdf()


def pdf_reporte(datos, tenant_id):
    return _html_a_pdf(render_html_reporte(datos, tenant_id))

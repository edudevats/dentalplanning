"""dientes y doctor por concepto

Piezas dentales por concepto (`tratamientos.por_pieza`), doctor por concepto
(`cotizacion_conceptos.especialista_id`), bolsas por doctor
(`cotizacion_doctores`) y tabla puente abono -> ingresos
(`cobranza_pago_ingresos`, un abono puede generar un Ingreso por doctor).

El backfill deja los planes ya aprobados con UNA bolsa (el doctor de la
cotización) y los abonos existentes ligados a ella, así el comportamiento
actual no cambia. `cobranza_pagos.ingreso_id` queda como columna deprecada,
pero el backfill NO la borra y el código nuevo la sigue escribiendo para los
abonos de un solo ingreso: un rollback de código conserva el vínculo
abono -> ingreso. `downgrade()` la reconstruye desde la tabla puente y se
niega a correr si algún abono tiene varios ingresos (no cabe en el esquema
viejo).

Revision ID: c7d1e9a4b2f6
Revises: b8d2f4a61c37
"""
import sqlalchemy as sa
from alembic import op

revision = "c7d1e9a4b2f6"
down_revision = "b8d2f4a61c37"
branch_labels = None
depends_on = None


def backfill(conn):
    """SQL portable (SQLite y MySQL). Idempotente."""
    # 1. Cada concepto hereda el doctor de su cotización.
    conn.execute(sa.text(
        "UPDATE cotizacion_conceptos SET especialista_id = ("
        " SELECT c.especialista_id FROM cotizaciones c"
        " WHERE c.id = cotizacion_conceptos.cotizacion_id)"
        " WHERE especialista_id IS NULL"
    ))
    # 2. Una bolsa por cada plan aprobado/liquidado/cancelado.
    conn.execute(sa.text(
        "INSERT INTO cotizacion_doctores"
        " (tenant_id, cotizacion_id, especialista_id, monto_asignado,"
        "  comision_total, orden)"
        " SELECT c.tenant_id, c.id, c.especialista_id, c.total,"
        "        c.comision_doctor_total, 0"
        " FROM cotizaciones c"
        " WHERE c.estatus IN ('aprobada', 'liquidada', 'cancelada')"
        " AND NOT EXISTS (SELECT 1 FROM cotizacion_doctores d"
        "                 WHERE d.cotizacion_id = c.id)"
    ))
    conn.execute(sa.text(
        "UPDATE cotizacion_conceptos SET cotizacion_doctor_id = ("
        " SELECT MIN(d.id) FROM cotizacion_doctores d"
        " WHERE d.cotizacion_id = cotizacion_conceptos.cotizacion_id)"
        " WHERE cotizacion_doctor_id IS NULL"
    ))
    # 3. Cada abono con ingreso queda ligado a la bolsa de su plan.
    conn.execute(sa.text(
        "INSERT INTO cobranza_pago_ingresos"
        " (tenant_id, pago_id, ingreso_id, cotizacion_doctor_id)"
        " SELECT p.tenant_id, p.id, p.ingreso_id,"
        "        (SELECT MIN(d.id) FROM cotizacion_doctores d"
        "         WHERE d.cotizacion_id = p.cotizacion_id)"
        " FROM cobranza_pagos p"
        " WHERE p.ingreso_id IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM cobranza_pago_ingresos e"
        "                 WHERE e.pago_id = p.id)"
    ))
    # La columna vieja `cobranza_pagos.ingreso_id` se deja intacta: es la
    # ruta de regreso (downgrade o rollback de código).


def restaurar_ingreso_id(conn):
    """Inverso del paso 3 de `backfill`, para `downgrade()`. SQL portable
    (SQLite y MySQL). Idempotente.

    Vuelve a escribir `cobranza_pagos.ingreso_id` desde la tabla puente para
    los abonos con exactamente un ingreso. Si algún abono tiene varios (plan
    de varios doctores), el esquema viejo no puede representarlo: se aborta
    antes de tocar nada.
    """
    varios = conn.execute(sa.text(
        "SELECT COUNT(*) FROM ("
        " SELECT pago_id FROM cobranza_pago_ingresos"
        " GROUP BY pago_id HAVING COUNT(*) > 1) multiples"
    )).scalar()
    if varios:
        raise RuntimeError(
            f"No se puede hacer downgrade: {varios} abono(s) tienen ingresos "
            "de varios doctores (cobranza_pago_ingresos) y el esquema anterior "
            "sólo admite un ingreso por abono. Corrige esos abonos a mano "
            "antes de revertir."
        )
    conn.execute(sa.text(
        "UPDATE cobranza_pagos SET ingreso_id = ("
        " SELECT MIN(e.ingreso_id) FROM cobranza_pago_ingresos e"
        " WHERE e.pago_id = cobranza_pagos.id)"
        " WHERE (SELECT COUNT(*) FROM cobranza_pago_ingresos e"
        "        WHERE e.pago_id = cobranza_pagos.id) = 1"
    ))


def upgrade():
    with op.batch_alter_table("tratamientos") as batch:
        batch.add_column(sa.Column(
            "por_pieza", sa.Boolean(), nullable=False, server_default="0",
        ))

    op.create_table(
        "cotizacion_doctores",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"),
                  nullable=False),
        sa.Column("cotizacion_id", sa.Integer(),
                  sa.ForeignKey("cotizaciones.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("especialista_id", sa.Integer(),
                  sa.ForeignKey("especialistas.id"), nullable=True),
        sa.Column("monto_asignado", sa.Float(), nullable=False),
        sa.Column("comision_total", sa.Float(), nullable=False),
        sa.Column("orden", sa.Integer(), nullable=False),
    )
    op.create_index("ix_cotizacion_doctores_tenant_id", "cotizacion_doctores",
                    ["tenant_id"])
    op.create_index("ix_cotizacion_doctores_tenant_cot", "cotizacion_doctores",
                    ["tenant_id", "cotizacion_id"])

    with op.batch_alter_table("cotizacion_conceptos") as batch:
        batch.add_column(sa.Column("especialista_id", sa.Integer(),
                                   nullable=True))
        batch.add_column(sa.Column(
            "por_pieza", sa.Boolean(), nullable=False, server_default="0",
        ))
        batch.add_column(sa.Column("cotizacion_doctor_id", sa.Integer(),
                                   nullable=True))
        batch.create_foreign_key(
            "fk_cot_conceptos_especialista", "especialistas",
            ["especialista_id"], ["id"])
        batch.create_foreign_key(
            "fk_cot_conceptos_bolsa", "cotizacion_doctores",
            ["cotizacion_doctor_id"], ["id"])

    op.create_table(
        "cobranza_pago_ingresos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"),
                  nullable=False),
        sa.Column("pago_id", sa.Integer(),
                  sa.ForeignKey("cobranza_pagos.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("ingreso_id", sa.Integer(), sa.ForeignKey("ingresos.id"),
                  nullable=False),
        sa.Column("cotizacion_doctor_id", sa.Integer(),
                  sa.ForeignKey("cotizacion_doctores.id"), nullable=True),
        sa.UniqueConstraint("ingreso_id", name="uq_cobranza_pago_ingresos_ingreso"),
    )
    op.create_index("ix_cobranza_pago_ingresos_tenant_id",
                    "cobranza_pago_ingresos", ["tenant_id"])
    op.create_index("ix_cobranza_pago_ingresos_pago_id",
                    "cobranza_pago_ingresos", ["pago_id"])

    backfill(op.get_bind())


def downgrade():
    # Antes de tirar el puente, devuelve el vínculo abono -> ingreso a la
    # columna vieja; si no, todos los abonos quedarían sin su ingreso.
    restaurar_ingreso_id(op.get_bind())
    op.drop_table("cobranza_pago_ingresos")
    with op.batch_alter_table("cotizacion_conceptos") as batch:
        batch.drop_constraint("fk_cot_conceptos_bolsa", type_="foreignkey")
        batch.drop_constraint("fk_cot_conceptos_especialista", type_="foreignkey")
        batch.drop_column("cotizacion_doctor_id")
        batch.drop_column("por_pieza")
        batch.drop_column("especialista_id")
    op.drop_table("cotizacion_doctores")
    with op.batch_alter_table("tratamientos") as batch:
        batch.drop_column("por_pieza")

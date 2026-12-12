"""crm: seguimiento, recall y origen de marketing del paciente

Campos para dar seguimiento y hacer volver al paciente (recall, prioridad,
preferencias de contacto, motivo de baja), su origen de marketing (estrategia,
detalle, quién lo refirió, primer contacto), motivo y resultado de cada
seguimiento, y la inversión mensual por estrategia para medir costo por
paciente y ROI. Todo nace NULL en los pacientes existentes.

Revision ID: b8d2f4a61c37
Revises: 32a0e5ad1b4a
"""
import sqlalchemy as sa
from alembic import op

revision = "b8d2f4a61c37"
down_revision = "32a0e5ad1b4a"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("pacientes", schema=None) as batch_op:
        batch_op.add_column(sa.Column("genero", sa.String(length=10), nullable=True))
        batch_op.add_column(sa.Column("colonia", sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column("canal_preferido", sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column("horario_preferido", sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column("acepta_marketing", sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column("motivo_consulta", sa.String(length=300), nullable=True))
        batch_op.add_column(sa.Column("prioridad", sa.String(length=10), nullable=True))
        batch_op.add_column(sa.Column("intervalo_recall_meses", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("proximo_recall", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("motivo_baja", sa.String(length=30), nullable=True))
        batch_op.add_column(sa.Column("estrategia_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("origen_detalle", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("referido_por_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("fecha_primer_contacto", sa.Date(), nullable=True))
        batch_op.create_index("ix_pacientes_estrategia_id", ["estrategia_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_pacientes_estrategia_id", "estrategias_marketing",
            ["estrategia_id"], ["id"], ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_pacientes_referido_por_id", "pacientes",
            ["referido_por_id"], ["id"], ondelete="SET NULL",
        )

    with op.batch_alter_table("pacientes_seguimientos", schema=None) as batch_op:
        batch_op.add_column(sa.Column("motivo", sa.String(length=30), nullable=True))
        batch_op.add_column(sa.Column("resultado", sa.String(length=30), nullable=True))

    op.create_table(
        "marketing_inversiones",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("estrategia_id", sa.Integer(), nullable=False),
        sa.Column("mes", sa.Date(), nullable=False),
        sa.Column("monto", sa.Float(), nullable=False),
        sa.Column("notas", sa.String(length=300), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["estrategia_id"], ["estrategias_marketing.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "estrategia_id", "mes", name="uq_marketing_inversion_mes"),
    )
    with op.batch_alter_table("marketing_inversiones", schema=None) as batch_op:
        batch_op.create_index("ix_marketing_inversiones_tenant_id", ["tenant_id"], unique=False)


def downgrade():
    with op.batch_alter_table("marketing_inversiones", schema=None) as batch_op:
        batch_op.drop_index("ix_marketing_inversiones_tenant_id")
    op.drop_table("marketing_inversiones")

    with op.batch_alter_table("pacientes_seguimientos", schema=None) as batch_op:
        batch_op.drop_column("resultado")
        batch_op.drop_column("motivo")

    with op.batch_alter_table("pacientes", schema=None) as batch_op:
        batch_op.drop_constraint("fk_pacientes_referido_por_id", type_="foreignkey")
        batch_op.drop_constraint("fk_pacientes_estrategia_id", type_="foreignkey")
        batch_op.drop_index("ix_pacientes_estrategia_id")
        batch_op.drop_column("fecha_primer_contacto")
        batch_op.drop_column("referido_por_id")
        batch_op.drop_column("origen_detalle")
        batch_op.drop_column("estrategia_id")
        batch_op.drop_column("motivo_baja")
        batch_op.drop_column("proximo_recall")
        batch_op.drop_column("intervalo_recall_meses")
        batch_op.drop_column("prioridad")
        batch_op.drop_column("motivo_consulta")
        batch_op.drop_column("acepta_marketing")
        batch_op.drop_column("horario_preferido")
        batch_op.drop_column("canal_preferido")
        batch_op.drop_column("colonia")
        batch_op.drop_column("genero")

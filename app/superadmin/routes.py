import calendar
import csv
import io
import secrets
import string
from datetime import date, datetime, timedelta, timezone
from flask import Blueprint, request, jsonify, g, current_app, Response
from sqlalchemy import func
from app.extensions import db
from app.middleware.tenant import require_superuser
from app.auth.models import (
    Tenant, User, SYSTEM_TENANT_SLUG,
    TENANT_STATUS_PENDING, TENANT_STATUS_ACTIVE,
    TENANT_STATUS_SUSPENDED, TENANT_STATUS_REJECTED,
    TENANT_STATUSES,
)
from app.superadmin.models import (
    Plan, Subscription, Payment, TenantNote, AdminAuditLog,
    AsientoRecepcionista,
    RecordatorioCobro, RECORDATORIO_WHATSAPP, CANAL_WHATSAPP, ORIGEN_MANUAL,
    RECORDATORIO_PREVIO,
    SUBSCRIPTION_ACTIVA, SUBSCRIPTION_GRACIA, SUBSCRIPTION_VENCIDA,
    ASIENTO_ACTIVA, ASIENTO_PENDIENTE,
)
from app.auth import seats_service
from app.middleware.permisos import ROLE_ASISTENTE, PERMISOS_MINIMOS
from app.clip.service import ClipAPIError
from app.clip.billing import (
    add_one_month, calculate_variable_breakdown, create_variable_charge,
)
from app.facturacion.timezone_helper import get_today
from app.superadmin.services import aplicar_plan_programado, es_plan_de_pago
from app.superadmin.schemas import (
    PlanSchema, ApproveTenantSchema, RejectTenantSchema,
    TenantUpdateSchema, PaymentSchema, TenantNoteSchema,
    SubscriptionUpdateSchema, AssignPlanSchema, FechaCobroSchema,
    CambioPlanSchema, ChangeUserRoleSchema,
    ToggleActiveSchema, RechazarAsientoSchema, ActivarManualSchema,
    MetodoPagoSchema,
)
from app.superadmin.vencimientos import (
    agrupar_vencimientos, tipo_cliente, url_whatsapp, normalizar_telefono,
    texto_datos_bancarios, TIPOS_CLIENTE, TIPO_PAGA, TIPO_PRUEBA,
    TIPO_PRUEBA_VENCIDA,
)
from app.superadmin import recordatorios as recordatorios_svc
from app.catalogo.models import Material
from app.tratamientos.models import Tratamiento

superadmin_bp = Blueprint("superadmin", __name__, url_prefix="/api/v1/superadmin")


# ── Helpers ──────────────────────────────────────────────────────────────────

def _add_one_month(d):
    """Avanza ``d`` un mes calendario, ajustando al último día válido del mes
    destino (p. ej. 2026-01-31 -> 2026-02-28)."""
    year = d.year + (1 if d.month == 12 else 0)
    month = 1 if d.month == 12 else d.month + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(d.day, last_day))


def _compute_proximo_cobro(plan, inicio):
    """Fecha de próximo cobro / fin de vigencia para una suscripción.

    Planes con ventana de vigencia (``dias_expiracion``) expiran a esos días.
    Los planes sin ella se tratan como mensuales.
    """
    if plan.dias_expiracion and plan.dias_expiracion > 0:
        return inicio + timedelta(days=plan.dias_expiracion)
    return _add_one_month(inicio)


def _grace_after(proximo):
    """Fecha límite de gracia: proximo_cobro + BILLING_GRACE_DAYS (default 3)."""
    if not proximo:
        return None
    dias = current_app.config.get("BILLING_GRACE_DAYS", 3)
    return proximo + timedelta(days=dias)


def _serialize_tenant(t, *, with_counts=False):
    out = {
        "id": t.id,
        "name": t.name,
        "slug": t.slug,
        "plan": t.plan,
        "status": t.status,
        "contact_email": t.contact_email,
        "contact_phone": t.contact_phone,
        "approved_at": t.approved_at.isoformat() if t.approved_at else None,
        "rejected_reason": t.rejected_reason,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }
    if with_counts:
        out["users_count"] = User.query.filter_by(tenant_id=t.id).count()
        # is_active=True: debe contar lo mismo que seats_service.usuarios_actuales
        # (usado para sobre_cupo), o un tenant con usuarios deshabilitados mostraría
        # más usuarios "de un rol" de los que en realidad están activos.
        out["users_por_rol"] = {
            rol: User.query.filter_by(tenant_id=t.id, role=rol, is_active=True).count()
            for rol in ("admin", "recepcionista", "asistente")
        }
        # El sobre-cupo se calcula aquí y no en el JS: la capacidad depende de
        # los asientos activos, que el frontend de la ficha no tiene a mano.
        out["sobre_cupo"] = [
            rol for rol in seats_service.ROLES_CON_ASIENTO
            if seats_service.sobre_cupo(t.id, rol)
        ]
        out["tratamientos_count"] = Tratamiento.query.filter_by(tenant_id=t.id).count()
        out["materiales_count"] = Material.query.filter_by(tenant_id=t.id).count()
        last = (
            Payment.query.filter_by(tenant_id=t.id)
            .order_by(Payment.fecha.desc()).first()
        )
        out["ultimo_pago"] = (
            {"fecha": last.fecha.isoformat(), "monto": last.monto} if last else None
        )
        sub = Subscription.query.filter_by(tenant_id=t.id).first()
        if sub:
            out["subscription"] = {
                "estado": sub.estado,
                "metodo_pago": sub.metodo_pago,
                "plan_nombre": sub.plan.nombre if sub.plan else None,
                "plan_modulos": sub.plan.modulos if sub.plan else [],
                "proximo_cobro": sub.proximo_cobro.isoformat() if sub.proximo_cobro else None,
                "grace_expires_at": sub.grace_expires_at.isoformat() if sub.grace_expires_at else None,
            }
        out["tipo_cliente"] = tipo_cliente(sub, get_today())
        out["ultima_actividad"] = (
            db.session.query(func.max(User.last_login))
            .filter(User.tenant_id == t.id)
            .scalar()
        )
        out["ultima_actividad"] = out["ultima_actividad"].isoformat() if out["ultima_actividad"] else None
    return out


def _serialize_plan(p):
    return {
        "id": p.id, "nombre": p.nombre, "precio_mensual": p.precio_mensual,
        "descripcion": p.descripcion, "activo": p.activo,
        "modulos": p.modulos or [],
        "publico": p.publico, "es_temporal": p.es_temporal,
        "dias_expiracion": p.dias_expiracion,
        "clip_price_id": p.clip_price_id,
        "clip_subscription_link": p.clip_subscription_link,
        "clip_synced": bool(p.clip_price_id and p.clip_subscription_link),
        "cobro_variable": bool(
            not p.addon_tipo and not p.es_temporal and p.precio_mensual > 0
        ),
        "cupo_maximo": p.cupo_maximo,
        "cupo_usados": p.cupo_usados or 0,
        "cupo_disponible": (p.cupo_maximo - (p.cupo_usados or 0)) if p.cupo_maximo is not None else None,
        "fecha_inicio_promo": p.fecha_inicio_promo.isoformat() if p.fecha_inicio_promo else None,
        "fecha_fin_promo": p.fecha_fin_promo.isoformat() if p.fecha_fin_promo else None,
        "codigo_invitacion": p.codigo_invitacion,
        "es_promocional": bool(p.cupo_maximo or p.fecha_fin_promo or p.codigo_invitacion),
    }


def _serialize_subscription(s):
    return {
        "id": s.id, "tenant_id": s.tenant_id, "plan_id": s.plan_id,
        "plan_nombre": s.plan.nombre if s.plan else None,
        "plan_modulos": s.plan.modulos if s.plan else [],
        "inicio": s.inicio.isoformat() if s.inicio else None,
        "proximo_cobro": s.proximo_cobro.isoformat() if s.proximo_cobro else None,
        "estado": s.estado,
        "metodo_pago": s.metodo_pago,
        "clip_checkout_id": s.clip_checkout_id,
        "grace_expires_at": s.grace_expires_at.isoformat() if s.grace_expires_at else None,
        "plan_programado_id": s.plan_programado_id,
        "plan_programado_nombre": s.plan_programado.nombre if s.plan_programado else None,
        "plan_programado_desde": (
            s.plan_programado_desde.isoformat() if s.plan_programado_desde else None
        ),
    }


def _serialize_payment(p):
    return {
        "id": p.id, "tenant_id": p.tenant_id,
        "subscription_id": p.subscription_id,
        "fecha": p.fecha.isoformat(),
        "monto": p.monto, "metodo": p.metodo,
        "periodo_inicio": p.periodo_inicio.isoformat() if p.periodo_inicio else None,
        "periodo_fin": p.periodo_fin.isoformat() if p.periodo_fin else None,
        "comentarios": p.comentarios,
        "registrado_por_id": p.registrado_por_id,
        "clip_payment_id": p.clip_payment_id,
        "clip_status": p.clip_status,
        "clip_payment_url": p.clip_payment_url,
        "billing_cycle_date": p.billing_cycle_date.isoformat() if p.billing_cycle_date else None,
        "due_date": p.due_date.isoformat() if p.due_date else None,
        "plan_amount": p.plan_amount,
        "invoice_base_fee": p.invoice_base_fee,
        "stamp_count": p.stamp_count,
        "stamp_unit_price": p.stamp_unit_price,
        "stamp_amount": p.stamp_amount,
        "paid_at": p.paid_at.isoformat() if p.paid_at else None,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _latest_variable_payment(tenant_id):
    return (
        Payment.query.filter(
            Payment.tenant_id == tenant_id,
            Payment.billing_cycle_date.isnot(None),
        )
        .order_by(Payment.billing_cycle_date.desc(), Payment.id.desc())
        .first()
    )


def _monthly_charge_summary(tenant_id):
    """Devuelve el corte real más reciente o una estimación del próximo."""
    today = get_today()
    latest = _latest_variable_payment(tenant_id)
    sub = Subscription.query.filter_by(tenant_id=tenant_id).first()

    latest_pending = latest and latest.clip_status != "PAID"
    next_cut_is_future = bool(
        sub and sub.proximo_cobro and sub.proximo_cobro > today
    )
    if latest and (latest_pending or next_cut_is_future or not sub):
        summary = _serialize_payment(latest)
        summary.update({
            "is_estimate": False,
            "can_mark_paid": latest.clip_status != "PAID",
        })
        return summary

    if (
        not sub
        or not sub.plan
        or sub.plan.es_temporal
        or sub.plan.precio_mensual <= 0
        or not sub.proximo_cobro
    ):
        return None

    try:
        detail = calculate_variable_breakdown(sub, sub.proximo_cobro)
    except (TypeError, ValueError):
        return None

    next_cycle = add_one_month(sub.proximo_cobro)
    return {
        "id": None,
        "tenant_id": tenant_id,
        "subscription_id": sub.id,
        "fecha": sub.proximo_cobro.isoformat(),
        "monto": detail["total"],
        "metodo": None,
        "periodo_inicio": sub.proximo_cobro.isoformat(),
        "periodo_fin": (next_cycle - timedelta(days=1)).isoformat(),
        "comentarios": "Estimación del próximo corte mensual",
        "clip_payment_id": None,
        "clip_status": "ESTIMATED",
        "clip_payment_url": None,
        "billing_cycle_date": sub.proximo_cobro.isoformat(),
        "due_date": _grace_after(sub.proximo_cobro).isoformat(),
        "plan_amount": detail["plan_amount"],
        "invoice_base_fee": detail["invoice_base_fee"],
        "stamp_count": detail["stamp_count"],
        "stamp_unit_price": detail["stamp_unit_price"],
        "stamp_amount": detail["stamp_amount"],
        "paid_at": None,
        "is_estimate": True,
        "can_mark_paid": sub.proximo_cobro <= today,
    }


def _append_manual_comment(existing, supplied):
    note = supplied or "Pago manual confirmado por superadministrador"
    prefix = f"{existing} | " if existing else ""
    return f"{prefix}{note}"[:500]


def _settle_variable_payment(payment, sub, tenant, data):
    """Marca un corte variable como pagado y reactiva el siguiente periodo."""
    method = data.get("metodo") or "transferencia"
    if method == "clip":
        raise ValueError(
            "Los pagos por Clip se concilian con su webhook; selecciona un método manual."
        )
    proximo_manual = data.get("proximo_cobro")
    if (
        proximo_manual
        and payment.billing_cycle_date
        and proximo_manual <= payment.billing_cycle_date
    ):
        raise ValueError(
            "El próximo cobro debe ser posterior a la fecha del corte "
            f"({payment.billing_cycle_date.isoformat()})."
        )

    payment.fecha = data["fecha"]
    payment.metodo = method
    payment.clip_status = "PAID"
    payment.paid_at = datetime.now(timezone.utc)
    payment.clip_payment_url = None
    payment.comentarios = _append_manual_comment(
        payment.comentarios, data.get("comentarios")
    )

    if sub:
        sub.estado = SUBSCRIPTION_ACTIVA
        sub.grace_expires_at = None
        if payment.billing_cycle_date:
            next_cycle = add_one_month(payment.billing_cycle_date)
            if not sub.proximo_cobro or sub.proximo_cobro <= payment.billing_cycle_date:
                sub.proximo_cobro = next_cycle
        elif payment.periodo_fin:
            sub.proximo_cobro = payment.periodo_fin + timedelta(days=1)
        if proximo_manual:
            sub.proximo_cobro = proximo_manual
        if sub.clip_checkout_id == payment.clip_payment_id:
            sub.clip_checkout_id = None
        if sub.plan and sub.plan.cupo_maximo is not None and not sub.counted_in_cupo:
            sub.plan.cupo_usados = (sub.plan.cupo_usados or 0) + 1
            sub.counted_in_cupo = True

    tenant.status = TENANT_STATUS_ACTIVE
    tenant.is_active = True
    if not tenant.approved_at:
        tenant.approved_at = datetime.now(timezone.utc)
        tenant.approved_by_id = g.current_user.id


def _serialize_note(n):
    return {
        "id": n.id, "texto": n.texto,
        "autor_id": n.autor_id,
        "autor_name": n.autor.name if n.autor else None,
        "created_at": n.created_at.isoformat() if n.created_at else None,
    }


def _exclude_system(query):
    return query.filter(Tenant.slug != SYSTEM_TENANT_SLUG)


def _generate_temp_password(length=12):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def log_admin_action(action, *, target_type=None, target_id=None,
                     tenant_id=None, summary=None, details=None):
    """Crea una entrada de bitácora con el super-admin actual como actor.
    Agrega a la sesión; el caller hace el commit."""
    entry = AdminAuditLog(
        actor_id=g.current_user.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        tenant_id=tenant_id,
        summary=summary,
        details=details,
    )
    db.session.add(entry)
    return entry


# ── Tenants ──────────────────────────────────────────────────────────────────

def _filtro_plan_de_pago():
    """Condicion SQL de 'cliente de paga' (espejo de vencimientos.tipo_cliente)."""
    return db.and_(Plan.precio_mensual > 0, Plan.es_temporal.is_(False))


def _query_tenants(args):
    """Aplica filtros (status, search, sub_estado, nuevas) y orden (sort) a la
    lista de clínicas. Usado por la ruta JSON y por el export CSV."""
    status = args.get("status")
    search = (args.get("search") or "").strip()
    sub_estado = args.get("sub_estado")
    sort = args.get("sort") or "reciente"
    nuevas = args.get("nuevas")
    tipo = args.get("tipo")
    today = date.today()

    q = _exclude_system(Tenant.query).outerjoin(
        Subscription, Subscription.tenant_id == Tenant.id
    )
    if status and status in TENANT_STATUSES:
        q = q.filter(Tenant.status == status)
    if search:
        like = f"%{search}%"
        q = q.filter(db.or_(
            Tenant.name.ilike(like), Tenant.slug.ilike(like),
            Tenant.contact_email.ilike(like),
        ))

    if nuevas == "mes":
        q = q.filter(Tenant.created_at >= date(today.year, today.month, 1))

    if sub_estado == "activa":
        q = q.filter(Subscription.estado == SUBSCRIPTION_ACTIVA).filter(
            db.or_(Subscription.proximo_cobro.is_(None),
                   Subscription.proximo_cobro >= today))
    elif sub_estado == "mora":
        q = q.filter(Subscription.estado == SUBSCRIPTION_ACTIVA).filter(
            Subscription.proximo_cobro.isnot(None),
            Subscription.proximo_cobro < today)
    elif sub_estado == "gracia":
        q = q.filter(Subscription.estado == SUBSCRIPTION_GRACIA)
    elif sub_estado == "vencida":
        q = q.filter(Subscription.estado == SUBSCRIPTION_VENCIDA)

    if tipo in TIPOS_CLIENTE and tipo != "sin_plan":
        q = q.outerjoin(Plan, Plan.id == Subscription.plan_id)
        vencida = db.and_(
            Plan.es_temporal.is_(True),
            Subscription.proximo_cobro.isnot(None),
            Subscription.proximo_cobro < today,
        )
        if tipo == TIPO_PAGA:
            q = q.filter(_filtro_plan_de_pago())
        elif tipo == TIPO_PRUEBA_VENCIDA:
            q = q.filter(vencida)
        elif tipo == TIPO_PRUEBA:
            q = q.filter(
                Plan.id.isnot(None),
                db.not_(_filtro_plan_de_pago()),
                db.not_(vencida),
            )

    if sort == "proximo_cobro":
        q = q.order_by(Subscription.proximo_cobro.is_(None),
                       Subscription.proximo_cobro.asc())
    elif sort == "-proximo_cobro":
        q = q.order_by(Subscription.proximo_cobro.is_(None),
                       Subscription.proximo_cobro.desc())
    elif sort == "plan":
        q = q.order_by(Tenant.plan.asc())
    else:
        q = q.order_by(Tenant.created_at.desc())

    return q.all()


@superadmin_bp.route("/tenants", methods=["GET"])
@require_superuser
def list_tenants():
    tenants = _query_tenants(request.args)
    return jsonify({
        "tenants": [_serialize_tenant(t, with_counts=True) for t in tenants],
    })


@superadmin_bp.route("/tenants/<int:tenant_id>", methods=["GET"])
@require_superuser
def get_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 404
    sub = Subscription.query.filter_by(tenant_id=t.id).first()
    # Red de seguridad: sin cron confiable, materializamos aquí el downgrade
    # programado que ya venció.
    if sub and aplicar_plan_programado(sub):
        db.session.commit()
    data = _serialize_tenant(t, with_counts=True)
    data["subscription"] = _serialize_subscription(sub) if sub else None
    data["notes_count"] = TenantNote.query.filter_by(tenant_id=t.id).count()
    return jsonify(data)


@superadmin_bp.route("/tenants/<int:tenant_id>/approve", methods=["POST"])
@require_superuser
def approve_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400
    if t.status == TENANT_STATUS_ACTIVE:
        return jsonify({"error": "Tenant ya está activo"}), 409

    data = ApproveTenantSchema().load(request.get_json() or {})
    plan = Plan.query.get(data["plan_id"])
    if not plan or not plan.activo:
        return jsonify({"error": "Plan inválido"}), 400

    inicio = data.get("inicio") or date.today()
    proximo = data.get("proximo_cobro") or _compute_proximo_cobro(plan, inicio)

    t.status = TENANT_STATUS_ACTIVE
    t.is_active = True
    t.approved_at = datetime.now(timezone.utc)
    t.approved_by_id = g.current_user.id
    t.rejected_reason = None
    t.plan = plan.nombre

    sub = Subscription.query.filter_by(tenant_id=t.id).first()
    if sub:
        sub.plan_id = plan.id
        sub.inicio = inicio
        sub.proximo_cobro = proximo
        sub.grace_expires_at = _grace_after(proximo)
        sub.estado = SUBSCRIPTION_ACTIVA
    else:
        sub = Subscription(
            tenant_id=t.id, plan_id=plan.id, inicio=inicio,
            proximo_cobro=proximo, grace_expires_at=_grace_after(proximo),
            estado=SUBSCRIPTION_ACTIVA,
        )
        db.session.add(sub)

    log_admin_action("tenant.approve", target_type="tenant", target_id=t.id,
                     tenant_id=t.id, summary=f"Aprobó la clínica con plan {plan.nombre}")
    db.session.commit()
    return jsonify(_serialize_tenant(t, with_counts=True))


@superadmin_bp.route("/tenants/<int:tenant_id>/reject", methods=["POST"])
@require_superuser
def reject_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400

    data = RejectTenantSchema().load(request.get_json() or {})
    t.status = TENANT_STATUS_REJECTED
    t.is_active = False
    t.rejected_reason = data["razon"]
    log_admin_action("tenant.reject", target_type="tenant", target_id=t.id,
                     tenant_id=t.id, summary="Rechazó la clínica",
                     details={"razon": data["razon"]})
    db.session.commit()
    return jsonify(_serialize_tenant(t))


@superadmin_bp.route("/tenants/<int:tenant_id>/suspend", methods=["POST"])
@require_superuser
def suspend_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400
    t.status = TENANT_STATUS_SUSPENDED
    t.is_active = False
    log_admin_action("tenant.suspend", target_type="tenant", target_id=t.id,
                     tenant_id=t.id, summary="Suspendió la clínica")
    db.session.commit()
    return jsonify(_serialize_tenant(t))


@superadmin_bp.route("/tenants/<int:tenant_id>/activate", methods=["POST"])
@require_superuser
def activate_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400
    t.status = TENANT_STATUS_ACTIVE
    t.is_active = True
    if not t.approved_at:
        t.approved_at = datetime.now(timezone.utc)
        t.approved_by_id = g.current_user.id
    log_admin_action("tenant.activate", target_type="tenant", target_id=t.id,
                     tenant_id=t.id, summary="Reactivó la clínica")
    db.session.commit()
    return jsonify(_serialize_tenant(t))


@superadmin_bp.route("/tenants/<int:tenant_id>", methods=["PUT"])
@require_superuser
def update_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400
    data = TenantUpdateSchema().load(request.get_json() or {})
    for k, v in data.items():
        setattr(t, k, v)
    log_admin_action("tenant.update", target_type="tenant", target_id=t.id,
                     tenant_id=t.id, summary="Editó datos de la clínica", details=data)
    db.session.commit()
    return jsonify(_serialize_tenant(t))


# ── Soporte: read-only data ─────────────────────────────────────────────────

@superadmin_bp.route("/tenants/<int:tenant_id>/users", methods=["GET"])
@require_superuser
def tenant_users(tenant_id):
    Tenant.query.get_or_404(tenant_id)
    users = User.query.filter_by(tenant_id=tenant_id).order_by(User.created_at.asc()).all()
    return jsonify({
        "users": [
            {
                "id": u.id, "email": u.email, "name": u.name, "role": u.role,
                "permisos": u.permisos or {},
                "is_superuser": u.is_superuser, "is_active": u.is_active,
                "must_change_password": u.must_change_password,
                "last_login": u.last_login.isoformat() if u.last_login else None,
                "created_at": u.created_at.isoformat() if u.created_at else None,
            }
            for u in users
        ]
    })


@superadmin_bp.route("/tenants/<int:tenant_id>/materiales", methods=["GET"])
@require_superuser
def tenant_materiales(tenant_id):
    Tenant.query.get_or_404(tenant_id)
    mats = Material.query.filter_by(tenant_id=tenant_id).order_by(Material.nombre.asc()).all()
    return jsonify({
        "materiales": [
            {
                "id": m.id, "nombre": m.nombre, "costo_paquete": m.costo_paquete,
                "unidades_paquete": m.unidades_paquete, "costo_unitario": m.costo_unitario,
                "en_inventario": m.en_inventario, "expira": m.expira,
            }
            for m in mats
        ]
    })


@superadmin_bp.route("/tenants/<int:tenant_id>/tratamientos", methods=["GET"])
@require_superuser
def tenant_tratamientos(tenant_id):
    Tenant.query.get_or_404(tenant_id)
    txs = Tratamiento.query.filter_by(tenant_id=tenant_id).order_by(Tratamiento.nombre.asc()).all()
    return jsonify({
        "tratamientos": [
            {
                "id": t.id, "nombre": t.nombre,
                "horas_invertidas": t.horas_invertidas,
                "precio_paciente": t.precio_paciente,
            }
            for t in txs
        ]
    })


@superadmin_bp.route("/users/<int:user_id>/reset-password", methods=["POST"])
@require_superuser
def reset_password(user_id):
    user = User.query.get_or_404(user_id)
    if user.is_superuser or (user.tenant and user.tenant.slug == SYSTEM_TENANT_SLUG):
        return jsonify({"error": "No se puede resetear un super-admin"}), 403
    temp = _generate_temp_password()
    user.set_password(temp)
    user.must_change_password = True
    log_admin_action("user.reset_password", target_type="user", target_id=user.id,
                     tenant_id=user.tenant_id,
                     summary=f"Generó contraseña temporal para {user.email}")
    db.session.commit()
    return jsonify({
        "message": "Password temporal generado. Compártelo de forma segura.",
        "user_id": user.id, "email": user.email,
        "temp_password": temp,
    })


@superadmin_bp.route("/users/<int:user_id>/role", methods=["PUT"])
@require_superuser
def change_user_role(user_id):
    user = User.query.get_or_404(user_id)
    if user.is_superuser or (user.tenant and user.tenant.slug == SYSTEM_TENANT_SLUG):
        return jsonify({"error": "No se puede cambiar el rol de un super-admin"}), 403

    data = ChangeUserRoleSchema().load(request.get_json() or {})
    new_role = data["role"]

    if user.role == "admin" and new_role != "admin":
        admin_count = User.query.filter_by(tenant_id=user.tenant_id, role="admin").count()
        if admin_count <= 1:
            return jsonify({
                "error": "No puedes quitar el rol admin al último administrador de la clínica."
            }), 409

    old_role = user.role
    user.role = new_role

    # Normaliza el JSON de permisos en la transición. Sin esto, un usuario
    # promovido a asistente entraría con {} y, siendo deny-by-default, quedaría
    # encerrado sin acceso ni a Inventario; y uno que sale del rol dejaría
    # permisos huérfanos que revivirían si algún día vuelve.
    permisos_antes = user.permisos or {}
    permisos_normalizados = False
    if new_role == ROLE_ASISTENTE and old_role != ROLE_ASISTENTE:
        user.permisos = dict(PERMISOS_MINIMOS)
        permisos_normalizados = True
    elif old_role == ROLE_ASISTENTE and new_role != ROLE_ASISTENTE:
        user.permisos = {}
        permisos_normalizados = True
    elif old_role == "recepcionista" and new_role != "recepcionista":
        # Bloques apagados y extras de recepcionista: mismo motivo, no deben
        # revivir si el usuario regresa al rol.
        user.permisos = {}
        permisos_normalizados = True

    details = {"old_role": old_role, "new_role": new_role}
    if permisos_normalizados:
        # Solo se registra el detalle de permisos cuando la transición
        # realmente los tocó (entrada/salida de asistente o recepcionista).
        details["permisos_antes"] = permisos_antes
        details["permisos_despues"] = user.permisos or {}

    log_admin_action("user.role_change", target_type="user", target_id=user.id,
                     tenant_id=user.tenant_id,
                     summary=f"Cambió rol de {old_role} a {new_role}",
                     details=details)
    db.session.commit()

    out = {
        "id": user.id, "email": user.email, "name": user.name, "role": user.role,
        "permisos": user.permisos or {},
        "is_superuser": user.is_superuser,
        "must_change_password": user.must_change_password,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
    # El super-admin puede exceder la capacidad de asientos (es su privilegio de
    # soporte), pero el sobre-cupo queda marcado para poder cobrarlo después.
    if new_role in seats_service.ROLES_CON_ASIENTO and \
            seats_service.sobre_cupo(user.tenant_id, new_role):
        out["sobre_cupo"] = True
        out["sobre_cupo_rol"] = new_role
    return jsonify(out)


@superadmin_bp.route("/users/<int:user_id>/active", methods=["PUT"])
@require_superuser
def change_user_active(user_id):
    user = User.query.get_or_404(user_id)
    if user.is_superuser or (user.tenant and user.tenant.slug == SYSTEM_TENANT_SLUG):
        return jsonify({"error": "No se puede deshabilitar un super-admin"}), 403

    data = ToggleActiveSchema().load(request.get_json() or {})
    new_active = data["is_active"]

    if not new_active and user.role == "admin" and user.is_active:
        active_admins = User.query.filter_by(
            tenant_id=user.tenant_id, role="admin", is_active=True
        ).count()
        if active_admins <= 1:
            return jsonify({
                "error": "No puedes desactivar al último administrador activo de la clínica."
            }), 409

    user.is_active = new_active
    log_admin_action("user.activate" if new_active else "user.deactivate",
                     target_type="user", target_id=user.id, tenant_id=user.tenant_id,
                     summary=("Habilitó" if new_active else "Deshabilitó") + f" a {user.email}")
    db.session.commit()
    return jsonify({
        "id": user.id, "email": user.email, "name": user.name, "role": user.role,
        "is_superuser": user.is_superuser, "is_active": user.is_active,
        "must_change_password": user.must_change_password,
        "last_login": user.last_login.isoformat() if user.last_login else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    })


@superadmin_bp.route("/users/search", methods=["GET"])
@require_superuser
def search_users():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"users": []})
    like = f"%{q}%"
    users = (
        User.query.join(Tenant, Tenant.id == User.tenant_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(db.or_(User.name.ilike(like), User.email.ilike(like)))
        .order_by(User.name.asc())
        .limit(50)
        .all()
    )
    return jsonify({"users": [
        {
            "id": u.id, "name": u.name, "email": u.email, "role": u.role,
            "must_change_password": u.must_change_password,
            "is_superuser": u.is_superuser, "is_active": u.is_active,
            "tenant_id": u.tenant_id,
            "tenant_name": u.tenant.name if u.tenant else None,
            "tenant_slug": u.tenant.slug if u.tenant else None,
            "tenant_status": u.tenant.status if u.tenant else None,
        }
        for u in users
    ]})


# ── Notas internas ──────────────────────────────────────────────────────────

@superadmin_bp.route("/tenants/<int:tenant_id>/notes", methods=["GET"])
@require_superuser
def list_notes(tenant_id):
    Tenant.query.get_or_404(tenant_id)
    notes = (
        TenantNote.query.filter_by(tenant_id=tenant_id)
        .order_by(TenantNote.created_at.desc()).all()
    )
    return jsonify({"notes": [_serialize_note(n) for n in notes]})


@superadmin_bp.route("/tenants/<int:tenant_id>/notes", methods=["POST"])
@require_superuser
def create_note(tenant_id):
    Tenant.query.get_or_404(tenant_id)
    data = TenantNoteSchema().load(request.get_json() or {})
    note = TenantNote(
        tenant_id=tenant_id, autor_id=g.current_user.id, texto=data["texto"],
    )
    db.session.add(note)
    db.session.commit()
    return jsonify(_serialize_note(note)), 201


@superadmin_bp.route("/notes/<int:note_id>", methods=["DELETE"])
@require_superuser
def delete_note(note_id):
    note = TenantNote.query.get_or_404(note_id)
    db.session.delete(note)
    db.session.commit()
    return jsonify({"message": "Nota eliminada"})


# ── Plans ───────────────────────────────────────────────────────────────────

PLAN_TIPOS = ("comercial", "asiento", "todos")


@superadmin_bp.route("/plans", methods=["GET"])
@require_superuser
def list_plans():
    """Planes que se le venden a una clínica.

    Los asientos adicionales (recepcionista, asistente) son también filas de
    `plans`, pero no son planes de la clínica: se piden aparte con
    `?tipo=asiento` y se administran en su propia pestaña. Por eso el default
    los excluye — así ni la tabla de planes ni los combos de "asignar plan"
    los ofrecen por error.
    """
    tipo = request.args.get("tipo", "comercial")
    if tipo not in PLAN_TIPOS:
        return jsonify({"error": f"tipo debe ser uno de: {', '.join(PLAN_TIPOS)}"}), 400

    q = Plan.query
    if tipo == "comercial":
        q = q.filter(Plan.addon_tipo.is_(None))
    elif tipo == "asiento":
        q = q.filter(Plan.addon_tipo.isnot(None))
    plans = q.order_by(Plan.precio_mensual.asc()).all()
    return jsonify({"plans": [_serialize_plan(p) for p in plans]})


@superadmin_bp.route("/tipos-usuario", methods=["GET"])
@require_superuser
def list_tipos_usuario():
    """Un renglón por tipo de usuario de pago, con su precio y su uso real.

    La fuente de los tipos es `ROLES_META` (código), no la tabla: un rol sin
    plan configurado aparece igual, con el precio en NULL, para que se note
    que falta darlo de alta en vez de desaparecer de la vista.
    """
    # Sin filtrar por `activo`: un tipo desactivado se sigue mostrando con su
    # plan, porque si desapareciera de la vista no habría forma de volver a
    # activarlo desde el panel. Si hubiera duplicados, gana el activo.
    planes = {}
    for p in Plan.query.filter(Plan.addon_tipo.isnot(None)).all():
        actual = planes.get(p.addon_tipo)
        if actual is None or (p.activo and not actual.activo):
            planes[p.addon_tipo] = p

    conteos = dict(
        db.session.query(
            AsientoRecepcionista.rol,
            func.count(AsientoRecepcionista.id),
        )
        .filter(AsientoRecepcionista.estado == ASIENTO_ACTIVA)
        .group_by(AsientoRecepcionista.rol)
        .all()
    )
    pendientes = dict(
        db.session.query(
            AsientoRecepcionista.rol,
            func.count(AsientoRecepcionista.id),
        )
        .filter(AsientoRecepcionista.estado == ASIENTO_PENDIENTE)
        .group_by(AsientoRecepcionista.rol)
        .all()
    )

    tipos = []
    for rol, meta in seats_service.ROLES_META.items():
        plan = planes.get(seats_service.ADDON_POR_ROL[rol])
        activos = conteos.get(rol, 0)
        precio = plan.precio_mensual if plan else None
        tipos.append({
            "rol": rol,
            "etiqueta": meta["etiqueta"],
            "descripcion_rol": meta["descripcion"],
            "plan_id": plan.id if plan else None,
            "nombre": plan.nombre if plan else None,
            "descripcion": plan.descripcion if plan else None,
            "precio_mensual": precio,
            "activo": bool(plan.activo) if plan else False,
            "clip_price_id": plan.clip_price_id if plan else None,
            "clip_subscription_link": plan.clip_subscription_link if plan else None,
            "clip_synced": bool(
                plan and plan.clip_price_id and plan.clip_subscription_link
            ),
            "asientos_activos": activos,
            "asientos_pendientes": pendientes.get(rol, 0),
            "ingreso_mensual": round(activos * (precio or 0), 2),
        })
    return jsonify({"tipos": tipos})


@superadmin_bp.route("/tipos-usuario/<rol>", methods=["POST"])
@require_superuser
def configurar_tipo_usuario(rol):
    """Da de alta el plan de cobro de un tipo de usuario que no lo tenía.

    Sin este plan `aprobar_asiento` falla y las solicitudes quedan atoradas sin
    salida desde el panel: el alta solo existía como `flask billing seed-addon`,
    que en un entorno desplegado no siempre está a la mano.
    """
    if rol not in seats_service.ROLES_META:
        return jsonify({"error": "Tipo de usuario desconocido"}), 404

    addon_tipo = seats_service.ADDON_POR_ROL[rol]
    if Plan.query.filter_by(addon_tipo=addon_tipo).first():
        return jsonify({"error": "Este tipo de usuario ya está configurado"}), 409

    data = PlanSchema().load(request.get_json() or {})
    nombre = data["nombre"]

    # `plans.nombre` es único. Un plan suelto con ese nombre suele ser el mismo
    # asiento creado a mano desde la pantalla de planes (que no puede escribir
    # addon_tipo): se adopta en vez de chocar y dejar al super-admin sin salida.
    plan = Plan.query.filter_by(nombre=nombre).first()
    if plan and plan.addon_tipo:
        return jsonify({"error": "Ese nombre ya lo usa otro tipo de usuario"}), 409
    if plan and Subscription.query.filter_by(plan_id=plan.id).first():
        return jsonify({
            "error": "Ya existe un plan con ese nombre y tiene clínicas suscritas. "
                     "Usa otro nombre."
        }), 409

    if plan is None:
        plan = Plan(nombre=nombre)
        db.session.add(plan)

    plan.addon_tipo = addon_tipo
    plan.precio_mensual = data["precio_mensual"]
    plan.descripcion = data.get("descripcion") or seats_service.ROLES_META[rol]["etiqueta"]
    plan.activo = True
    plan.publico = False
    plan.modulos = []
    plan.es_temporal = False
    plan.dias_expiracion = None
    plan.cupo_maximo = None
    plan.fecha_inicio_promo = None
    plan.fecha_fin_promo = None
    plan.codigo_invitacion = None
    plan.clip_price_id = None
    plan.clip_subscription_link = None
    db.session.flush()

    sync_warning = None
    try:
        _sync_plan_to_clip(plan, request.host_url.rstrip("/"))
    except ClipAPIError as e:
        current_app.logger.warning("Clip price sync failed for addon %s: %s", rol, e)
        sync_warning = ("Tipo configurado, pero no se pudo sincronizar con Clip. "
                        "Usa el botón de Clip en el renglón.")

    log_admin_action("plan.addon_configure", target_type="plan", target_id=plan.id,
                     summary=f"Configuró el tipo de usuario {rol}")
    db.session.commit()
    body = _serialize_plan(plan)
    body["rol"] = rol
    if sync_warning:
        body["sync_warning"] = sync_warning
    return jsonify(body), 201


def _sync_plan_to_clip(plan, app_base_url):
    """Create a recurring price in Clip for this plan and store the id + link.

    Idempotent: if plan already has clip_price_id, no-op.
    Skips trial plans and free plans (precio_mensual <= 0).

    Raises ClipAPIError on failure. Caller decides whether to fail or just log.
    """
    from app.clip.service import create_price

    # Los planes principales se cobran con checkout de monto variable. Solo los
    # addons heredados conservan un precio recurrente independiente.
    if not plan.addon_tipo or plan.es_temporal or plan.precio_mensual <= 0:
        return False
    if plan.clip_price_id and plan.clip_subscription_link:
        return False

    # `or` encadenado: APP_BASE_URL puede existir con valor None; un base vacío
    # mandaría URLs relativas rotas a Clip, así que caemos al dominio de producción.
    base = (app_base_url or current_app.config.get("APP_BASE_URL")
            or "http://www.dentalplanning.mx").rstrip("/")
    result = create_price(
        name=plan.nombre,
        description=plan.descripcion or plan.nombre,
        amount=plan.precio_mensual,
        webhook_url=f"{base}/api/v1/clip/webhook",
        success_url=f"{base}/registro-exitoso",
        error_url=f"{base}/registro-error",
        default_url=f"{base}/registro-exitoso",
        anchor_on_first_payment=True,
        grace_period_days=current_app.config.get("BILLING_GRACE_DAYS", 3),
    )
    plan.clip_price_id = result.get("id", "")
    plan.clip_subscription_link = (result.get("recurring") or {}).get("subscription_link", "")
    return True


@superadmin_bp.route("/plans", methods=["POST"])
@require_superuser
def create_plan():
    data = PlanSchema().load(request.get_json() or {})
    if Plan.query.filter_by(nombre=data["nombre"]).first():
        return jsonify({"error": "Ya existe un plan con ese nombre"}), 409
    p = Plan(**data)
    db.session.add(p)
    db.session.flush()

    base_url = request.host_url.rstrip("/")
    sync_warning = None
    try:
        _sync_plan_to_clip(p, base_url)
    except ClipAPIError as e:
        current_app.logger.warning("Clip price sync failed for new plan %s: %s", p.nombre, e)
        sync_warning = "Plan creado, pero no se pudo sincronizar con Clip. Usa el botón 'Sincronizar con Clip' después."

    log_admin_action("plan.create", target_type="plan", target_id=p.id,
                     summary=f"Creó el plan {p.nombre}")
    db.session.commit()
    body = _serialize_plan(p)
    if sync_warning:
        body["sync_warning"] = sync_warning
    return jsonify(body), 201


@superadmin_bp.route("/plans/<int:plan_id>", methods=["PUT"])
@require_superuser
def update_plan(plan_id):
    p = Plan.query.get_or_404(plan_id)
    data = PlanSchema().load(request.get_json() or {})
    other = Plan.query.filter(Plan.nombre == data["nombre"], Plan.id != plan_id).first()
    if other:
        return jsonify({"error": "Ya existe un plan con ese nombre"}), 409

    price_changed = (
        "precio_mensual" in data and data["precio_mensual"] != p.precio_mensual
    )
    es_temporal_changed = (
        "es_temporal" in data and bool(data["es_temporal"]) != bool(p.es_temporal)
    )

    for k, v in data.items():
        setattr(p, k, v)

    # Un asiento adicional no es un plan de clínica: no sale en el catálogo
    # público, no lleva módulos, vigencia ni promociones. La pestaña "Usuarios
    # adicionales" manda un body corto y PlanSchema rellena el resto con sus
    # defaults (publico=True entre ellos), así que el candado va aquí.
    if p.addon_tipo:
        p.publico = False
        p.modulos = []
        p.es_temporal = False
        p.dias_expiracion = None
        p.cupo_maximo = None
        p.fecha_inicio_promo = None
        p.fecha_fin_promo = None
        p.codigo_invitacion = None

    sync_warning = None
    # If price or es_temporal changed, the Clip price is stale. We can't update
    # /prices/{id} via API (no PUT documented), so we clear it and re-create.
    if (price_changed or es_temporal_changed) and p.clip_price_id:
        current_app.logger.info(
            "Plan %s changed price/temporality; clearing stale Clip price %s",
            p.nombre, p.clip_price_id,
        )
        p.clip_price_id = None
        p.clip_subscription_link = None

    base_url = request.host_url.rstrip("/")
    try:
        _sync_plan_to_clip(p, base_url)
    except ClipAPIError as e:
        current_app.logger.warning("Clip price sync failed for plan %s: %s", p.nombre, e)
        sync_warning = "Plan actualizado, pero no se pudo sincronizar con Clip."

    log_admin_action("plan.update", target_type="plan", target_id=p.id,
                     summary=f"Editó el plan {p.nombre}")
    db.session.commit()
    body = _serialize_plan(p)
    if sync_warning:
        body["sync_warning"] = sync_warning
    return jsonify(body)


@superadmin_bp.route("/plans/<int:plan_id>/sync-clip", methods=["POST"])
@require_superuser
def sync_plan_clip(plan_id):
    """Force re-sync of a single plan to Clip (creates a new /prices entry)."""
    p = Plan.query.get_or_404(plan_id)
    if p.es_temporal or p.precio_mensual <= 0:
        return jsonify({"error": "Solo planes de paga no temporales pueden sincronizarse"}), 400

    p.clip_price_id = None
    p.clip_subscription_link = None
    base_url = request.host_url.rstrip("/")
    try:
        _sync_plan_to_clip(p, base_url)
    except ClipAPIError as e:
        db.session.rollback()
        return jsonify({"error": f"Clip API: {e}"}), 502

    db.session.commit()
    return jsonify(_serialize_plan(p))


@superadmin_bp.route("/plans/sync-clip", methods=["POST"])
@require_superuser
def sync_all_plans_clip():
    """Bulk sync: create Clip prices for all paid non-trial plans missing one."""
    base_url = request.host_url.rstrip("/")
    candidates = Plan.query.filter(
        Plan.activo.is_(True),
        Plan.es_temporal.is_(False),
        Plan.precio_mensual > 0,
        db.or_(Plan.clip_price_id.is_(None), Plan.clip_price_id == ""),
    ).all()

    synced = []
    skipped = []
    errors = []

    for p in candidates:
        try:
            did = _sync_plan_to_clip(p, base_url)
            if did:
                synced.append({"id": p.id, "nombre": p.nombre, "clip_price_id": p.clip_price_id})
            else:
                skipped.append({"id": p.id, "nombre": p.nombre, "reason": "already synced"})
        except ClipAPIError as e:
            errors.append({"id": p.id, "nombre": p.nombre, "error": str(e)})

    db.session.commit()
    return jsonify({"synced": synced, "skipped": skipped, "errors": errors,
                    "total_candidates": len(candidates)})


# ── Vencimientos (tenants que pagan por transferencia) ─────────────────────

@superadmin_bp.route("/vencimientos", methods=["GET"])
@require_superuser
def list_vencimientos():
    data = agrupar_vencimientos(get_today())
    data["bancarios_configurados"] = bool(texto_datos_bancarios())
    return jsonify(data)


@superadmin_bp.route("/vencimientos/<int:sub_id>/whatsapp", methods=["POST"])
@require_superuser
def vencimiento_whatsapp(sub_id):
    sub = db.session.get(Subscription, sub_id)
    if not sub or not sub.tenant or not sub.proximo_cobro:
        return jsonify({"error": "Suscripción no encontrada"}), 404
    url = url_whatsapp(sub, get_today())
    if not url:
        return jsonify({
            "error": "La clínica no tiene un teléfono válido. Agrégalo en la pestaña General."
        }), 400
    db.session.add(RecordatorioCobro(
        tenant_id=sub.tenant_id, subscription_id=sub.id, ciclo=sub.proximo_cobro,
        tipo=RECORDATORIO_WHATSAPP, canal=CANAL_WHATSAPP, origen=ORIGEN_MANUAL,
        destinatario=normalizar_telefono(sub.tenant.contact_phone),
        enviado_por_id=g.current_user.id,
    ))
    log_admin_action("vencimiento.whatsapp", target_type="subscription", target_id=sub.id,
                     tenant_id=sub.tenant_id, summary="Abrió recordatorio por WhatsApp")
    db.session.commit()
    return jsonify({"url": url})


@superadmin_bp.route("/vencimientos/<int:sub_id>/correo", methods=["POST"])
@require_superuser
def vencimiento_correo(sub_id):
    sub = db.session.get(Subscription, sub_id)
    if not sub or not sub.tenant:
        return jsonify({"error": "Suscripción no encontrada"}), 404
    if not sub.proximo_cobro:
        return jsonify({"error": "La suscripción no tiene fecha de cobro"}), 400
    today = get_today()
    tipo = recordatorios_svc.tipo_pendiente(sub, today) or RECORDATORIO_PREVIO
    ok = recordatorios_svc.enviar_recordatorio(
        sub, tipo, today, origen=ORIGEN_MANUAL, enviado_por_id=g.current_user.id,
    )
    if not ok:
        db.session.rollback()
        return jsonify({
            "error": "No se pudo enviar el correo: revisa el email de contacto y la configuración SMTP."
        }), 502
    log_admin_action("vencimiento.correo", target_type="subscription", target_id=sub.id,
                     tenant_id=sub.tenant_id, summary=f"Envió recordatorio de cobro ({tipo})")
    db.session.commit()
    return jsonify({"ok": True, "tipo": tipo})


@superadmin_bp.route("/vencimientos/enviar-pendientes", methods=["POST"])
@require_superuser
def vencimientos_enviar_pendientes():
    res = recordatorios_svc.enviar_recordatorios_pendientes(get_today())
    return jsonify({
        "enviados": len(res["enviados"]),
        "omitidos": len(res["omitidos"]),
        "resumen_enviado": res["resumen_enviado"],
    })


@superadmin_bp.route("/tenants/<int:tenant_id>/subscription/metodo-pago", methods=["PUT"])
@require_superuser
def update_metodo_pago(tenant_id):
    sub = Subscription.query.filter_by(tenant_id=tenant_id).first()
    if not sub:
        return jsonify({"error": "La clínica no tiene suscripción"}), 404
    data = MetodoPagoSchema().load(request.get_json() or {})
    anterior = sub.metodo_pago
    sub.metodo_pago = data["metodo_pago"]
    log_admin_action("subscription.metodo_pago", target_type="subscription",
                     target_id=sub.id, tenant_id=tenant_id,
                     summary=f"Método de pago: {anterior} → {sub.metodo_pago}",
                     details={"antes": anterior, "despues": sub.metodo_pago})
    db.session.commit()
    return jsonify(_serialize_subscription(sub))


# ── Subscriptions ───────────────────────────────────────────────────────────

@superadmin_bp.route("/subscriptions", methods=["GET"])
@require_superuser
def list_subscriptions():
    subs = (
        Subscription.query.join(Tenant)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .order_by(Subscription.proximo_cobro.is_(None), Subscription.proximo_cobro.asc())
        .all()
    )
    out = []
    for s in subs:
        d = _serialize_subscription(s)
        d["tenant_name"] = s.tenant.name if s.tenant else None
        d["tenant_status"] = s.tenant.status if s.tenant else None
        out.append(d)
    return jsonify({"subscriptions": out})


@superadmin_bp.route("/subscriptions/<int:sub_id>", methods=["PUT"])
@require_superuser
def update_subscription(sub_id):
    s = Subscription.query.get_or_404(sub_id)
    data = SubscriptionUpdateSchema().load(request.get_json() or {})
    if "plan_id" in data:
        plan = Plan.query.get(data["plan_id"])
        if not plan:
            return jsonify({"error": "Plan inválido"}), 400
        s.tenant.plan = plan.nombre
    for k, v in data.items():
        setattr(s, k, v)
    log_admin_action("subscription.update", target_type="subscription",
                     target_id=s.id, tenant_id=s.tenant_id,
                     summary="Actualizó la suscripción",
                     details={"estado": data.get("estado"), "plan_id": data.get("plan_id")})
    db.session.commit()
    return jsonify(_serialize_subscription(s))


@superadmin_bp.route("/tenants/<int:tenant_id>/subscription/fecha-cobro", methods=["PUT"])
@require_superuser
def update_fecha_cobro(tenant_id):
    """Corrige manualmente la fecha de próximo cobro de una suscripción.

    No toca el plan ni la fecha de inicio. Si la nueva fecha es futura y la
    cuenta estaba pendiente de pago (vencida/gracia), la reactiva.
    """
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400

    sub = Subscription.query.filter_by(tenant_id=t.id).first()
    if not sub:
        return jsonify({"error": "El tenant no tiene una suscripción"}), 400

    data = FechaCobroSchema().load(request.get_json() or {})
    proximo = data["proximo_cobro"]
    sub.proximo_cobro = proximo
    sub.grace_expires_at = _grace_after(proximo)

    # Reactivar si la fecha corregida es futura y estaba pendiente de pago.
    reactivada = False
    if proximo > get_today() and sub.estado in (SUBSCRIPTION_VENCIDA, SUBSCRIPTION_GRACIA):
        sub.estado = SUBSCRIPTION_ACTIVA
        reactivada = True
        if not t.is_active:
            t.status = TENANT_STATUS_ACTIVE
            t.is_active = True
            if not t.approved_at:
                t.approved_at = datetime.now(timezone.utc)
                t.approved_by_id = g.current_user.id

    log_admin_action("subscription.update_fecha_cobro", target_type="subscription",
                     target_id=sub.id, tenant_id=t.id,
                     summary=f"Corrigió el próximo cobro a {proximo.isoformat()}",
                     details={"proximo_cobro": proximo.isoformat(), "reactivada": reactivada})
    db.session.commit()

    out = _serialize_tenant(t, with_counts=True)
    out["subscription"] = _serialize_subscription(sub)
    return jsonify(out)


@superadmin_bp.route("/tenants/<int:tenant_id>/cambio-plan", methods=["POST"])
@require_superuser
def cambio_plan(tenant_id):
    """Mueve la clínica entre planes de pago.

    - Plan más caro (upgrade): se aplica de inmediato conservando el aniversario
      de cobro y se registra el pago de la diferencia mensual.
    - Plan más barato (downgrade): no se cobra nada y el cambio queda programado
      para cuando termine el periodo ya pagado.
    """
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400

    sub = Subscription.query.filter_by(tenant_id=t.id).first()
    if not sub:
        return jsonify({"error": "El tenant no tiene una suscripción"}), 400

    data = CambioPlanSchema().load(request.get_json() or {})
    plan = db.session.get(Plan, data["plan_id"])
    if not plan or not plan.activo or plan.addon_tipo:
        return jsonify({"error": "Plan inválido o inactivo"}), 400
    if not es_plan_de_pago(sub.plan) or not es_plan_de_pago(plan):
        return jsonify({
            "error": "Ambos planes deben ser de pago. Usa 'Cambiar plan' para "
                     "planes free o temporales."
        }), 400

    actual = float(sub.plan.precio_mensual)
    nuevo = float(plan.precio_mensual)
    if nuevo == actual:
        return jsonify({"error": "El plan destino cuesta lo mismo que el actual"}), 400

    payment = None
    if nuevo > actual:
        diferencia = round(nuevo - actual, 2)
        plan_previo = sub.plan.nombre
        sub.plan_id = plan.id           # conserva inicio y proximo_cobro
        t.plan = plan.nombre
        # Un upgrade deja sin efecto cualquier downgrade agendado.
        sub.plan_programado_id = None
        sub.plan_programado_desde = None
        payment = Payment(
            tenant_id=t.id,
            subscription_id=sub.id,
            fecha=get_today(),
            monto=diferencia,
            metodo=data.get("metodo") or "transferencia",
            periodo_inicio=get_today(),
            # periodo_fin en None a propósito: la ruta de pagos mueve
            # proximo_cobro cuando hay periodo_fin y aquí debe conservarse.
            periodo_fin=None,
            comentarios=data.get("comentarios")
            or f"Upgrade de {plan_previo} a {plan.nombre} — diferencia",
            registrado_por_id=g.current_user.id,
        )
        db.session.add(payment)
        db.session.flush()
        log_admin_action("subscription.upgrade", target_type="subscription",
                         target_id=sub.id, tenant_id=t.id,
                         summary=f"Upgrade a {plan.nombre}, diferencia {diferencia}",
                         details={"plan_id": plan.id, "diferencia": diferencia})
    else:
        sub.plan_programado_id = plan.id
        sub.plan_programado_desde = sub.proximo_cobro
        log_admin_action("subscription.downgrade_programado",
                         target_type="subscription", target_id=sub.id, tenant_id=t.id,
                         summary=f"Downgrade a {plan.nombre} programado",
                         details={
                             "plan_id": plan.id,
                             "desde": sub.plan_programado_desde.isoformat()
                             if sub.plan_programado_desde else None,
                         })

    db.session.commit()
    out = _serialize_tenant(t, with_counts=True)
    out["subscription"] = _serialize_subscription(sub)
    out["payment"] = _serialize_payment(payment) if payment else None
    return jsonify(out)


@superadmin_bp.route("/tenants/<int:tenant_id>/plan-programado", methods=["DELETE"])
@require_superuser
def cancelar_plan_programado(tenant_id):
    """Cancela un cambio de plan agendado que aún no se aplica."""
    t = Tenant.query.get_or_404(tenant_id)
    sub = Subscription.query.filter_by(tenant_id=t.id).first()
    if not sub:
        return jsonify({"error": "El tenant no tiene una suscripción"}), 400
    if not sub.plan_programado_id:
        return jsonify({"error": "No hay un cambio de plan programado"}), 400

    sub.plan_programado_id = None
    sub.plan_programado_desde = None
    log_admin_action("subscription.cancel_plan_programado",
                     target_type="subscription", target_id=sub.id, tenant_id=t.id,
                     summary="Canceló el cambio de plan programado")
    db.session.commit()
    out = _serialize_tenant(t, with_counts=True)
    out["subscription"] = _serialize_subscription(sub)
    return jsonify(out)


@superadmin_bp.route("/tenants/<int:tenant_id>/assign-plan", methods=["POST"])
@require_superuser
def assign_plan(tenant_id):
    """Assign or change a plan for any tenant (cash/manual payment flow).

    Creates the subscription as 'vencida' if none exists — the account is only
    activated when a payment is explicitly registered via POST /payments.
    If a subscription already exists, only the plan (and optional dates) are updated.
    """
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400

    data = AssignPlanSchema().load(request.get_json() or {})
    plan = Plan.query.get(data["plan_id"])
    if not plan or not plan.activo:
        return jsonify({"error": "Plan inválido o inactivo"}), 400

    sub = Subscription.query.filter_by(tenant_id=t.id).first()

    # Upgrade entre planes de pago: conservar el aniversario de cobro original
    # en vez de reiniciar el ciclo desde la fecha del cambio. El resto de casos
    # (nueva suscripción, free→pago, pago→free/trial) reinicia como siempre.
    if sub and es_plan_de_pago(sub.plan) and es_plan_de_pago(plan):
        inicio = sub.inicio
        proximo = sub.proximo_cobro or _compute_proximo_cobro(plan, inicio)
    else:
        inicio = data.get("inicio") or date.today()
        proximo = data.get("proximo_cobro") or _compute_proximo_cobro(plan, inicio)

    if sub:
        sub.plan_id = plan.id
        sub.inicio = inicio
        sub.proximo_cobro = proximo
        sub.grace_expires_at = _grace_after(proximo)
    else:
        sub = Subscription(
            tenant_id=t.id,
            plan_id=plan.id,
            inicio=inicio,
            proximo_cobro=proximo,
            grace_expires_at=_grace_after(proximo),
            estado=SUBSCRIPTION_VENCIDA,
        )
        db.session.add(sub)

    t.plan = plan.nombre

    # Free plans and trial plans activate immediately — no payment required.
    # Paid plans stay 'vencida' until a payment is registered.
    is_free_or_trial = plan.precio_mensual <= 0 or plan.es_temporal
    if is_free_or_trial:
        sub.estado = SUBSCRIPTION_ACTIVA
        if not t.is_active:
            t.status = TENANT_STATUS_ACTIVE
            t.is_active = True
            if not t.approved_at:
                t.approved_at = datetime.now(timezone.utc)
                t.approved_by_id = g.current_user.id

    db.session.flush()
    log_admin_action("subscription.assign_plan", target_type="subscription",
                     target_id=sub.id, tenant_id=t.id,
                     summary=f"Asignó/cambió el plan a {plan.nombre}")
    db.session.commit()

    out = _serialize_tenant(t, with_counts=True)
    out["subscription"] = _serialize_subscription(sub)
    return jsonify(out)


# ── Payments ────────────────────────────────────────────────────────────────

def _query_payments(args):
    """Aplica filtros (tenant_id, desde, hasta, metodo, clip_status) a los pagos.
    Usado por la ruta JSON y por el export CSV."""
    q = Payment.query.join(Tenant).filter(Tenant.slug != SYSTEM_TENANT_SLUG)
    tenant_id = args.get("tenant_id")
    if tenant_id:
        q = q.filter(Payment.tenant_id == int(tenant_id))
    desde = args.get("desde")
    if desde:
        q = q.filter(Payment.fecha >= desde)
    hasta = args.get("hasta")
    if hasta:
        q = q.filter(Payment.fecha <= hasta)
    metodo = args.get("metodo")
    if metodo:
        q = q.filter(Payment.metodo == metodo)
    clip_status = args.get("clip_status")
    if clip_status:
        q = q.filter(Payment.clip_status == clip_status)
    return q.order_by(Payment.fecha.desc()).all()


@superadmin_bp.route("/payments", methods=["GET"])
@require_superuser
def list_payments():
    payments = _query_payments(request.args)
    out = []
    for p in payments:
        d = _serialize_payment(p)
        d["tenant_name"] = p.tenant.name if p.tenant else None
        out.append(d)
    tenant_id = request.args.get("tenant_id")
    monthly_charge = None
    if tenant_id:
        monthly_charge = _monthly_charge_summary(int(tenant_id))
    return jsonify({"payments": out, "monthly_charge": monthly_charge})


@superadmin_bp.route("/payments", methods=["POST"])
@require_superuser
def create_payment():
    data = PaymentSchema().load(request.get_json() or {})
    tenant = db.session.get(Tenant, data["tenant_id"])
    if not tenant or tenant.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant inválido"}), 400

    sub_id = data.get("subscription_id")
    if sub_id:
        sub = Subscription.query.get(sub_id)
        if not sub or sub.tenant_id != tenant.id:
            return jsonify({"error": "Suscripción no pertenece al tenant"}), 400
    else:
        sub = Subscription.query.filter_by(tenant_id=tenant.id).first()

    # Red de seguridad: al mover dinero materializamos un downgrade ya vencido
    # para que el corte se calcule con el plan correcto.
    if sub:
        aplicar_plan_programado(sub)

    pending_payment_id = data.get("pending_payment_id")
    billing_cycle_date = data.get("billing_cycle_date")
    if pending_payment_id or billing_cycle_date:
        if (data.get("metodo") or "transferencia") == "clip":
            return jsonify({
                "error": "Los pagos por Clip se concilian con su webhook; "
                         "selecciona un método manual."
            }), 400
        payment = None
        created = False

        if pending_payment_id:
            payment = db.session.get(Payment, pending_payment_id)
            if (
                not payment
                or payment.tenant_id != tenant.id
                or not payment.billing_cycle_date
            ):
                return jsonify({"error": "Corte mensual inválido"}), 400
            if payment.clip_status == "PAID":
                return jsonify({"error": "Este corte mensual ya está pagado"}), 409
            if payment.subscription_id:
                payment_sub = db.session.get(Subscription, payment.subscription_id)
                if payment_sub and payment_sub.tenant_id == tenant.id:
                    sub = payment_sub
            expected_amount = float(payment.monto or 0)
        else:
            if not sub or not sub.plan:
                return jsonify({"error": "Tenant no tiene una suscripción válida"}), 400
            if sub.proximo_cobro != billing_cycle_date:
                return jsonify({
                    "error": "La fecha no corresponde al próximo corte de la suscripción"
                }), 409
            if billing_cycle_date > get_today():
                return jsonify({
                    "error": "El corte mensual todavía no puede marcarse como pagado"
                }), 409
            existing = Payment.query.filter_by(
                tenant_id=tenant.id, billing_cycle_date=billing_cycle_date
            ).first()
            if existing:
                return jsonify({
                    "error": "El corte ya existe; actualiza la pantalla para liquidarlo"
                }), 409

            detail = calculate_variable_breakdown(sub, billing_cycle_date)
            expected_amount = float(detail["total"])
            if abs(float(data["monto"]) - expected_amount) > 0.009:
                return jsonify({
                    "error": f"El monto debe coincidir con el total del corte: "
                             f"${expected_amount:.2f}"
                }), 400
            next_cycle = add_one_month(billing_cycle_date)
            payment = Payment(
                tenant_id=tenant.id,
                subscription_id=sub.id,
                fecha=data["fecha"],
                monto=expected_amount,
                metodo=data.get("metodo") or "transferencia",
                periodo_inicio=billing_cycle_date,
                periodo_fin=next_cycle - timedelta(days=1),
                comentarios=(
                    f"Corte manual {billing_cycle_date.isoformat()} — "
                    f"{detail['stamp_count']} timbres"
                ),
                registrado_por_id=g.current_user.id,
                clip_status="PENDING",
                billing_cycle_date=billing_cycle_date,
                due_date=_grace_after(billing_cycle_date),
                plan_amount=detail["plan_amount"],
                invoice_base_fee=detail["invoice_base_fee"],
                stamp_count=detail["stamp_count"],
                stamp_unit_price=detail["stamp_unit_price"],
                stamp_amount=detail["stamp_amount"],
            )
            db.session.add(payment)
            if detail["config"]:
                detail["config"].facturacion_cargo_pendiente = False
            created = True

        if abs(float(data["monto"]) - expected_amount) > 0.009:
            return jsonify({
                "error": f"El monto debe coincidir con el total del corte: ${expected_amount:.2f}"
            }), 400

        try:
            _settle_variable_payment(payment, sub, tenant, data)
        except ValueError as exc:
            db.session.rollback()
            return jsonify({"error": str(exc)}), 400
        db.session.flush()
        log_admin_action(
            "payment.manual_settle",
            target_type="payment",
            target_id=payment.id,
            tenant_id=tenant.id,
            summary=f"Marcó manualmente el corte por {payment.monto}",
            details={
                "monto": payment.monto,
                "metodo": payment.metodo,
                "billing_cycle_date": payment.billing_cycle_date.isoformat(),
                "created": created,
                "proximo_cobro": (
                    sub.proximo_cobro.isoformat()
                    if sub and sub.proximo_cobro else None
                ),
                "proximo_cobro_manual": bool(data.get("proximo_cobro")),
            },
        )
        db.session.commit()
        body = _serialize_payment(payment)
        body["settled_variable_charge"] = True
        return jsonify(body), (201 if created else 200)

    payment = Payment(
        tenant_id=data["tenant_id"],
        subscription_id=sub.id if sub else None,
        fecha=data["fecha"],
        monto=data["monto"],
        metodo=data.get("metodo") or "transferencia",
        periodo_inicio=data.get("periodo_inicio"),
        periodo_fin=data.get("periodo_fin"),
        comentarios=data.get("comentarios"),
        registrado_por_id=g.current_user.id,
    )
    db.session.add(payment)
    db.session.flush()
    log_admin_action("payment.create", target_type="payment", target_id=payment.id,
                     tenant_id=tenant.id,
                     summary=f"Registró un pago de {data['monto']} ({payment.metodo})",
                     details={"monto": data["monto"], "metodo": payment.metodo})

    if sub and data.get("periodo_fin"):
        sub.proximo_cobro = data["periodo_fin"] + timedelta(days=1)
        sub.grace_expires_at = _grace_after(sub.proximo_cobro)
        sub.estado = SUBSCRIPTION_ACTIVA
        # Activate the tenant so billing reminders and module access work
        if tenant.status != TENANT_STATUS_ACTIVE:
            tenant.status = TENANT_STATUS_ACTIVE
            tenant.is_active = True
            if not tenant.approved_at:
                tenant.approved_at = datetime.now(timezone.utc)
                tenant.approved_by_id = g.current_user.id

    db.session.commit()
    return jsonify(_serialize_payment(payment)), 201


@superadmin_bp.route("/payments/<int:payment_id>", methods=["DELETE"])
@require_superuser
def delete_payment(payment_id):
    p = Payment.query.get_or_404(payment_id)
    log_admin_action("payment.delete", target_type="payment", target_id=p.id,
                     tenant_id=p.tenant_id, summary=f"Eliminó un pago de {p.monto}")
    db.session.delete(p)
    db.session.commit()
    return jsonify({"message": "Pago eliminado"})


@superadmin_bp.route("/payments/sync-clip", methods=["POST"])
@require_superuser
def sync_clip_payments():
    """Cross-check PENDING Clip payments by querying their subscription/invoice in Clip.

    For each local Payment with metodo='clip' and clip_status != 'PAID',
    look up its subscription in Clip and reconcile invoice statuses.
    Used as a fallback when webhooks were missed.
    """
    from app.clip.service import get_checkout_status, get_invoice

    pending = Payment.query.filter(
        Payment.metodo == "clip",
        Payment.clip_payment_id.isnot(None),
        Payment.clip_payment_id != "",
        db.or_(Payment.clip_status != "PAID", Payment.clip_status.is_(None)),
    ).all()

    updated = []
    errors = []
    unchanged = 0

    for p in pending:
        try:
            detail = (
                get_checkout_status(p.clip_payment_id)
                if p.billing_cycle_date
                else get_invoice(p.clip_payment_id)
            )
        except ClipAPIError as e:
            errors.append({"payment_id": p.id, "error": str(e)})
            continue
        if not detail:
            errors.append({"payment_id": p.id, "error": "payment not found in Clip"})
            continue

        clip_status = (
            detail.get("resource_status")
            or detail.get("payment_status")
            or detail.get("status")
            or ""
        ).upper()
        old_status = p.clip_status

        if clip_status in ("PAID", "COMPLETED", "CHECKOUT_COMPLETED"):
            p.clip_status = "PAID"
            p.paid_at = datetime.now(timezone.utc)
            if p.subscription_id:
                sub = db.session.get(Subscription, p.subscription_id)
                if sub:
                    sub.estado = SUBSCRIPTION_ACTIVA
                    sub.grace_expires_at = None
                    if p.billing_cycle_date:
                        sub.proximo_cobro = add_one_month(p.billing_cycle_date)
                    elif p.periodo_fin:
                        sub.proximo_cobro = p.periodo_fin + timedelta(days=1)
            tenant = db.session.get(Tenant, p.tenant_id)
            if tenant and tenant.status != TENANT_STATUS_ACTIVE:
                tenant.status = TENANT_STATUS_ACTIVE
                tenant.is_active = True
            updated.append({"payment_id": p.id, "from": old_status, "to": "PAID"})
        elif clip_status in ("FAILED", "OVERDUE"):
            new_local = clip_status
            if old_status != new_local:
                p.clip_status = new_local
                updated.append({"payment_id": p.id, "from": old_status, "to": new_local})
            else:
                unchanged += 1
        else:
            unchanged += 1

    db.session.commit()
    return jsonify({
        "checked": len(pending),
        "updated": updated,
        "unchanged": unchanged,
        "errors": errors,
    })


# ── Clip charge ────────────────────────────────────────────────────────────

@superadmin_bp.route("/tenants/<int:tenant_id>/charge", methods=["POST"])
@require_superuser
def charge_tenant(tenant_id):
    t = Tenant.query.get_or_404(tenant_id)
    if t.slug == SYSTEM_TENANT_SLUG:
        return jsonify({"error": "Tenant del sistema"}), 400

    sub = Subscription.query.filter_by(tenant_id=t.id).first()
    if not sub:
        return jsonify({"error": "Tenant no tiene suscripción"}), 400

    if not sub.plan:
        return jsonify({"error": "Plan no encontrado"}), 400

    today = get_today()
    if sub.proximo_cobro and sub.proximo_cobro > today:
        return jsonify({
            "error": f"El siguiente corte corresponde al {sub.proximo_cobro.isoformat()}."
        }), 409
    cycle_date = sub.proximo_cobro or today

    try:
        payment, created = create_variable_charge(
            sub,
            cycle_date=cycle_date,
            registered_by_id=g.current_user.id,
            base_url=request.host_url.rstrip("/"),
        )
    except ClipAPIError as e:
        return jsonify({"error": str(e)}), 502
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    db.session.flush()
    if created:
        log_admin_action(
            "payment.charge_clip",
            target_type="tenant",
            target_id=t.id,
            tenant_id=t.id,
            summary=f"Generó cobro variable Clip por {payment.monto}",
        )
    db.session.commit()

    return jsonify({
        "clip_url": payment.clip_payment_url,
        "clip_payment_id": payment.clip_payment_id,
        "payment": _serialize_payment(payment),
        "created": created,
    }), (201 if created else 200)


# ── Stats ───────────────────────────────────────────────────────────────────

@superadmin_bp.route("/stats/overview", methods=["GET"])
@require_superuser
def stats_overview():
    base = _exclude_system(Tenant.query)
    total = base.count()
    activos = base.filter(Tenant.status == TENANT_STATUS_ACTIVE).count()
    pendientes = base.filter(Tenant.status == TENANT_STATUS_PENDING).count()
    suspendidos = base.filter(Tenant.status == TENANT_STATUS_SUSPENDED).count()
    rechazados = base.filter(Tenant.status == TENANT_STATUS_REJECTED).count()

    total_users = (
        db.session.query(func.count(User.id))
        .join(Tenant, Tenant.id == User.tenant_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .scalar() or 0
    )

    today = date.today()
    inicio_mes = date(today.year, today.month, 1)
    nuevos_mes = base.filter(Tenant.created_at >= inicio_mes).count()

    en_gracia = (
        Subscription.query.join(Tenant)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(Subscription.estado == SUBSCRIPTION_GRACIA)
        .count()
    )

    en_mora = (
        Subscription.query.join(Tenant)
        .join(Plan, Plan.id == Subscription.plan_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(_filtro_plan_de_pago())
        .filter(Subscription.estado == SUBSCRIPTION_ACTIVA)
        .filter(Subscription.proximo_cobro.isnot(None))
        .filter(Subscription.proximo_cobro < today)
        .count()
    )

    # El mes anterior se deriva restando un día al primero de este mes, lo que
    # cruza el año correctamente sin aritmética de meses.
    fin_mes_anterior = inicio_mes - timedelta(days=1)
    inicio_mes_anterior = date(fin_mes_anterior.year, fin_mes_anterior.month, 1)

    total_mes_anterior = base.filter(Tenant.created_at < inicio_mes).count()

    # Compara la MISMA ventana transcurrida del mes anterior: el día 8 de este
    # mes se compara contra los primeros 8 días del anterior. Sin esto, un mes
    # recién empezado siempre parece una caída frente a uno completo.
    dias_transcurridos = (today - inicio_mes).days + 1
    fin_ventana_anterior = min(
        inicio_mes_anterior + timedelta(days=dias_transcurridos),
        inicio_mes,
    )
    nuevos_mes_anterior = base.filter(
        Tenant.created_at >= inicio_mes_anterior,
        Tenant.created_at < fin_ventana_anterior,
    ).count()

    subs_by_plan = (
        db.session.query(Plan.nombre, func.count(Subscription.id))
        .join(Subscription, Subscription.plan_id == Plan.id)
        .join(Tenant, Tenant.id == Subscription.tenant_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .group_by(Plan.nombre)
        .all()
    )

    por_cobrar = agrupar_vencimientos(get_today())["resumen"]

    return jsonify({
        "total_tenants": total,
        "activos": activos,
        "pendientes": pendientes,
        "suspendidos": suspendidos,
        "rechazados": rechazados,
        "total_users": int(total_users),
        "nuevos_este_mes": nuevos_mes,
        "en_gracia": en_gracia,
        "en_mora": en_mora,
        "por_cobrar": por_cobrar["por_cobrar"],
        "por_cobrar_monto": por_cobrar["monto"],
        "total_tenants_mes_anterior": total_mes_anterior,
        "nuevos_mes_anterior": nuevos_mes_anterior,
        "mes_anterior": inicio_mes_anterior.strftime("%Y-%m"),
        "subs_by_plan": [{"plan": r[0], "count": int(r[1])} for r in subs_by_plan],
    })


# Estado de un Payment para el panel de ingresos. Un pago sin clip_status es
# manual (transferencia, efectivo...) y se registra ya cobrado. Los cobros de
# Clip nacen PENDING y solo son dinero real cuando el webhook los marca PAID.
CLIP_PENDIENTES = ("PENDING", "OVERDUE")
CLIP_FALLIDOS = ("FAILED", "EXPIRED", "CANCELLED")
RANGOS_MESES = (6, 12, 24)


def _estado_pago(clip_status):
    if clip_status in CLIP_PENDIENTES:
        return "pendiente"
    if clip_status in CLIP_FALLIDOS:
        return "fallido"
    return "cobrado"


def _mes_inicio(year, month):
    """Primer día del mes (year, month), aceptando meses <= 0 o > 12."""
    year += (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, 1)


@superadmin_bp.route("/stats/mrr", methods=["GET"])
@require_superuser
def stats_mrr():
    """Ingresos del SaaS: MRR real, cobrado por mes y desglose del periodo.

    - ``mrr``: suma de la mensualidad de cada suscripción de paga vigente
      (activa o en gracia, de una clínica activa). Es lo que se espera cobrar
      cada mes, no lo que entró.
    - ``serie``: por mes, lo cobrado, lo pendiente en Clip y lo fallido.
    - ``por_plan`` / ``por_metodo``: lo cobrado en el rango, ordenado de mayor
      a menor. El plan es el actual de la suscripción del pago.
    """
    try:
        meses = int(request.args.get("meses", 12))
    except ValueError:
        meses = 0
    if meses not in RANGOS_MESES:
        return jsonify({"error": f"meses debe ser uno de {list(RANGOS_MESES)}"}), 400

    today = get_today()
    inicio_mes = date(today.year, today.month, 1)
    inicio_rango = _mes_inicio(today.year, today.month - (meses - 1))
    inicio_mes_anterior = _mes_inicio(today.year, today.month - 1)

    # Una sola consulta para el rango; se agrupa en Python para no depender de
    # funciones de fecha distintas entre SQLite (tests) y MySQL (producción).
    pagos = (
        db.session.query(Payment.fecha, Payment.monto, Payment.metodo,
                         Payment.clip_status, Plan.nombre)
        .join(Tenant, Tenant.id == Payment.tenant_id)
        .outerjoin(Subscription, Subscription.id == Payment.subscription_id)
        .outerjoin(Plan, Plan.id == Subscription.plan_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(Payment.fecha >= min(inicio_rango, inicio_mes_anterior))
        .all()
    )

    serie = {}
    for i in range(meses):
        serie[_mes_inicio(inicio_rango.year, inicio_rango.month + i).strftime("%Y-%m")] = {
            "cobrado": 0.0, "pendiente": 0.0, "fallido": 0.0,
        }
    por_plan, por_metodo = {}, {}
    cobrado_mes = cobrado_mes_anterior = 0.0
    for fecha, monto, metodo, clip_status, plan_nombre in pagos:
        monto = float(monto or 0)
        estado = _estado_pago(clip_status)
        mes = fecha.strftime("%Y-%m")
        if mes in serie:
            serie[mes][estado] += monto
        if estado != "cobrado":
            continue
        if fecha >= inicio_mes:
            cobrado_mes += monto
        elif fecha >= inicio_mes_anterior:
            cobrado_mes_anterior += monto
        if fecha >= inicio_rango:
            plan_key = plan_nombre or "Sin plan"
            por_plan[plan_key] = por_plan.get(plan_key, 0.0) + monto
            por_metodo[metodo] = por_metodo.get(metodo, 0.0) + monto

    pendientes = (
        db.session.query(func.count(Payment.id), func.coalesce(func.sum(Payment.monto), 0.0))
        .join(Tenant, Tenant.id == Payment.tenant_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(Payment.clip_status.in_(CLIP_PENDIENTES))
        .one()
    )

    subs_de_paga = (
        db.session.query(Plan.precio_mensual)
        .join(Subscription, Subscription.plan_id == Plan.id)
        .join(Tenant, Tenant.id == Subscription.tenant_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(Tenant.status == TENANT_STATUS_ACTIVE)
        .filter(Subscription.estado.in_((SUBSCRIPTION_ACTIVA, SUBSCRIPTION_GRACIA)))
        .filter(_filtro_plan_de_pago())
        .all()
    )
    mrr = sum(float(p[0] or 0) for p in subs_de_paga)
    clientes_pago = len(subs_de_paga)

    def _ordenado(d):
        return [{"nombre": k, "total": round(v, 2)}
                for k, v in sorted(d.items(), key=lambda kv: kv[1], reverse=True)]

    return jsonify({
        "meses": meses,
        "mrr": round(mrr, 2),
        "arr": round(mrr * 12, 2),
        "clientes_pago": clientes_pago,
        "arpu": round(mrr / clientes_pago, 2) if clientes_pago else 0.0,
        "cobrado_mes": round(cobrado_mes, 2),
        "cobrado_mes_anterior": round(cobrado_mes_anterior, 2),
        "mes_anterior": inicio_mes_anterior.strftime("%Y-%m"),
        "pendiente_count": int(pendientes[0] or 0),
        "pendiente_total": round(float(pendientes[1] or 0), 2),
        "serie": [{"mes": k, **{e: round(v, 2) for e, v in vals.items()}}
                  for k, vals in serie.items()],
        "cobrado_rango": round(sum(v["cobrado"] for v in serie.values()), 2),
        "por_plan": _ordenado(por_plan),
        "por_metodo": _ordenado(por_metodo),
    })


@superadmin_bp.route("/stats/planes", methods=["GET"])
@require_superuser
def stats_planes():
    """Clínicas por tipo de plan: de paga hoy, solo gratuito, o pagaron y se fueron.

    Cada clínica tiene una sola suscripción (la actual), así que "alguna vez
    pagó" se deduce de tener al menos un pago cobrado (manual o Clip PAID).
    Solo cuentan clínicas aprobadas (activas o suspendidas).
    """
    clinicas = (
        db.session.query(Tenant.id, Tenant.status, Subscription.estado,
                         Plan.nombre, Plan.precio_mensual, Plan.es_temporal)
        .outerjoin(Subscription, Subscription.tenant_id == Tenant.id)
        .outerjoin(Plan, Plan.id == Subscription.plan_id)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
        .filter(Tenant.status.in_((TENANT_STATUS_ACTIVE, TENANT_STATUS_SUSPENDED)))
        .all()
    )
    pagaron = {
        r[0] for r in db.session.query(Payment.tenant_id)
        .filter(db.or_(Payment.clip_status.is_(None), Payment.clip_status == "PAID"))
        .distinct().all()
    }

    vigente = (SUBSCRIPTION_ACTIVA, SUBSCRIPTION_GRACIA)
    de_paga = solo_gratis = solo_gratis_activos = ex_paga = 0
    por_plan = {}
    for tenant_id, status, estado, plan, precio, temporal in clinicas:
        plan_de_paga = plan is not None and (precio or 0) > 0 and not temporal
        if status == TENANT_STATUS_ACTIVE and estado in vigente and plan_de_paga:
            de_paga += 1
            por_plan[plan] = por_plan.get(plan, 0) + 1
        elif tenant_id in pagaron:
            ex_paga += 1
        else:
            solo_gratis += 1
            if status == TENANT_STATUS_ACTIVE and estado in vigente:
                solo_gratis_activos += 1

    # Clínicas y usuarios activos en cada plan. Una clínica está "en" un plan
    # solo si está activa y su suscripción está vigente; el resto cae en
    # "sin plan vigente". Los add-ons (asientos) no son planes de clínica.
    usuarios_por_tenant = dict(
        db.session.query(User.tenant_id, func.count(User.id))
        .filter(User.is_active.is_(True))
        .group_by(User.tenant_id)
        .all()
    )
    planes = (
        Plan.query.filter(Plan.addon_tipo.is_(None)).all()
    )
    conteo = {p.nombre: {"clinicas": 0, "usuarios": 0} for p in planes}
    sin_plan = {"clinicas": 0, "usuarios": 0}
    for tenant_id, status, estado, plan, _precio, _temporal in clinicas:
        n_usuarios = int(usuarios_por_tenant.get(tenant_id, 0))
        destino = sin_plan
        if status == TENANT_STATUS_ACTIVE and estado in vigente and plan in conteo:
            destino = conteo[plan]
        destino["clinicas"] += 1
        destino["usuarios"] += n_usuarios

    def _tipo(p):
        if p.es_temporal:
            return "prueba"
        return "paga" if (p.precio_mensual or 0) > 0 else "gratis"

    por_plan_todos = sorted(
        (
            {"plan": p.nombre, "precio": p.precio_mensual or 0, "tipo": _tipo(p),
             **conteo[p.nombre]}
            for p in planes
            if p.activo or conteo[p.nombre]["clinicas"]
        ),
        key=lambda r: (-r["clinicas"], -r["precio"]),
    )

    total = len(clinicas)
    alguna_vez = de_paga + ex_paga
    return jsonify({
        "total": total,
        "de_paga": de_paga,
        "solo_gratis": solo_gratis,
        "solo_gratis_activos": solo_gratis_activos,
        "ex_paga": ex_paga,
        "alguna_vez_pagaron": alguna_vez,
        "conversion_pct": round(alguna_vez * 100 / total, 1) if total else 0,
        "de_paga_por_plan": [
            {"plan": k, "count": v}
            for k, v in sorted(por_plan.items(), key=lambda kv: kv[1], reverse=True)
        ],
        "por_plan": por_plan_todos,
        "sin_plan_vigente": sin_plan,
    })


@superadmin_bp.route("/stats/uso", methods=["GET"])
@require_superuser
def stats_uso():
    metric = request.args.get("metric", "tratamientos")
    if metric == "tratamientos":
        rows = (
            db.session.query(Tenant.id, Tenant.name, func.count(Tratamiento.id))
            .join(Tratamiento, Tratamiento.tenant_id == Tenant.id)
            .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
            .group_by(Tenant.id, Tenant.name)
            .order_by(func.count(Tratamiento.id).desc())
            .limit(10).all()
        )
    elif metric == "users":
        rows = (
            db.session.query(Tenant.id, Tenant.name, func.count(User.id))
            .join(User, User.tenant_id == Tenant.id)
            .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
            .group_by(Tenant.id, Tenant.name)
            .order_by(func.count(User.id).desc())
            .limit(10).all()
        )
    elif metric == "materiales":
        rows = (
            db.session.query(Tenant.id, Tenant.name, func.count(Material.id))
            .join(Material, Material.tenant_id == Tenant.id)
            .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
            .group_by(Tenant.id, Tenant.name)
            .order_by(func.count(Material.id).desc())
            .limit(10).all()
        )
    else:
        return jsonify({"error": "metric inválido"}), 400

    return jsonify({
        "metric": metric,
        "top": [{"tenant_id": r[0], "tenant_name": r[1], "count": int(r[2])} for r in rows],
    })


@superadmin_bp.route("/stats/salud", methods=["GET"])
@require_superuser
def stats_salud():
    today = date.today()
    cola = _exclude_system(Tenant.query).filter(Tenant.status == TENANT_STATUS_PENDING).count()

    def _row(sub):
        return {
            "tenant_id": sub.tenant_id,
            "tenant_name": sub.tenant.name if sub.tenant else None,
            "plan": sub.plan.nombre if sub.plan else None,
            "proximo_cobro": sub.proximo_cobro.isoformat() if sub.proximo_cobro else None,
            "grace_expires_at": sub.grace_expires_at.isoformat() if sub.grace_expires_at else None,
        }

    base = (
        Subscription.query.join(Tenant)
        .filter(Tenant.slug != SYSTEM_TENANT_SLUG)
    )

    base_paga = base.join(Plan, Plan.id == Subscription.plan_id).filter(_filtro_plan_de_pago())

    en_mora_subs = (
        base_paga.filter(Subscription.estado == SUBSCRIPTION_ACTIVA)
        .filter(Subscription.proximo_cobro.isnot(None))
        .filter(Subscription.proximo_cobro < today)
        .order_by(Subscription.proximo_cobro.asc())
        .all()
    )
    en_gracia_subs = (
        base.filter(Subscription.estado == SUBSCRIPTION_GRACIA)
        .order_by(Subscription.grace_expires_at.asc())
        .all()
    )
    por_vencer_subs = (
        base_paga.filter(Subscription.estado == SUBSCRIPTION_ACTIVA)
        .filter(Subscription.proximo_cobro.isnot(None))
        .filter(Subscription.proximo_cobro >= today)
        .filter(Subscription.proximo_cobro <= today + timedelta(days=7))
        .order_by(Subscription.proximo_cobro.asc())
        .all()
    )

    return jsonify({
        "cola_pendientes": cola,
        "en_mora": len(en_mora_subs),
        "en_gracia": len(en_gracia_subs),
        "por_vencer_7d": len(por_vencer_subs),
        "en_mora_list": [_row(s) for s in en_mora_subs],
        "en_gracia_list": [_row(s) for s in en_gracia_subs],
        "por_vencer_7d_list": [_row(s) for s in por_vencer_subs],
    })


@superadmin_bp.route("/audit", methods=["GET"])
@require_superuser
def list_audit():
    q = AdminAuditLog.query
    tenant_id = request.args.get("tenant_id", type=int)
    if tenant_id:
        q = q.filter(AdminAuditLog.tenant_id == tenant_id)
    action = request.args.get("action")
    if action:
        q = q.filter(AdminAuditLog.action == action)
    desde = request.args.get("desde")
    if desde:
        q = q.filter(AdminAuditLog.created_at >= desde)
    hasta = request.args.get("hasta")
    if hasta:
        q = q.filter(AdminAuditLog.created_at <= hasta)
    rows = q.order_by(AdminAuditLog.created_at.desc()).limit(200).all()
    return jsonify({"events": [
        {
            "id": r.id, "action": r.action,
            "target_type": r.target_type, "target_id": r.target_id,
            "tenant_id": r.tenant_id,
            "tenant_name": r.tenant.name if r.tenant else None,
            "actor_id": r.actor_id,
            "actor_name": r.actor.name if r.actor else None,
            "summary": r.summary, "details": r.details,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]})


# ── Export CSV ───────────────────────────────────────────────────────────────

def _csv_response(header, rows, filename):
    buf = io.StringIO()
    buf.write("﻿")  # BOM para que Excel detecte UTF-8
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@superadmin_bp.route("/tenants/export.csv", methods=["GET"])
@require_superuser
def export_tenants_csv():
    tenants = _query_tenants(request.args)
    header = [
        "nombre", "slug", "email_contacto", "telefono_contacto", "estado", "plan",
        "estado_suscripcion", "proximo_cobro", "usuarios",
        "ultimo_pago_fecha", "ultimo_pago_monto", "creada",
    ]
    rows = []
    for t in tenants:
        r = _serialize_tenant(t, with_counts=True)
        sub = r.get("subscription") or {}
        up = r.get("ultimo_pago") or {}
        rows.append([
            r["name"], r["slug"], r.get("contact_email") or "",
            r.get("contact_phone") or "",
            r["status"], r.get("plan") or "",
            sub.get("estado") or "", sub.get("proximo_cobro") or "",
            r.get("users_count", 0),
            up.get("fecha") or "", up.get("monto") if up else "",
            r.get("created_at") or "",
        ])
    return _csv_response(header, rows, "clinicas.csv")


# ── Asientos de recepcionista ────────────────────────────────────────────────

_ETIQUETA_ROL_ASIENTO = {
    seats_service.ROL_RECEPCIONISTA: "recepcionista",
    seats_service.ROL_ASISTENTE: "asistente dental",
}


def _etiqueta_rol_asiento(rol):
    """Etiqueta legible en español para el rol de un asiento, para la bitácora."""
    return _ETIQUETA_ROL_ASIENTO.get(rol, rol)


def _serialize_asiento_admin(a):
    d = seats_service.serialize_asiento(a, with_usuario=True)
    d["tenant_name"] = a.tenant.name if a.tenant else None
    d["solicitado_por_id"] = a.solicitado_por_id
    return d


@superadmin_bp.route("/asientos", methods=["GET"])
@require_superuser
def list_asientos():
    q = AsientoRecepcionista.query
    estado = request.args.get("estado")
    if estado:
        q = q.filter_by(estado=estado)
    asientos = q.order_by(AsientoRecepcionista.created_at.desc()).all()
    return jsonify({"asientos": [_serialize_asiento_admin(a) for a in asientos]})


@superadmin_bp.route("/tenants/<int:tenant_id>/asientos", methods=["GET"])
@require_superuser
def tenant_asientos(tenant_id):
    asientos = AsientoRecepcionista.query.filter_by(
        tenant_id=tenant_id
    ).order_by(AsientoRecepcionista.created_at.desc()).all()
    return jsonify({"asientos": [_serialize_asiento_admin(a) for a in asientos]})


@superadmin_bp.route("/asientos/<int:asiento_id>/aprobar", methods=["POST"])
@require_superuser
def aprobar_asiento_endpoint(asiento_id):
    a = AsientoRecepcionista.query.get_or_404(asiento_id)
    try:
        seats_service.aprobar_asiento(a, g.current_user.id)
    except seats_service.SeatError as e:
        return jsonify({"error": str(e)}), 400
    log_admin_action("asiento.aprobar", target_type="asiento", target_id=a.id,
                     tenant_id=a.tenant_id,
                     summary=f"Aprobó un asiento de {_etiqueta_rol_asiento(a.rol)}")
    db.session.commit()
    return jsonify(_serialize_asiento_admin(a))


@superadmin_bp.route("/asientos/<int:asiento_id>/rechazar", methods=["POST"])
@require_superuser
def rechazar_asiento_endpoint(asiento_id):
    a = AsientoRecepcionista.query.get_or_404(asiento_id)
    data = RechazarAsientoSchema().load(request.get_json() or {})
    try:
        seats_service.rechazar_asiento(a, data["motivo"])
    except seats_service.SeatError as e:
        return jsonify({"error": str(e)}), 400
    log_admin_action("asiento.rechazar", target_type="asiento", target_id=a.id,
                     tenant_id=a.tenant_id,
                     summary=f"Rechazó un asiento de {_etiqueta_rol_asiento(a.rol)}")
    db.session.commit()
    return jsonify(_serialize_asiento_admin(a))


@superadmin_bp.route("/asientos/<int:asiento_id>/activar-manual", methods=["POST"])
@require_superuser
def activar_manual_endpoint(asiento_id):
    a = AsientoRecepcionista.query.get_or_404(asiento_id)
    if a.estado != "aprobada":
        return jsonify({"error": "El asiento no está aprobado"}), 400
    data = ActivarManualSchema().load(request.get_json() or {})
    monto = data.get("monto") if data.get("monto") is not None else (a.monto or 0)
    sub = Subscription.query.filter_by(tenant_id=a.tenant_id).first()
    payment = Payment(
        tenant_id=a.tenant_id,
        subscription_id=sub.id if sub else None,
        fecha=data.get("fecha") or date.today(),
        monto=monto,
        metodo="transferencia",
        comentarios=data.get("comentarios") or f"Asiento {_etiqueta_rol_asiento(a.rol)} (manual)",
        registrado_por_id=g.current_user.id,
    )
    db.session.add(payment)
    seats_service.activar_asiento(a, "manual")
    log_admin_action("asiento.activar_manual", target_type="asiento", target_id=a.id,
                     tenant_id=a.tenant_id, summary=f"Activó asiento (pago manual {monto})")
    db.session.commit()
    return jsonify(_serialize_asiento_admin(a))


@superadmin_bp.route("/asientos/<int:asiento_id>/cancelar", methods=["POST"])
@require_superuser
def cancelar_asiento_admin_endpoint(asiento_id):
    a = AsientoRecepcionista.query.get_or_404(asiento_id)
    seats_service.cancelar_asiento(a)
    log_admin_action("asiento.cancelar", target_type="asiento", target_id=a.id,
                     tenant_id=a.tenant_id,
                     summary=f"Canceló un asiento de {_etiqueta_rol_asiento(a.rol)}")
    db.session.commit()
    return jsonify(_serialize_asiento_admin(a))


@superadmin_bp.route("/payments/export.csv", methods=["GET"])
@require_superuser
def export_payments_csv():
    payments = _query_payments(request.args)
    header = [
        "clinica", "fecha", "monto", "metodo",
        "periodo_inicio", "periodo_fin", "estado_clip",
        "comentarios", "registrado_por_id",
    ]
    rows = []
    for p in payments:
        rows.append([
            p.tenant.name if p.tenant else "",
            p.fecha.isoformat() if p.fecha else "",
            p.monto,
            p.metodo or "",
            p.periodo_inicio.isoformat() if p.periodo_inicio else "",
            p.periodo_fin.isoformat() if p.periodo_fin else "",
            p.clip_status or "",
            p.comentarios or "",
            p.registrado_por_id or "",
        ])
    return _csv_response(header, rows, "pagos.csv")

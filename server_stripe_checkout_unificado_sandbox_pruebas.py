from checkout_reserve_v2 import checkout_reserve
from checkout_conciliacion_v2 import evaluar_checkout
from checkout_stripe_estado import consultar_checkout
from checkout_creacion_idempotente import crear_checkout_idempotente
from checkout_idempotencia import checkout_idempotency_key
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse
from pathlib import Path
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta
import sqlite3
import json
import uuid
import os
import math
import secrets
import hashlib
import hmac
import re
import contextvars
import threading
import recovery_sandbox as recovery
import membership_mail_sandbox as membership_mail
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

import psycopg
import stripe
from psycopg.rows import dict_row
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError


# ==========================================
# CONFIGURACIÓN
# ==========================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
PUBLIC_DIR = BASE_DIR / "public"
DB_PATH = BASE_DIR / "data" / "workoutlog.sqlite3"

DATABASE_URL = os.environ.get("DATABASE_URL")
APP_DATABASE_URL = os.environ.get("WORKOUTLOG_APP_DATABASE_URL", "").strip()
AUTH_DATABASE_URL = os.environ.get("WORKOUTLOG_AUTH_DATABASE_URL", "").strip()
APP_DATABASE_PASSWORD = os.environ.get("WORKOUTLOG_APP_PASSWORD", "")
AUTH_DATABASE_PASSWORD = os.environ.get("WORKOUTLOG_AUTH_PASSWORD", "")
BILLING_DATABASE_URL = os.environ.get("WORKOUTLOG_BILLING_DATABASE_URL", "").strip()
BILLING_DATABASE_PASSWORD = os.environ.get("WORKOUTLOG_BILLING_PASSWORD", "")

# STRIPE SANDBOX
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_PRICE_ID = os.environ.get("STRIPE_PRICE_ID", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_WEBHOOK_ENABLED = os.environ.get("WORKOUTLOG_STRIPE_WEBHOOK_ENABLED") == "1"

# Al detectar una conexión técnica, exigir modo multiusuario para no caer en SQLite.
# WORKOUTLOG_MULTIUSER=1 también permite activarlo explícitamente.
MULTIUSER = (os.environ.get("WORKOUTLOG_MULTIUSER") == "1"
             or bool(APP_DATABASE_URL) or bool(AUTH_DATABASE_URL))
# HTTP sin cookie Secure solo para pruebas locales. En internet debe usarse HTTPS.
COOKIE_SECURE = os.environ.get("WORKOUTLOG_COOKIE_SECURE", "1") != "0"
ACTIVE_USER = contextvars.ContextVar("workoutlog_user", default=None)
PASSWORD_HASHER = PasswordHasher()
LOGIN_FAILURES = {}
LOGIN_LOCK = threading.Lock()

PORT = int(os.environ.get("PORT", "3000"))

DB_PATH.parent.mkdir(parents=True, exist_ok=True)


# ==========================================
# BASE DE DATOS
# ==========================================

def is_postgres():
    return MULTIUSER or bool(DATABASE_URL)


def connect():
    if MULTIUSER:
        user_id = ACTIVE_USER.get()
        if not user_id:
            raise PermissionError("Sesión de usuario requerida")
        if not APP_DATABASE_URL:
            raise RuntimeError("Falta WORKOUTLOG_APP_DATABASE_URL")
        if not APP_DATABASE_PASSWORD:
            raise RuntimeError("Falta WORKOUTLOG_APP_PASSWORD")
        con = psycopg.connect(APP_DATABASE_URL, password=APP_DATABASE_PASSWORD,
                              row_factory=dict_row)
	

        try:
            con.execute("SET LOCAL ROLE workoutlog_app")
            # Contexto por transacción. Nunca se acepta user_id desde la petición.
            con.execute("SELECT set_config('app.current_user_id', %s, true)", (str(user_id),))
        except Exception:
            con.close()
            raise
        return con

    if is_postgres():
        return psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row
        )

    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def sql_placeholder():
    return "%s" if (MULTIUSER or is_postgres()) else "?"


def init_db():
    if MULTIUSER:
        # Nunca aplicar DDL con la cuenta restringida sobre una BD restaurada.
        return
    con = connect()

    try:
        if is_postgres():
            with con.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        activity TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        total_duration_minutes INTEGER NOT NULL DEFAULT 0,
                        intensity TEXT NOT NULL DEFAULT 'Moderada',
                        notes TEXT NOT NULL DEFAULT ''
                    )
                """)

                cur.execute("""
                    CREATE TABLE IF NOT EXISTS exercises (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        sets INTEGER NOT NULL DEFAULT 0,
                        reps INTEGER NOT NULL DEFAULT 0,
                        weight_kg REAL NOT NULL DEFAULT 0,
                        duration_minutes INTEGER NOT NULL DEFAULT 0,
                        distance_km REAL NOT NULL DEFAULT 0,
                        muscle_group TEXT NOT NULL DEFAULT '',

                        FOREIGN KEY (session_id)
                        REFERENCES sessions(id)
                        ON DELETE CASCADE
                    )
                """)
        else:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    activity TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    total_duration_minutes INTEGER NOT NULL DEFAULT 0,
                    intensity TEXT NOT NULL DEFAULT 'Moderada',
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS exercises (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    sets INTEGER NOT NULL DEFAULT 0,
                    reps INTEGER NOT NULL DEFAULT 0,
                    weight_kg REAL NOT NULL DEFAULT 0,
                    duration_minutes INTEGER NOT NULL DEFAULT 0,
                    distance_km REAL NOT NULL DEFAULT 0,
                    muscle_group TEXT NOT NULL DEFAULT '',

                    FOREIGN KEY (session_id)
                    REFERENCES sessions(id)
                    ON DELETE CASCADE
                );
            """)

        if is_postgres():
            with con.cursor() as cur:
                cur.execute("""
                    ALTER TABLE exercises
                    ADD COLUMN IF NOT EXISTS muscle_group TEXT NOT NULL DEFAULT ''
                """)

                cur.execute("""
                    ALTER TABLE exercises
                    ADD COLUMN IF NOT EXISTS distance_km REAL NOT NULL DEFAULT 0
                """)
        else:
            columns = con.execute("PRAGMA table_info(exercises)").fetchall()
            column_names = [row["name"] for row in columns]

            if "muscle_group" not in column_names:
                con.execute("""
                    ALTER TABLE exercises
                    ADD COLUMN muscle_group TEXT NOT NULL DEFAULT ''
                """)

            if "distance_km" not in column_names:
                con.execute("""
                    ALTER TABLE exercises
                    ADD COLUMN distance_km REAL NOT NULL DEFAULT 0
                """)

        con.commit()

    finally:
        con.close()


# ==========================================
# UTILIDADES
# ==========================================

def session_to_dict(session_row, exercise_rows):
    return {
        "id": str(session_row["id"]),
        "activity": session_row["activity"],
        "startedAt": str(session_row["started_at"]),
        "totalDurationMinutes": session_row["total_duration_minutes"],
        "intensity": session_row["intensity"],
        "notes": session_row["notes"],
        "exercises": [
            {
                "id": str(row["id"]),
                "name": row["name"],
                "sets": row["sets"],
                "reps": row["reps"],
                "weightKg": row["weight_kg"],
                "durationMinutes": row["duration_minutes"],
                "distanceKm": row["distance_km"],
                "muscleGroup": row["muscle_group"]
            }
            for row in exercise_rows
        ]
    }


def safe_int(value, default=0):
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return default


def safe_float(value, default=0.0):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


# ==========================================
# SERVIDOR
# ==========================================

def auth_connect():
    if not AUTH_DATABASE_URL:
        raise RuntimeError("Falta WORKOUTLOG_AUTH_DATABASE_URL")
    if not AUTH_DATABASE_PASSWORD:
        raise RuntimeError("Falta WORKOUTLOG_AUTH_PASSWORD")
    return psycopg.connect(AUTH_DATABASE_URL, password=AUTH_DATABASE_PASSWORD,
                           row_factory=dict_row)


def billing_membership_active(user_id):
    """Consulta solo con el rol comercial, sin confiar en datos del cliente."""
    if not BILLING_DATABASE_URL or not BILLING_DATABASE_PASSWORD:
        raise RuntimeError("Falta configurar la conexión BILLING")
    # Cada conexión usa una transacción: SET LOCAL ROLE no persiste.
    with psycopg.connect(BILLING_DATABASE_URL,
                         password=BILLING_DATABASE_PASSWORD,
                         row_factory=dict_row) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        row = con.execute("""
            SELECT EXISTS (
                SELECT 1
                FROM public.subscriptions
                WHERE user_id = %s
                  AND status = 'active'
                  AND starts_at IS NOT NULL
                  AND starts_at <= NOW()
                  AND expires_at IS NOT NULL
                  AND expires_at > NOW()
            ) AS active
        """, (user_id,)).fetchone()
        return bool(row["active"])


# ==============================================================
# FACTURACION - SOLO SANDBOX / REVISION PREVIA A PRODUCCION
# ==============================================================
STRIPE_SUBSCRIPTION_EVENTS = frozenset({
    "checkout.session.completed", "invoice.paid", "invoice.payment_failed",
    "customer.subscription.created", "customer.subscription.updated",
    "customer.subscription.deleted",
})


def stripe_field(obj, key, default=None):
    """Lee tanto StripeObject como diccionarios sin confiar en el cliente."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def stripe_reference(value):
    """Normaliza referencias Stripe expandidas o en forma de ID."""
    if isinstance(value, str):
        return value
    return stripe_field(value, "id")


def stripe_event_subscription_id(event):
    obj = stripe_field(stripe_field(event, "data", {}), "object", {})
    kind = stripe_field(event, "type")
    if kind.startswith("customer.subscription."):
        return stripe_reference(obj)
    if kind == "checkout.session.completed":
        if stripe_field(obj, "mode") != "subscription":
            return None
        return stripe_reference(stripe_field(obj, "subscription"))
    if kind.startswith("invoice."):
        # En las versiones recientes, invoice.subscription fue reemplazado
        # por invoice.parent.subscription_details.subscription.
        parent = stripe_field(obj, "parent", {})
        details = stripe_field(parent, "subscription_details", {})
        return (stripe_reference(stripe_field(details, "subscription"))
                or stripe_reference(stripe_field(obj, "subscription")))
    return None


def factura_cubre_periodo(invoice, subscription, item, inicio, fin):
    lines = stripe_field(invoice, "lines")
    datos = stripe_field(lines, "data")

    if not isinstance(datos, list) or stripe_field(lines, "has_more") is not False:
        raise RuntimeError("Lineas de factura incompletas")

    item_id = stripe_reference(item)
    sub_id = stripe_reference(subscription)

    if not item_id or not item_id.startswith("si_"):
        raise RuntimeError("Item de suscripcion sin ID")

    coincidencias = 0

    for linea in datos:
        parent = stripe_field(linea, "parent", {})
        details = stripe_field(parent, "subscription_item_details", {})
        pricing = stripe_field(linea, "pricing", {})
        price_details = stripe_field(pricing, "price_details", {})
        periodo = stripe_field(linea, "period", {})

        correcto = (
            stripe_field(parent, "type") == "subscription_item_details"
            and stripe_reference(stripe_field(details, "subscription")) == sub_id
            and stripe_reference(stripe_field(details, "subscription_item")) == item_id
            and stripe_field(details, "proration") is False
            and stripe_field(price_details, "price") == STRIPE_PRICE_ID
            and stripe_field(linea, "quantity") == 1
            and stripe_field(linea, "currency") == "mxn"
            and type(stripe_field(linea, "amount")) is int
            and stripe_field(linea, "amount") > 0
            and stripe_field(periodo, "start") == inicio
            and stripe_field(periodo, "end") == fin
        )

        if correcto:
            coincidencias += 1

    return coincidencias == 1


def stripe_subscription_snapshot(subscription):
    """Calcula acceso solo a partir del estado remoto y factura pagada."""
    subscription_id = stripe_reference(subscription)
    if not subscription_id or not subscription_id.startswith("sub_"):
        raise ValueError("Suscripcion Stripe sin identificador")
    if stripe_field(subscription, "livemode") is not False:
        raise ValueError("Suscripcion no pertenece al entorno de prueba")

    metadata = stripe_field(subscription, "metadata", {})
    user_id = str(stripe_field(metadata, "workoutlog_user_id", ""))
    try:
        user_id = str(uuid.UUID(user_id))
    except (ValueError, AttributeError) as exc:
        raise ValueError("Suscripcion sin usuario valido") from exc

    items = stripe_field(stripe_field(subscription, "items", {}), "data", [])
    matches = [item for item in items
               if stripe_reference(stripe_field(item, "price")) == STRIPE_PRICE_ID]
    # Un solo precio, una sola cantidad: no admitir productos o planes alternos.
    if len(items) != 1 or len(matches) != 1 or stripe_field(matches[0], "quantity") != 1:
        raise ValueError("Precio o cantidad Stripe no coinciden")
    price = stripe_field(matches[0], "price")
    if (stripe_field(price, "currency") != "mxn"
            or stripe_field(price, "recurring") is None
            or stripe_field(stripe_field(price, "recurring"), "interval") != "month"):
        raise ValueError("Moneda o periodicidad de Stripe no coinciden")

    period_start = stripe_field(matches[0], "current_period_start")
    period_end = stripe_field(matches[0], "current_period_end")
    if not isinstance(period_start, int) or not isinstance(period_end, int) or period_end <= period_start:
        raise ValueError("Periodo de facturacion Stripe no valido")
    start = datetime.fromtimestamp(period_start, timezone.utc)
    end = datetime.fromtimestamp(period_end, timezone.utc)
    remote_status = stripe_field(subscription, "status")
    if remote_status not in ("active", "trialing", "past_due", "unpaid", "incomplete",
                             "incomplete_expired", "canceled", "paused"):
        raise ValueError("Estado Stripe no reconocido")

    customer_id = stripe_reference(stripe_field(subscription, "customer"))
    if not customer_id or not customer_id.startswith("cus_"):
        raise ValueError("Cliente Stripe no valido")

    # En esta fase solo otorgar acceso con pago monetario confirmado por Stripe.
    # No conceder por checkout completado, prueba gratuita o pago fuera de Stripe.
    paid = False
    latest_id = stripe_reference(stripe_field(subscription, "latest_invoice"))
    if remote_status == "active" and latest_id:
        invoice = stripe.Invoice.retrieve(latest_id, api_key=STRIPE_SECRET_KEY,
                                          expand=["amount_paid_off_stripe"])
        # No confiar en que latest_invoice pertenece a esta suscripcion:
        # verificar la asociacion en la factura recuperada directamente de Stripe.
        # Es intencional fallar cerrado si el formato es desconocido.
        invoice_parent = stripe_field(invoice, "parent", {})
        invoice_details = stripe_field(invoice_parent, "subscription_details", {})
        invoice_sub_id = (stripe_reference(stripe_field(invoice_details, "subscription"))
                          or stripe_reference(stripe_field(invoice, "subscription")))
        invoice_customer_id = stripe_reference(stripe_field(invoice, "customer"))
        invoice_id = stripe_reference(invoice)
        if (invoice_id != latest_id or invoice_sub_id != subscription_id
                or invoice_customer_id != customer_id):
            raise ValueError("Factura Stripe no corresponde a la suscripcion y al cliente")
        # Stripe Endive ya no devuelve paid ni paid_out_of_band. Exigir pago íntegro dentro de Stripe.
        amount = stripe_field(invoice, "amount_paid")
        outside = stripe_field(invoice, "amount_paid_off_stripe")
        if (stripe_field(invoice, "livemode") is False
                and stripe_field(invoice, "status") == "paid"
                and stripe_field(invoice, "currency") == "mxn"
                and type(amount) is int and amount > 0
                and stripe_field(invoice, "amount_due") == amount
                and stripe_field(invoice, "amount_remaining") == 0
                and type(outside) is int and outside == 0):
            paid = factura_cubre_periodo(invoice, subscription, matches[0], period_start, period_end)

    if remote_status == "canceled":
        state = "canceled"
    elif remote_status in ("incomplete_expired", "paused"):
        state = "expired"
    elif remote_status in ("past_due", "unpaid", "incomplete"):
        state = "past_due" if remote_status != "incomplete" else "pending"
    else:
        state = "active" if paid else "pending"
    return {"user_id": user_id, "plan_price": STRIPE_PRICE_ID,
            "paid_mxn_cents": amount if paid else None,
            "stripe_subscription_id": subscription_id, "stripe_customer_id": customer_id,
            "status": state, "starts_at": start, "expires_at": end}


RENEWAL_PATH = "/api/membership/renewal"
RENEWAL_ORIGIN = "https://workoutlog-stripe-sandbox.onrender.com"


class RenewalConflict(Exception):
    """La membresía cambió o no se puede administrar de forma inequívoca."""


def renewal_state(remote, row, uid):
    snap = stripe_subscription_snapshot(remote)
    ending = stripe_field(remote, "cancel_at_period_end")
    end = snap["expires_at"]
    custom_end = stripe_field(remote, "cancel_at")
    if (snap["status"] != "active" or snap["user_id"] != uid
            or any(snap[k] != row[k] for k in ("stripe_subscription_id", "stripe_customer_id",
                                              "starts_at", "expires_at"))
            or not snap["starts_at"] <= datetime.now(timezone.utc) < end
            or type(ending) is not bool
            or stripe_field(remote, "schedule") or stripe_field(remote, "pause_collection")
            or stripe_field(remote, "pending_update")
            or (custom_end is not None and (not ending or custom_end != int(end.timestamp())))):
        raise RenewalConflict()
    item = stripe_field(stripe_field(remote, "items"), "data")[0]
    price = stripe_field(item, "price")
    if (stripe_field(price, "unit_amount") != 9900
            or stripe_field(stripe_field(price, "recurring"), "interval_count") != 1):
        raise RenewalConflict()
    return ending


def manage_renewal(uid, session, data):
    """Solo cambia la renovación. La vigencia sigue a cargo del webhook."""
    with psycopg.connect(BILLING_DATABASE_URL, password=BILLING_DATABASE_PASSWORD,
                         row_factory=dict_row) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        if data is not None:
            recovery.lock_user(con, uid)
        rows = con.execute("""
            SELECT s.stripe_subscription_id, s.stripe_customer_id, s.starts_at,
                   s.expires_at, p.stripe_price_id
            FROM public.subscriptions s JOIN public.membership_plans p ON p.id = s.plan_id
            WHERE s.user_id = %s AND s.status = 'active'
              AND s.starts_at <= NOW() AND s.expires_at > NOW()
            LIMIT 2
        """, (uid,)).fetchall()
        if len(rows) != 1 or rows[0]["stripe_price_id"] != STRIPE_PRICE_ID:
            raise RenewalConflict()
        row = rows[0]
        sub = row["stripe_subscription_id"]
        if not isinstance(sub, str) or not re.fullmatch(r"sub_[A-Za-z0-9]+", sub):
            raise RenewalConflict()
        end = row["expires_at"].astimezone(timezone.utc).isoformat()

        # Vincular cada confirmación a la sesión, periodo y acción que se mostraron.
        def signature(target, nonce):
            msg = json.dumps(["renewal", uid, sub, row["stripe_customer_id"], end, target, nonce])
            return hmac.new(session.encode(), msg.encode(), hashlib.sha256).hexdigest()

        def read_state():
            remote = stripe.Subscription.retrieve(sub, api_key=STRIPE_SECRET_KEY)
            return renewal_state(remote, row, uid)

        if data is not None:
            target = data["cancelAtPeriodEnd"]
            nonce, proof = data["revision"].split(".")
            age = datetime.now(timezone.utc).timestamp() - int(nonce[:10])
            if not 0 <= age < 600 or not hmac.compare_digest(proof, signature(target, nonce)):
                raise RenewalConflict()
        ending = read_state()
        if data is not None and target != ending:
            stripe.Subscription.modify(sub, api_key=STRIPE_SECRET_KEY,
                                       cancel_at_period_end=target,
                                       idempotency_key="wl-renewal-" + proof)
            # Incluso si Stripe devolvió una respuesta en caché, verificar el estado actual.
            ending = read_state()
            if ending != target:
                raise RenewalConflict()
        nonce = str(int(datetime.now(timezone.utc).timestamp())) + secrets.token_hex(12)
        return {"ok": True, "cancelAtPeriodEnd": ending, "periodEnd": end,
                "revision": nonce + "." + signature(not ending, nonce)}


PAYMENT_PATH = "/api/membership/payment"
CARD_PURPOSE = "workoutlog_renewal_card_v1"


class PaymentConflict(Exception):
    """La factura cambió o no se puede atribuir de forma inequívoca."""


def has_overdue_subscription(uid):
    with psycopg.connect(BILLING_DATABASE_URL, password=BILLING_DATABASE_PASSWORD,
                         row_factory=dict_row) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        return bool(con.execute("""
            SELECT 1 FROM public.subscriptions
            WHERE user_id = %s AND status = 'past_due' LIMIT 1
        """, (uid,)).fetchone())


def membership_result(uid):
    active = billing_membership_active(uid)
    return {"ok": True, "active": active,
            "paymentPending": not active and has_overdue_subscription(uid)}


def require_payment_sandbox():
    if (not MULTIUSER or not COOKIE_SECURE or not STRIPE_WEBHOOK_ENABLED
            or os.getenv("WORKOUTLOG_PUBLIC_BASE_URL", "").rstrip("/") != RENEWAL_ORIGIN
            or not STRIPE_SECRET_KEY.startswith("sk_test_") or not STRIPE_PRICE_ID.startswith("price_")
            or not STRIPE_WEBHOOK_SECRET.startswith("whsec_")
            or not BILLING_DATABASE_URL or not BILLING_DATABASE_PASSWORD):
        raise RuntimeError("Recuperación de pagos no configurada")


def pending_invoice(con, uid):
    """Nunca aceptar un cliente, suscripción, importe ni factura del navegador."""
    rows = con.execute("""
        SELECT s.stripe_subscription_id, s.stripe_customer_id, s.status, p.stripe_price_id,
               s.starts_at, s.expires_at
        FROM public.subscriptions s JOIN public.membership_plans p ON p.id = s.plan_id
        WHERE s.user_id = %s AND (s.status = 'past_due'
            OR (s.status = 'active' AND s.starts_at <= NOW() AND s.expires_at > NOW()))
        LIMIT 2
    """, (uid,)).fetchall()
    if len(rows) != 1 or rows[0]["status"] != "past_due" or rows[0]["stripe_price_id"] != STRIPE_PRICE_ID:
        raise PaymentConflict()
    row = rows[0]
    sid = row["stripe_subscription_id"]
    if not isinstance(sid, str) or not re.fullmatch(r"sub_[A-Za-z0-9]+", sid):
        raise PaymentConflict()
    sub = stripe.Subscription.retrieve(sid, api_key=STRIPE_SECRET_KEY)
    f = stripe_field
    if f(sub, "status") not in ("past_due", "unpaid"):
        raise PaymentConflict()
    snap = stripe_subscription_snapshot(sub)
    if (snap["user_id"] != uid or snap["status"] != "past_due"
            or any(snap[k] != row[k] for k in ("stripe_subscription_id", "stripe_customer_id",
                                              "starts_at", "expires_at"))
            or f(sub, "collection_method") != "charge_automatically" or f(sub, "pause_collection")):
        raise PaymentConflict()
    item = f(f(sub, "items"), "data")[0]
    price = f(item, "price")
    iid = stripe_reference(f(sub, "latest_invoice"))
    if (not isinstance(iid, str) or not re.fullmatch(r"in_[A-Za-z0-9]+", iid)
            or f(price, "unit_amount") != 9900 or f(f(price, "recurring"), "interval_count") != 1):
        raise PaymentConflict()
    inv = stripe.Invoice.retrieve(iid, api_key=STRIPE_SECRET_KEY)
    parent = f(f(inv, "parent"), "subscription_details")
    if (f(inv, "livemode") is not False or f(inv, "id") != iid
            or stripe_reference(f(inv, "customer")) != row["stripe_customer_id"]
            or (stripe_reference(f(parent, "subscription")) or stripe_reference(f(inv, "subscription"))) != sid
            or f(inv, "billing_reason") != "subscription_cycle" or f(inv, "status") != "open"
            or f(inv, "attempted") is not True or f(inv, "currency") != "mxn"
            or f(inv, "amount_remaining") != 9900 or f(inv, "amount_due") != 9900
            or f(inv, "amount_paid") != 0 or not factura_cubre_periodo(
                inv, sub, item, f(item, "current_period_start"), f(item, "current_period_end"))):
        raise PaymentConflict()
    return sub, inv


def safe_stripe_link(url, host):
    if not isinstance(url, str) or any(ord(c) < 33 or c == chr(92) for c in url):
        raise PaymentConflict()
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != host or parts.path in ("", "/")
            or "cs_live_" in url):
        raise PaymentConflict()
    return url


def payment_action(uid, action, checkout_id=None):
    require_payment_sandbox()
    f = stripe_field
    with psycopg.connect(BILLING_DATABASE_URL, password=BILLING_DATABASE_PASSWORD,
                         row_factory=dict_row) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        recovery.lock_user(con, uid)
        sub, inv = pending_invoice(con, uid)
        if action == "invoice":
            return {"url": safe_stripe_link(f(inv, "hosted_invoice_url"), "invoice.stripe.com")}

        sid, iid = stripe_reference(sub), stripe_reference(inv)
        customer = stripe_reference(f(sub, "customer"))
        old = stripe_reference(f(sub, "default_payment_method")) or "none"
        meta = {"purpose": CARD_PURPOSE, "user": uid, "subscription": sid, "invoice": iid}
        if action == "card":
            # Setup no crea una suscripción ni cobra la factura.
            meta["previous"] = old
            session = stripe.checkout.Session.create(
                api_key=STRIPE_SECRET_KEY, customer=customer, client_reference_id=uid,
                mode="setup", currency="mxn", allowed_payment_method_types=["card"],
                metadata=meta, setup_intent_data={"metadata": meta},
                success_url=RENEWAL_ORIGIN + "/#card={CHECKOUT_SESSION_ID}",
                cancel_url=RENEWAL_ORIGIN + "/#card-cancel",
                idempotency_key="wl-card-" + secrets.token_hex(24))
            if (f(session, "livemode") is not False or f(session, "mode") != "setup"
                    or stripe_reference(f(session, "customer")) != customer
                    or not str(f(session, "id")).startswith("cs_test_")):
                raise PaymentConflict()
            return {"url": safe_stripe_link(f(session, "url"), "checkout.stripe.com")}

        if action != "finish" or not re.fullmatch(r"cs_test_[A-Za-z0-9]{8,160}", checkout_id or ""):
            raise PaymentConflict()
        session = stripe.checkout.Session.retrieve(checkout_id, expand=["setup_intent"],
                                                   api_key=STRIPE_SECRET_KEY)
        intent = f(session, "setup_intent")
        previous = f(f(session, "metadata"), "previous")
        if (f(session, "id") != checkout_id or f(session, "client_reference_id") != uid
                or f(session, "mode") != "setup" or f(session, "status") != "complete"
                or f(intent, "status") != "succeeded" or not previous
                or f(f(intent, "metadata"), "previous") != previous):
            raise PaymentConflict()
        for obj in (session, intent):
            if (f(obj, "livemode") is not False or stripe_reference(f(obj, "customer")) != customer
                    or any(f(f(obj, "metadata"), k) != v for k, v in meta.items())):
                raise PaymentConflict()
        card = stripe_reference(f(intent, "payment_method"))
        if not isinstance(card, str) or not re.fullmatch(r"pm_[A-Za-z0-9]+", card):
            raise PaymentConflict()
        if old == card:
            return {"updated": True}
        if previous != old:
            raise PaymentConflict()
        pm = stripe.PaymentMethod.retrieve(card, api_key=STRIPE_SECRET_KEY)
        if (f(pm, "livemode") is not False or f(pm, "type") != "card" or f(pm, "id") != card
                or stripe_reference(f(pm, "customer")) != customer):
            raise PaymentConflict()
        stripe.Subscription.modify(sid, default_payment_method=card, api_key=STRIPE_SECRET_KEY,
                                   idempotency_key="wl-save-" + hash_token(checkout_id))
        fresh = stripe.Subscription.retrieve(sid, api_key=STRIPE_SECRET_KEY)
        if (f(fresh, "livemode") is not False or stripe_reference(fresh) != sid
                or stripe_reference(f(fresh, "customer")) != customer
                or stripe_reference(f(fresh, "default_payment_method")) != card):
            raise PaymentConflict()
        return {"updated": True}


def recheck_pending_subscription(user_id):
    """Revalidar solo una suscripción pendiente de la sesión actual, sin crear cobros."""
    if not STRIPE_WEBHOOK_ENABLED or not STRIPE_SECRET_KEY.startswith("sk_test_"):
        return
    with psycopg.connect(BILLING_DATABASE_URL, password=BILLING_DATABASE_PASSWORD,
                         row_factory=dict_row) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        rows = con.execute("""
            SELECT s.id, s.stripe_subscription_id, s.stripe_customer_id, s.plan_id, s.status
            FROM public.subscriptions s JOIN public.membership_plans p ON p.id = s.plan_id
            WHERE s.user_id = %s AND s.status IN ('pending', 'past_due')
              AND s.stripe_subscription_id IS NOT NULL AND s.stripe_customer_id IS NOT NULL
              AND s.starts_at <= NOW() AND s.expires_at > NOW()
              AND p.stripe_price_id = %s
            LIMIT 2
        """, (user_id, STRIPE_PRICE_ID)).fetchall()
        if len(rows) != 1:
            return
        row = rows[0]
        sub_id = row["stripe_subscription_id"]
        if not sub_id.startswith("sub_"):
            return
        # No tomar identificadores, importes ni estados enviados por el navegador.
        remote = stripe.Subscription.retrieve(sub_id, api_key=STRIPE_SECRET_KEY)
        snap = stripe_subscription_snapshot(remote)
        if (snap["user_id"] != str(user_id) or snap["stripe_subscription_id"] != sub_id
                or snap["stripe_customer_id"] != row["stripe_customer_id"]):
            raise ValueError("Titularidad de suscripción no verificada")
        if snap["status"] != "active":
            return
        # Nunca sobreescribir una cancelación ni una actualización concurrente del webhook.
        con.execute("""
            UPDATE public.subscriptions SET status = 'active', updated_at = NOW()
            WHERE id = %s AND user_id = %s AND plan_id = %s AND status = %s
              AND stripe_subscription_id = %s AND stripe_customer_id = %s
              AND starts_at = %s AND expires_at = %s AND starts_at <= NOW() AND expires_at > NOW()
              AND canceled_at IS NULL
        """, (row["id"], user_id, row["plan_id"], row["status"], sub_id, row["stripe_customer_id"],
              snap["starts_at"], snap["expires_at"]))


def process_stripe_event(event):
    """Sincroniza una fotografia remota y registra el evento en la MISMA transaccion.

    El candado de transaccion serializa los webhooks de este proyecto para que
    las consultas remotas se obtengan en orden. Ante falla se revierte todo.
    """
    event_id = stripe_field(event, "id")
    kind = stripe_field(event, "type")
    if not isinstance(event_id, str) or not event_id.startswith("evt_") or len(event_id) > 255:
        raise ValueError("ID de evento no valido")
    if kind not in STRIPE_SUBSCRIPTION_EVENTS:
        return "ignored"
    if stripe_field(event, "livemode") is not False:
        raise ValueError("Evento ajeno a Sandbox")
    if not STRIPE_SECRET_KEY.startswith("sk_test_") or not STRIPE_PRICE_ID.startswith("price_"):
        raise RuntimeError("Stripe Sandbox no configurado")
    if kind == "checkout.session.completed":
        session = stripe_field(stripe_field(event, "data"), "object")
        if stripe_field(session, "mode") == "setup":
            meta = stripe_field(session, "metadata")
            if stripe_field(meta, "purpose") != CARD_PURPOSE:
                return "ignored"
            try:
                uid = str(uuid.UUID(str(stripe_field(meta, "user"))))
                payment_action(uid, "finish", stripe_field(session, "id"))
                return "card_updated"
            except PaymentConflict:
                return "obsolete"
    subscription_id = stripe_event_subscription_id(event)
    if not subscription_id or not subscription_id.startswith("sub_"):
        raise RuntimeError("Evento sin referencia a suscripcion; reintentar")
    if not BILLING_DATABASE_URL or not BILLING_DATABASE_PASSWORD:
        raise RuntimeError("Conexion comercial no disponible")

    with psycopg.connect(BILLING_DATABASE_URL, password=BILLING_DATABASE_PASSWORD,
                         row_factory=dict_row) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        # Bloqueo transaccional para prevenir carreras entre eventos y fotografias
        # de estado: se libera automaticamente al confirmar o revertir.
        con.execute("SELECT pg_advisory_xact_lock(73861204)")
        duplicate = con.execute(
            "SELECT 1 FROM public.stripe_webhook_events WHERE event_id = %s",
            (event_id,)).fetchone()
        if duplicate:
            return "duplicate"

        subscription = stripe.Subscription.retrieve(subscription_id, api_key=STRIPE_SECRET_KEY)
        # La factura del evento debe referirse a la misma suscripcion.
        # Si es una factura anterior, el snapshot remoto sigue siendo la fuente
        # de verdad, pero nunca se debe usar la factura vieja para otorgar acceso.
        if kind.startswith("invoice."):
            invoice_obj = stripe_field(stripe_field(event, "data", {}), "object", {})
            event_customer = stripe_reference(stripe_field(invoice_obj, "customer"))
            subscription_customer = stripe_reference(stripe_field(subscription, "customer"))
            if not event_customer or event_customer != subscription_customer:
                raise ValueError("Cliente de factura del evento no corresponde")
        snapshot = stripe_subscription_snapshot(subscription)
        with auth_connect() as auth:
            user = auth.execute("SELECT id FROM public.users WHERE id = %s",
                                (snapshot["user_id"],)).fetchone()
        if not user:
            raise RuntimeError("Usuario de la suscripcion no encontrado")

        plan = con.execute("""
            SELECT id FROM public.membership_plans
            WHERE stripe_price_id = %s
        """, (snapshot["plan_price"],)).fetchall()
        if len(plan) != 1:
            raise RuntimeError("Precio Stripe sin plan unico")

        existing = con.execute("""
            SELECT id, user_id, stripe_customer_id
            FROM public.subscriptions WHERE stripe_subscription_id = %s
            FOR UPDATE
        """, (snapshot["stripe_subscription_id"],)).fetchone()
        if existing:
            if (str(existing["user_id"]) != snapshot["user_id"]
                    or (existing["stripe_customer_id"] is not None
                        and existing["stripe_customer_id"] != snapshot["stripe_customer_id"])):
                raise RuntimeError("Conflicto de titularidad Stripe")
            con.execute("""
                UPDATE public.subscriptions
                SET status = %s, starts_at = %s, expires_at = %s,
                    stripe_customer_id = %s, plan_id = %s,
                    updated_at = NOW(),
                    canceled_at = CASE WHEN %s = 'canceled'
                        THEN COALESCE(canceled_at, NOW()) ELSE NULL END
                WHERE id = %s
            """, (snapshot["status"], snapshot["starts_at"], snapshot["expires_at"],
                  snapshot["stripe_customer_id"], plan[0]["id"], snapshot["status"],
                  existing["id"]))
        else:
            # No reutilizar membresias manuales sin ID de Stripe.
            con.execute("""
                INSERT INTO public.subscriptions
                    (user_id, plan_id, status, starts_at, expires_at,
                     stripe_customer_id, stripe_subscription_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (snapshot["user_id"], plan[0]["id"], snapshot["status"],
                  snapshot["starts_at"], snapshot["expires_at"],
                  snapshot["stripe_customer_id"], snapshot["stripe_subscription_id"]))
        # La clave primaria garantiza idempotencia; si falla alguna operacion,
        # la insercion y la actualizacion se revierten juntas.
        con.execute("""
            INSERT INTO public.stripe_webhook_events (event_id, event_type)
            VALUES (%s, %s)
        """, (event_id, kind))
    # La sincronización de acceso debe estar confirmada antes de encolar el aviso.
    try:
        membership_mail.enqueue(event, subscription, snapshot, stripe_field, stripe_reference)
    except Exception as exc:
        print("Aviso Sandbox no encolado", type(exc).__name__, flush=True)
    return "processed"


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_email(email):
    return isinstance(email, str) and len(email) <= 254 and bool(
        re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
    )


def user_from_token(token):
    if not token or len(token) > 256:
        return None
    try:
        with auth_connect() as con:
            row = con.execute("""
                SELECT user_id FROM public.auth_sessions
                WHERE token_hash = %s
                  AND revoked_at IS NULL AND expires_at > NOW()
            """, (hash_token(token),)).fetchone()
            return str(row["user_id"]) if row else None
    except psycopg.Error as exc:
        print("ERROR en autenticación:", type(exc).__name__)
        return None


class Handler(SimpleHTTPRequestHandler):

    def auth_token(self):
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            return authorization[7:].strip(), "bearer"
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
            item = cookies.get("workoutlog_session")
            return (item.value, "cookie") if item else (None, None)
        except Exception:
            return None, None

    def require_user(self, mutation=False):
        if not MULTIUSER:
            return True
        token, source = self.auth_token()
        if mutation and source == "cookie":
            # La protección SameSite no sustituye verificación de origen.
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if not origin or not host:
                self.send_json(403, {"ok": False, "error": "Origen requerido"})
                return False
            parsed = urlsplit(origin)
            if parsed.netloc.lower() != host.lower() or parsed.scheme not in ("https", "http"):
                self.send_json(403, {"ok": False, "error": "Origen no autorizado"})
                return False
            if COOKIE_SECURE and parsed.scheme != "https":
                self.send_json(403, {"ok": False, "error": "HTTPS requerido"})
                return False
        user_id = user_from_token(token)
        if not user_id:
            self.send_json(401, {"ok": False, "error": "Inicio de sesión requerido"})
            return False
        ACTIVE_USER.set(user_id)
        return True

    def require_shortcut_user(self):
        """Autoriza únicamente tokens dedicados de Atajos, nunca cookies web."""
        if not MULTIUSER:
            return True  # Compatibilidad con la versión antigua de un solo usuario.
        authorization = self.headers.get("Authorization", "")
        if not authorization.startswith("Bearer wlsc_"):
            self.send_json(401, {"ok": False, "error": "Token de Atajo requerido"})
            return False
        token = authorization[7:].strip()
        if len(token) > 128 or len(token) < 35:
            self.send_json(401, {"ok": False, "error": "Token de Atajo inválido"})
            return False
        try:
            with auth_connect() as con:
                row = con.execute("""
                    SELECT user_id FROM public.shortcut_tokens
                    WHERE token_hash = %s AND revoked_at IS NULL AND expires_at > NOW()
                """, (hash_token(token),)).fetchone()
                if row:
                    con.execute("""
                        UPDATE public.shortcut_tokens SET last_used_at = NOW()
                        WHERE token_hash = %s
                    """, (hash_token(token),))
            if not row:
                self.send_json(401, {"ok": False, "error": "Token de Atajo inválido o vencido"})
                return False
            ACTIVE_USER.set(str(row["user_id"]))
            return True
        except psycopg.Error as exc:
            print("ERROR validando token Atajo:", type(exc).__name__)
            self.send_json(503, {"ok": False, "error": "Autenticación de Atajos no disponible"})
            return False

    
    def require_membership(self):
        """Falla cerrado: ninguna incidencia permite saltar la membresía."""
        if not MULTIUSER:
            return True
        try:
            authorized = billing_membership_active(ACTIVE_USER.get())
        except (psycopg.Error, RuntimeError) as exc:
            print("ERROR verificando membresía:", type(exc).__name__)
            self.send_json(503, {"ok": False, "error": "Validación de membresía temporalmente no disponible"})
            return False
        if not authorized:
            self.send_json(402, {"ok": False, "error": "Se requiere una membresía vigente"})
            return False
        return True



          

    def shortcut_tokens_list(self):
        try:
            with auth_connect() as con:
                rows = con.execute("""
                    SELECT id, label, created_at, expires_at, last_used_at, revoked_at
                    FROM public.shortcut_tokens WHERE user_id = %s
                    ORDER BY created_at DESC LIMIT 30
                """, (ACTIVE_USER.get(),)).fetchall()
            return self.send_json(200, {"ok": True, "tokens": [
                {k: (v.isoformat() if hasattr(v, "isoformat") else str(v) if v is not None else None)
                 for k, v in row.items()} for row in rows
            ]})
        except psycopg.Error as exc:
            print("ERROR listando tokens Atajo:", type(exc).__name__)
            return self.send_json(503, {"ok": False, "error": "Servicio de Atajos no disponible"})

    def shortcut_token_issue(self):
        if self.auth_token()[1] != "cookie":
            return self.send_json(403, {"ok": False, "error": "Inicia sesión en el navegador"})
        try:
            body = self.request_json()
            label = str(body.get("label", "Mi iPhone")).strip()
            if not label or len(label) > 60:
                return self.send_json(400, {"ok": False, "error": "Nombre de dispositivo inválido"})
            token = "wlsc_" + secrets.token_urlsafe(32)
            with auth_connect() as con:
                recovery.lock_user(con, ACTIVE_USER.get())
                cookie, source = self.auth_token()
                if source != "cookie" or not cookie or not con.execute("""
                    SELECT 1 FROM public.auth_sessions
                    WHERE user_id = %s AND token_hash = %s AND revoked_at IS NULL
                      AND expires_at > NOW()
                """, (ACTIVE_USER.get(), hash_token(cookie))).fetchone():
                    return self.send_auth_json(401, {"ok": False, "error": "Vuelve a iniciar sesión."})
                count = con.execute("""
                    SELECT COUNT(*) AS total FROM public.shortcut_tokens
                    WHERE user_id = %s AND revoked_at IS NULL AND expires_at > NOW()
                """, (ACTIVE_USER.get(),)).fetchone()["total"]
                if count >= 3:
                    return self.send_json(409, {"ok": False, "error": "Máximo de 3 dispositivos activos"})
                row = con.execute("""
                    INSERT INTO public.shortcut_tokens (user_id, label, token_hash, expires_at)
                    VALUES (%s, %s, %s, NOW() + INTERVAL '180 days')
                    RETURNING id, expires_at
                """, (ACTIVE_USER.get(), label, hash_token(token))).fetchone()
            return self.send_auth_json(201, {
                "ok": True, "id": str(row["id"]), "token": token,
                "expiresAt": row["expires_at"].isoformat(),
                "message": "Guarda el token: solo se muestra una vez"
            })
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"ok": False, "error": str(exc)})
        except psycopg.Error as exc:
            print("ERROR creando token Atajo:", type(exc).__name__)
            return self.send_json(503, {"ok": False, "error": "Servicio de Atajos no disponible"})

    def shortcut_token_revoke(self):
        if self.auth_token()[1] != "cookie":
            return self.send_json(403, {"ok": False, "error": "Inicia sesión en el navegador"})
        try:
            token_id = str(self.request_json().get("id", ""))
            uuid.UUID(token_id)
            with auth_connect() as con:
                row = con.execute("""
                    UPDATE public.shortcut_tokens SET revoked_at = NOW()
                    WHERE id = %s AND user_id = %s AND revoked_at IS NULL
                    RETURNING id
                """, (token_id, ACTIVE_USER.get())).fetchone()
            if row is None:
                return self.send_json(404, {"ok": False, "error": "Dispositivo no encontrado"})
            return self.send_json(200, {"ok": True, "message": "Acceso revocado"})
        except (ValueError, UnicodeError, json.JSONDecodeError):
            return self.send_json(400, {"ok": False, "error": "Identificador inválido"})
        except psycopg.Error as exc:
            print("ERROR revocando token Atajo:", type(exc).__name__)
            return self.send_json(503, {"ok": False, "error": "Servicio de Atajos no disponible"})

    def send_auth_json(self, status, payload, cookie=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def set_login_cookie(self, token, max_age=604800):
        security = "; Secure" if COOKIE_SECURE else ""
        return (f"workoutlog_session={token}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age={max_age}{security}")

    def request_json(self):
        size = self.headers.get("Content-Length", "0")
        try:
            length = int(size)
        except ValueError:
            raise ValueError("Content-Length inválido")
        if not 0 < length <= 16384:
            raise ValueError("Tamaño de petición inválido")
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Se esperaba un objeto JSON")
        return value

    def issue_session(self, user_id, verified_hash):
        token = secrets.token_urlsafe(32)
        with auth_connect() as con:
            recovery.lock_user(con, user_id)
            if not con.execute("""
                SELECT 1 FROM public.users WHERE id = %s AND password_hash = %s
            """, (user_id, verified_hash)).fetchone():
                return None
            con.execute("""
                INSERT INTO public.auth_sessions (user_id, token_hash, expires_at)
                VALUES (%s, %s, NOW() + INTERVAL '7 days')
            """, (user_id, hash_token(token)))
        return token

    def register_user(self):
        try:
            data = self.request_json()
            email = str(data.get("email", "")).strip().lower()
            password = data.get("password", "")
            if not valid_email(email) or not isinstance(password, str) or not 12 <= len(password) <= 128:
                return self.send_json(400, {"ok": False, "error": "Correo inválido o contraseña fuera de 12 a 128 caracteres"})
            password_hash = PASSWORD_HASHER.hash(password)
            with auth_connect() as con:
                row = con.execute("""
                    INSERT INTO public.users (email, password_hash)
                    VALUES (%s, %s) RETURNING id
                """, (email, password_hash)).fetchone()
            # No iniciar sesión automáticamente hasta validar la configuración.
            return self.send_json(201, {"ok": True, "message": "Cuenta registrada", "id": str(row["id"])})
        except psycopg.errors.UniqueViolation:
            return self.send_json(409, {"ok": False, "error": "No se pudo registrar ese correo"})
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            print("ERROR registro:", type(exc).__name__)
            return self.send_json(500, {"ok": False, "error": "No se pudo completar el registro"})

    def login_user(self):
        try:
            data = self.request_json()
            email = str(data.get("email", "")).strip().lower()
            password = data.get("password")
            if not valid_email(email) or not isinstance(password, str):
                return self.send_json(400, {"ok": False, "error": "Datos inválidos"})
            key = (self.client_address[0], email)
            now = datetime.now(timezone.utc).timestamp()
            with LOGIN_LOCK:
                count, until = LOGIN_FAILURES.get(key, (0, 0))
                if count >= 5 and now < until:
                    return self.send_json(429, {"ok": False, "error": "Demasiados intentos; inténtalo después"})
            with auth_connect() as con:
                row = con.execute("""
                    SELECT id, password_hash FROM public.users WHERE email = %s
                """, (email,)).fetchone()
            verified = False
            if row and row.get("password_hash"):
                try:
                    verified = PASSWORD_HASHER.verify(row["password_hash"], password)
                except (VerifyMismatchError, VerificationError, ValueError):
                    pass
            if not verified:
                with LOGIN_LOCK:
                    count, _ = LOGIN_FAILURES.get(key, (0, 0))
                    LOGIN_FAILURES[key] = (count + 1, now + 900)
                return self.send_json(401, {"ok": False, "error": "Credenciales incorrectas"})
            with LOGIN_LOCK:
                LOGIN_FAILURES.pop(key, None)
            token = self.issue_session(row["id"], row["password_hash"])
            if not token:
                return self.send_auth_json(401, {"ok": False, "error": "Vuelve a iniciar sesión."})
            # Bearer permite probar los endpoints sin interfaz; NO compartir el token.
            return self.send_auth_json(200, {"ok": True, "message": "Sesión iniciada", "token": token},
                                       cookie=self.set_login_cookie(token))
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            print("ERROR login:", type(exc).__name__)
            return self.send_json(500, {"ok": False, "error": "No fue posible iniciar sesión"})

    def logout_user(self):
        token, source = self.auth_token()
        if not token:
            return self.send_json(401, {"ok": False, "error": "Sesión requerida"})
        if source == "cookie":
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            parsed = urlsplit(origin)
            if not origin or parsed.netloc.lower() != host.lower() or (COOKIE_SECURE and parsed.scheme != "https"):
                return self.send_json(403, {"ok": False, "error": "Origen inválido"})
        try:
            with auth_connect() as con:
                con.execute("""
                    UPDATE public.auth_sessions SET revoked_at = NOW()
                    WHERE token_hash = %s AND revoked_at IS NULL
                """, (hash_token(token),))
            return self.send_auth_json(200, {"ok": True}, cookie=self.set_login_cookie("", 0))
        except Exception as exc:
            print("ERROR logout:", type(exc).__name__)
            return self.send_json(500, {"ok": False, "error": "No se pudo cerrar sesión"})

    def translate_path(self, path):
        clean = urlparse(path).path.lstrip("/") or "index.html"
        candidate = (PUBLIC_DIR / clean).resolve()
        root = PUBLIC_DIR.resolve()
        if not candidate.is_relative_to(root):
            return str(root / "__not_found__")
        return str(candidate)

    def send_json(self, status, payload):
        body = json.dumps(
            payload,
            ensure_ascii=False,
            indent=2
        ).encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8"
        )
        self.send_header(
            "Content-Length",
            str(len(body))
        )
        self.send_header(
            "Cache-Control",
            "no-store"
        )
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Longitud inválida") from exc
        if length < 1 or length > 1024 * 1024:
            raise ValueError("La petición excede el tamaño permitido")
        raw = self.rfile.read(length)

        return json.loads(
            raw.decode("utf-8")
        )

    def payment_recovery(self):
        if not self.require_user(mutation=True):
            return
        if (self.auth_token()[1] != "cookie" or self.headers.get("Origin") != RENEWAL_ORIGIN
                or self.headers.get("Host", "").lower() != urlsplit(RENEWAL_ORIGIN).netloc
                or self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"):
            return self.send_json(403, {"ok": False, "error": "Usa tu sesión web de Sandbox."})
        try:
            data = self.request_json()
            action = data.get("action")
            fields = {"action", "session"} if action == "finish" else {"action"}
            if (action not in ("invoice", "card", "finish") or set(data) != fields
                    or not isinstance(data.get("session", ""), str)):
                raise ValueError()
        except (ValueError, RecursionError):
            return self.send_json(400, {"ok": False, "error": "Solicitud inválida."})
        try:
            uid = str(uuid.UUID(str(ACTIVE_USER.get())))
            result = payment_action(uid, action, data.get("session"))
        except PaymentConflict:
            return self.send_json(409, {"ok": False, "error": "Verifica el estado de tu factura."})
        except (stripe.StripeError, psycopg.Error, ValueError, RuntimeError, TypeError,
                OverflowError, AttributeError, KeyError) as exc:
            print("Factura no disponible:", type(exc).__name__, flush=True)
            return self.send_json(503, {"ok": False, "error": "No pudimos verificar la factura."})
        return self.send_json(200, {"ok": True, **result})

    def membership_renewal(self, change=False):
        if not self.require_user(mutation=change):
            return
        token, source = self.auth_token()
        if (source != "cookie" or self.headers.get("Host", "").lower() != urlsplit(RENEWAL_ORIGIN).netloc
                or (change and self.headers.get("Origin") != RENEWAL_ORIGIN)):
            return self.send_json(403, {"ok": False, "error": "Usa tu sesión web de Sandbox."})
        if (not MULTIUSER or not COOKIE_SECURE or not STRIPE_WEBHOOK_ENABLED
                or os.getenv("WORKOUTLOG_PUBLIC_BASE_URL", "").rstrip("/") != RENEWAL_ORIGIN
                or not STRIPE_SECRET_KEY.startswith("sk_test_") or not STRIPE_PRICE_ID.startswith("price_")
                or not BILLING_DATABASE_URL or not BILLING_DATABASE_PASSWORD):
            return self.send_json(503, {"ok": False, "error": "Renovación no disponible."})
        data = None
        if change:
            try:
                if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                    raise ValueError()
                data = self.request_json()
                if (set(data) != {"cancelAtPeriodEnd", "revision"}
                        or type(data["cancelAtPeriodEnd"]) is not bool
                        or not isinstance(data["revision"], str)
                        or not re.fullmatch(r"[0-9]{10}[0-9a-f]{24}[.][0-9a-f]{64}", data["revision"])):
                    raise ValueError()
            except (ValueError, RecursionError):
                return self.send_json(400, {"ok": False, "error": "Confirmación inválida."})
        try:
            reply = manage_renewal(str(uuid.UUID(str(ACTIVE_USER.get()))), token, data)
        except RenewalConflict:
            return self.send_json(409, {"ok": False, "error": "Vuelve a consultar tu membresía."})
        except (psycopg.Error, stripe.StripeError, ValueError, RuntimeError, OverflowError,
                AttributeError, TypeError, KeyError) as exc:
            print("Renovación no verificada:", type(exc).__name__, flush=True)
            return self.send_json(503, {"ok": False, "error": "No pudimos verificar tu renovación."})
        return self.send_json(200, reply)

    def do_GET(self):
        ACTIVE_USER.set(None)
        path = urlparse(self.path).path

        if path == "/api/health":
            return self.send_json(
                200,
                {
                    "ok": True,
                    "message": "WorkoutLog funcionando",
                    "database": (
                        "postgresql"
                        if is_postgres()
                        else "sqlite"
                    )
                }
            )

        if MULTIUSER and path == "/api/auth/me":
            if not self.require_user():
                return
            return self.send_json(200, {"ok": True, "userId": ACTIVE_USER.get()})

        if MULTIUSER and path == RENEWAL_PATH:
            return self.membership_renewal()

        if MULTIUSER and path == "/api/membership":
            if not self.require_user():
                return
            try:
                return self.send_json(200, membership_result(ACTIVE_USER.get()))
            except (psycopg.Error, RuntimeError) as exc:
                print("ERROR consultando membresía:", type(exc).__name__, str(exc), flush=True)

                return self.send_json(503, {"ok": False, "error": "Membresías no disponibles"})

        if MULTIUSER and path == "/api/shortcut-tokens":
            if not self.require_user():
                return
            if not self.require_membership():
                return
            return self.shortcut_tokens_list()

        if path == "/api/sessions":
            if not self.require_user():
                return
            if not self.require_membership():
                return
            return self.get_sessions()

        if path == "/api/stats":
            if not self.require_user():
                return
            if not self.require_membership():
                return
            return self.get_stats()

        if path == "/":
            self.path = "/index.html"

        return super().do_GET()


    def create_stripe_checkout(self):
        if not MULTIUSER:
            return self.send_json(
                503,
                {"ok": False, "error": "Modo multiusuario requerido"}
            )

        if not self.require_user(mutation=True):
            return

        user_id = ACTIVE_USER.get()

        if not user_id:
            return self.send_json(
                401,
                {"ok": False, "error": "Autenticacion requerida"}
            )

        if (
            not STRIPE_SECRET_KEY.startswith("sk_test_")
            or not STRIPE_PRICE_ID.startswith("price_")
            or not BILLING_DATABASE_URL
            or not BILLING_DATABASE_PASSWORD
        ):
            return self.send_json(
                503,
                {"ok": False, "error": "Checkout Sandbox no configurado"}
            )

        try:
            if has_overdue_subscription(user_id):
                return self.send_json(409, {"ok": False, "error": "Hay una factura pendiente."})
            from checkout_puente_sandbox_v4 import (
                preparar_checkout_sandbox_v4
            )

            resultado = preparar_checkout_sandbox_v4(
                user_id,
                STRIPE_PRICE_ID,
                STRIPE_SECRET_KEY,
                BILLING_DATABASE_URL,
                BILLING_DATABASE_PASSWORD
            )

            if (
                not isinstance(resultado, dict)
                or resultado.get("status")
                not in ("created", "verified")
            ):
                raise RuntimeError("Estado Checkout no confirmado")

            sesion = resultado.get("session")

            if not isinstance(sesion, dict):
                raise RuntimeError("Sesion Checkout invalida")

            url = sesion.get("url")

            if (
                not isinstance(url, str)
                or not url.startswith("https://checkout.stripe.com/")
            ):
                raise RuntimeError("URL Checkout no verificada")

            return self.send_json(
                200,
                {"ok": True, "url": url}
            )

        except Exception as exc:
            print(
                "CHECKOUT PROTEGIDO:",
                type(exc).__name__
            )

            return self.send_json(
                503,
                {
                    "ok": False,
                    "error": "Checkout pendiente de verificacion"
                }
            )


    def receive_stripe_webhook(self):
        if not STRIPE_WEBHOOK_SECRET.startswith("whsec_"):
            return self.send_json(503, {"ok": False, "error": "Webhook no configurado"})

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.send_json(400, {"ok": False, "error": "Longitud invalida"})

        if length < 1 or length > 1048576:
            return self.send_json(400, {"ok": False, "error": "Tamano invalido"})

        payload = self.rfile.read(length)
        signature = self.headers.get("Stripe-Signature", "")

        try:
            event = stripe.Webhook.construct_event(
                payload, signature, STRIPE_WEBHOOK_SECRET
            )
        except (ValueError, stripe.error.SignatureVerificationError):
            return self.send_json(400, {"ok": False, "error": "Firma invalida"})

        if not STRIPE_WEBHOOK_ENABLED:
            return self.send_json(503, {"ok": False, "error": "Procesamiento deshabilitado hasta pruebas"})
        try:
            outcome = process_stripe_event(event)
            return self.send_json(200, {"ok": True, "result": outcome})
        except ValueError as exc:
            print("WEBHOOK invalido:", str(exc))
            return self.send_json(400, {"ok": False, "error": "Evento invalido"})
        except (psycopg.Error, RuntimeError, stripe.StripeError, OverflowError) as exc:
            print("ERROR webhook:", type(exc).__name__, str(exc)[:160])
            return self.send_json(503, {"ok": False, "error": "Sincronizacion pendiente; reintentar"})

    def do_POST(self):
        ACTIVE_USER.set(None)
        path = urlparse(self.path).path



        if MULTIUSER and path == RENEWAL_PATH:
            return self.membership_renewal(change=True)

        if MULTIUSER and path == PAYMENT_PATH:
            return self.payment_recovery()

        if MULTIUSER and path == "/api/membership/recheck":
            if not self.require_user(mutation=True):
                return
            try:
                user_id = ACTIVE_USER.get()
                if not billing_membership_active(user_id):
                    recheck_pending_subscription(user_id)
                return self.send_json(200, membership_result(user_id))
            except (psycopg.Error, RuntimeError, ValueError, stripe.StripeError, OverflowError) as exc:
                print("Revisión de membresía no disponible:", type(exc).__name__, flush=True)
                return self.send_json(503, {"ok": False, "error": "Verificación pendiente"})

        if path == "/api/stripe/webhook":
            return self.receive_stripe_webhook()

        if path == "/api/stripe/checkout":
            return self.create_stripe_checkout()

        if MULTIUSER and path in (recovery.REQUEST, recovery.RESET):
            return recovery.handle(self, path, auth_connect, PASSWORD_HASHER)
        if MULTIUSER and path == "/api/auth/register":
            return self.register_user()
        if MULTIUSER and path == "/api/auth/login":
            return self.login_user()
        if MULTIUSER and path == "/api/auth/logout":
            return self.logout_user()

        if MULTIUSER and path == "/api/shortcut-tokens":
            if not self.require_user(mutation=True):
                return
            if not self.require_membership():
                return
            return self.shortcut_token_issue()

        if MULTIUSER and path == "/api/shortcut-tokens/revoke":
            if not self.require_user(mutation=True):
                return
            if not self.require_membership():
                return
            return self.shortcut_token_revoke()

        if path == "/api/sessions":
            if not self.require_user(mutation=True):
                return
            if not self.require_membership():
                return
            return self.create_session()

        if path == "/api/shortcut-workout":
            if not self.require_shortcut_user():
                return
            if not self.require_membership():
                return
            return self.create_shortcut_workout()

        return self.send_json(
            404,
            {
                "ok": False,
                "error": "Ruta no encontrada"
            }
        )

    def do_PUT(self):
        ACTIVE_USER.set(None)
        path = urlparse(self.path).path
        if path.startswith("/api/exercises/"):
            if not self.require_user(mutation=True):
                return
            if not self.require_membership():
                return
            exercise_id = path[len("/api/exercises/"):]
            if not exercise_id or "/" in exercise_id:
                return self.send_json(404, {"ok": False, "message": "Ejercicio no encontrado."})
            return self.update_exercise(exercise_id)
        return self.send_json(404, {"ok": False, "message": "Ruta no encontrada."})

    def update_exercise(self, exercise_id):
        try:
            uuid.UUID(exercise_id)
            body = self.read_json_body()
            if not isinstance(body, dict):
                raise ValueError("El cuerpo debe ser un objeto.")
            name = str(body.get("name", "")).strip()
            group = str(body.get("muscleGroup", "")).strip()
            if not name or len(name) > 150 or not group or len(group) > 60:
                raise ValueError("Nombre o grupo muscular inválido.")
            cardio = group.casefold() == "cardio"
            keys = ("durationMinutes", "distanceKm") if cardio else ("sets", "reps", "weightKg")
            values = {}
            for key in keys:
                raw = body.get(key, 0)
                val = float(raw)
                if not (0 <= val <= 1000000) or not math.isfinite(val):
                    raise ValueError("Las métricas deben ser números válidos no negativos.")
                if key in ("sets", "reps", "durationMinutes") and not val.is_integer():
                    raise ValueError("Series, repeticiones y duración deben ser enteros.")
                values[key] = int(val) if key in ("sets", "reps", "durationMinutes") else val
            if cardio:
                if values["durationMinutes"] <= 0 and values["distanceKm"] <= 0:
                    raise ValueError("Cardio necesita duración o distancia.")
            elif values["sets"] <= 0 or values["reps"] <= 0:
                raise ValueError("Fuerza necesita series y repeticiones mayores que cero.")
        except (ValueError, TypeError, OverflowError) as exc:
            return self.send_json(400, {"ok": False, "message": str(exc)})

        con = connect()
        p = sql_placeholder()
        try:
            original = con.execute(
                f"SELECT session_id FROM exercises WHERE id = {p}", (exercise_id,)
            ).fetchone()
            if original is None:
                return self.send_json(404, {"ok": False, "message": "Ejercicio no encontrado."})
            session_id = original["session_id"]
            fields = {
                "name": name, "muscle_group": group,
                "sets": 0 if cardio else values["sets"],
                "reps": 0 if cardio else values["reps"],
                "weight_kg": 0 if cardio else values["weightKg"],
                "duration_minutes": values["durationMinutes"] if cardio else 0,
                "distance_km": values["distanceKm"] if cardio else 0,
            }
            assignments = ", ".join(f"{col} = {p}" for col in fields)
            con.execute(
                f"UPDATE exercises SET {assignments} WHERE id = {p} AND session_id = {p}",
                tuple(fields.values()) + (exercise_id, session_id)
            )
            siblings = con.execute(
                f"SELECT muscle_group, duration_minutes FROM exercises WHERE session_id = {p}",
                (session_id,)
            ).fetchall()
            groups = {str(row["muscle_group"]).strip() for row in siblings if row["muscle_group"]}
            activity = next(iter(groups)) if len(groups) == 1 else "Mixto" if groups else "Entrenamiento"
            duration = sum(max(0, int(row["duration_minutes"] or 0)) for row in siblings)
            con.execute(
                f"UPDATE sessions SET activity = {p}, total_duration_minutes = {p} WHERE id = {p}",
                (activity, duration, session_id)
            )
            con.commit()
            return self.send_json(200, {"ok": True, "message": "Ejercicio actualizado.", "id": exercise_id})
        except Exception as exc:
            con.rollback()
            print("ERROR AL EDITAR:", repr(exc))
            return self.send_json(500, {"ok": False, "message": "No se pudieron guardar los cambios."})
        finally:
            con.close()

    def get_sessions(self):
        con = connect()

        try:
            sessions = con.execute("""
                SELECT *
                FROM sessions
                ORDER BY started_at DESC
            """).fetchall()

            result = []
            placeholder = sql_placeholder()

            for session in sessions:
                exercises = con.execute(
                    f"""
                    SELECT *
                    FROM exercises
                    WHERE session_id = {placeholder}
                    """,
                    (session["id"],)
                ).fetchall()

                result.append(
                    session_to_dict(
                        session,
                        exercises
                    )
                )

            return self.send_json(
                200,
                result
            )

        finally:
            con.close()

    def create_session(self):
        try:
            body = self.read_json_body()

        except Exception as exc:
            return self.send_json(
                400,
                {
                    "ok": False,
                    "error": "JSON inválido",
                    "detail": str(exc)
                }
            )

        activity = str(
            body.get(
                "activity",
                ""
            )
        ).strip()

        intensity = str(
            body.get(
                "intensity",
                "Moderada"
            )
        ).strip() or "Moderada"

        notes = str(
            body.get(
                "notes",
                ""
            )
        ).strip()

        exercises = body.get(
            "exercises",
            []
        )

        total_duration = safe_int(
            body.get(
                "totalDurationMinutes",
                0
            )
        )

        if not activity:
            return self.send_json(
                400,
                {
                    "ok": False,
                    "error": "Falta activity"
                }
            )

        if not isinstance(
            exercises,
            list
        ) or not exercises:
            return self.send_json(
                400,
                {
                    "ok": False,
                    "error": "Faltan ejercicios"
                }
            )

        return self.save_workout(
            activity=activity,
            exercises=exercises,
            duration=total_duration,
            intensity=intensity,
            notes=notes
        )

    def create_shortcut_workout(self):
        try:
            body = self.read_json_body()


        except Exception as exc:
            return self.send_json(
                400,
                {
                    "ok": False,
                    "message": "No pude leer los datos del iPhone.",
                    "detail": str(exc)
                }
            )

        exercises = body.get(
            "exercises",
            []
        )

        intensity = str(
            body.get(
                "intensity",
                "Moderada"
            )
        ).strip() or "Moderada"

        notes = str(
            body.get(
                "notes",
                ""
            )
        ).strip()

        duration = safe_int(
            body.get(
                "durationMinutes",
                body.get(
                    "totalDurationMinutes",
                    0
                )
            )
        )

        if not isinstance(
            exercises,
            list
        ):
            return self.send_json(
                400,
                {
                    "ok": False,
                    "message": "exercises debe ser una lista."
                }
            )

        if not exercises:
            return self.send_json(
                400,
                {
                    "ok": False,
                    "message": "No hay ejercicios."
                }
            )

        groups = []
        for exercise in exercises:
            if isinstance(exercise, dict):
                group = str(exercise.get("muscleGroup", "")).strip()
                if group and group not in groups:
                    groups.append(group)

        if len(groups) == 1:
            activity = groups[0]
        elif len(groups) > 1:
            activity = "Mixto"
        else:
            activity = str(body.get("activity", "Entrenamiento")).strip() or "Entrenamiento"

        if duration == 0:
            duration = sum(
                max(
                    0,
                    safe_int(
                        exercise.get(
                            "durationMinutes",
                            0
                        )
                    )
                )
                for exercise in exercises
                if isinstance(exercise, dict)
            )

        return self.save_workout(
            activity=activity,
            exercises=exercises,
            duration=duration,
            intensity=intensity,
            notes=notes
        )

    def save_workout(
        self,
        activity,
        exercises,
        duration,
        intensity,
        notes
    ):
        session_id = str(
            uuid.uuid4()
        )

        started_at = (
            datetime
            .now(timezone.utc)
            .isoformat()
            .replace(
                "+00:00",
                "Z"
            )
        )

        con = connect()
        placeholder = sql_placeholder()

        try:
            con.execute(
                f"""
                INSERT INTO sessions
                (
                    id,
                    activity,
                    started_at,
                    total_duration_minutes,
                    intensity,
                    notes
                    {", user_id" if MULTIUSER else ""}
                )
                VALUES (
                    {placeholder},
                    {placeholder},
                    {placeholder},
                    {placeholder},
                    {placeholder},
                    {placeholder}
                    {", " + placeholder if MULTIUSER else ""}
                )
                """,
                (
                    session_id,
                    activity,
                    started_at,
                    max(0, duration),
                    intensity,
                    notes
                ) + ((ACTIVE_USER.get(),) if MULTIUSER else ())
            )

            saved_count = 0

            for exercise in exercises:
                if not isinstance(
                    exercise,
                    dict
                ):
                    continue

                name = str(
                    exercise.get(
                        "name",
                        ""
                    )
                ).strip()

                if not name:
                    continue

                sets = max(
                    0,
                    safe_int(
                        exercise.get(
                            "sets",
                            0
                        )
                    )
                )

                reps = max(
                    0,
                    safe_int(
                        exercise.get(
                            "reps",
                            0
                        )
                    )
                )

                weight = max(
                    0.0,
                    safe_float(
                        exercise.get(
                            "weightKg",
                            0
                        )
                    )
                )

                exercise_duration = max(
                    0,
                    safe_int(
                        exercise.get(
                            "durationMinutes",
                            0
                        )
                    )
                )

                exercise_distance = max(
                    0.0,
                    safe_float(
                        exercise.get(
                            "distanceKm",
                            0
                        )
                    )
                )

                muscle_group = str(
                    exercise.get(
                        "muscleGroup",
                        activity
                    )
                ).strip() or activity

                con.execute(
                    f"""
                    INSERT INTO exercises
                    (
                        id,
                        session_id,
                        name,
                        sets,
                        reps,
                        weight_kg,
                        duration_minutes,
                        distance_km,
                        muscle_group
                    )
                    VALUES (
                        {placeholder},
                        {placeholder},
                        {placeholder},
                        {placeholder},
                        {placeholder},
                        {placeholder},
                        {placeholder},
                        {placeholder},
                        {placeholder}
                    )
                    """,
                    (
                        str(
                            uuid.uuid4()
                        ),
                        session_id,
                        name,
                        sets,
                        reps,
                        weight,
                        exercise_duration,
                        exercise_distance,
                        muscle_group
                    )
                )

                saved_count += 1

            if saved_count == 0:
                con.rollback()

                return self.send_json(
                    400,
                    {
                        "ok": False,
                        "message": "No encontré ejercicios válidos."
                    }
                )

            # Leer antes del commit: SET LOCAL de RLS vive solo durante la transacción.
            session = con.execute(
                f"""
                SELECT *
                FROM sessions
                WHERE id = {placeholder}
                """,
                (
                    session_id,
                )
            ).fetchone()

            exercise_rows = con.execute(
                f"""
                SELECT *
                FROM exercises
                WHERE session_id = {placeholder}
                """,
                (
                    session_id,
                )
            ).fetchall()

            result = session_to_dict(
                session,
                exercise_rows
            )
            con.commit()

            return self.send_json(
                201,
                {
                    "ok": True,
                    "message": "Entrenamiento guardado.",
                    "session": result
                }
            )

        except Exception as exc:
            con.rollback()

            print(
                "ERROR AL GUARDAR:",
                repr(exc)
            )

            return self.send_json(
                500,
                {
                    "ok": False,
                    "message": "Error al guardar el entrenamiento."
                }
            )

        finally:
            con.close()

    def get_stats(self):
        con = connect()

        try:
            rows = con.execute("""
                SELECT
                    activity,
                    started_at,
                    total_duration_minutes
                FROM sessions
            """).fetchall()

        finally:
            con.close()

        now = datetime.now(
            timezone.utc
        )

        week_start = (
            now
            - timedelta(
                days=now.weekday()
            )
        ).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        )

        month_start = now.replace(
            day=1,
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        )

        week_sessions = 0
        week_minutes = 0

        month_sessions = 0
        month_minutes = 0

        counts = {}

        for row in rows:
            activity = row["activity"]

            counts[activity] = (
                counts.get(
                    activity,
                    0
                )
                + 1
            )

            try:
                dt = datetime.fromisoformat(
                    row["started_at"]
                    .replace(
                        "Z",
                        "+00:00"
                    )
                )

            except Exception:
                continue

            if dt >= week_start:
                week_sessions += 1
                week_minutes += (
                    row[
                        "total_duration_minutes"
                    ]
                )

            if dt >= month_start:
                month_sessions += 1
                month_minutes += (
                    row[
                        "total_duration_minutes"
                    ]
                )

        top_activity = (
            max(
                counts,
                key=counts.get
            )
            if counts
            else None
        )

        return self.send_json(
            200,
            {
                "totalSessions": len(rows),
                "totalMinutes": sum(
                    row[
                        "total_duration_minutes"
                    ]
                    for row in rows
                ),
                "thisWeekSessions": week_sessions,
                "thisWeekMinutes": week_minutes,
                "thisMonthSessions": month_sessions,
                "thisMonthMinutes": month_minutes,
                "topActivity": top_activity
            }
        )


if __name__ == "__main__":
    if MULTIUSER:
        if not APP_DATABASE_URL or not AUTH_DATABASE_URL:
            raise SystemExit("Faltan URLs de los dos roles técnicos")
        if not APP_DATABASE_PASSWORD or not AUTH_DATABASE_PASSWORD:
            raise SystemExit("Faltan contraseñas de los dos roles técnicos")
        if not BILLING_DATABASE_URL or not BILLING_DATABASE_PASSWORD:
            raise SystemExit("Falta configurar conexión BILLING para controlar membresías")
        if not COOKIE_SECURE and os.environ.get("WORKOUTLOG_LOCAL_ONLY") != "1":
            raise SystemExit("Cookie HTTP insegura solo permitida en desarrollo local")
    init_db()

    server = ThreadingHTTPServer(
        (
            "127.0.0.1" if os.environ.get("WORKOUTLOG_LOCAL_ONLY") == "1" else "0.0.0.0",
            PORT
        ),
        Handler
    )

    print("")
    print("==============================")
    print(" WorkoutLog funcionando")
    print("==============================")
    print(
        f"http://localhost:{PORT}"
    )
    print("==============================")
    print("")

    if MULTIUSER and COOKIE_SECURE:
        membership_mail.start(auth_connect)
    server.serve_forever()

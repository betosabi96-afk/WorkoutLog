"""Avisos de membresía solo para el buzón autorizado de WorkoutLog Sandbox."""
import hashlib
import http.client
import json
import os
import queue
import re
import threading
import time
from datetime import datetime, timezone
from html import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ORIGIN = "https://workoutlog-stripe-sandbox.onrender.com"
MESSAGES = {
    "welcome": (
        "Membresía activa",
        "¡Te damos la bienvenida a WorkoutLog! Recibimos tu primer pago. Ya puedes registrar tus entrenamientos.",
        "Para registrar tu primera sesión desde el iPhone, selecciona «Vincular iPhone» en tu panel.",
        "Ver mis entrenamientos"),
    "failed": (
        "Pago pendiente",
        "No pudimos procesar tu renovación. Tu historial sigue guardado y puedes recuperar el acceso sin volver a suscribirte.",
        "Si hace falta, actualiza tu tarjeta. Elige «Pagar factura pendiente» y luego «Verificar pago» en WorkoutLog.",
        "Revisar el pago"),
    "recovered": (
        "Pago confirmado",
        "Recibimos el pago pendiente. Ya tienes acceso a tus entrenamientos y puedes volver a usar tus Atajos.",
        "Si aún ves «Pago pendiente», pulsa «Verificar pago». No necesitas pagar otra vez.",
        "Volver a WorkoutLog"),
    "canceled": (
        "Renovación cancelada",
        "Desactivamos la renovación automática. Puedes seguir usando WorkoutLog y tus Atajos hasta que termine el periodo pagado.",
        "Para continuar después de esa fecha, reactiva la renovación en «Mi membresía» antes de que termine tu acceso.",
        "Consultar mi membresía"),
    "resumed": (
        "Renovación reactivada",
        "Tu plan volverá a renovarse automáticamente al terminar este periodo. Puedes seguir entrenando con la misma cuenta.",
        "Puedes revisar o cambiar la renovación en «Mi membresía».",
        "Consultar mi membresía"),
}


def configuration():
    env = os.environ
    address = env.get("WORKOUTLOG_MEMBERSHIP_EMAIL", "").strip().lower()
    key = env.get("RESEND_API_KEY", "").strip()
    if (not key or env.get("WORKOUTLOG_PUBLIC_BASE_URL", "").rstrip("/") != ORIGIN
            or not env.get("STRIPE_SECRET_KEY", "").startswith("sk_test_")
            or env.get("WORKOUTLOG_STRIPE_WEBHOOK_ENABLED") != "1"
            or not env.get("STRIPE_WEBHOOK_SECRET", "").startswith("whsec_")
            or len(address) > 254 or not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,63}", address)
            or address != env.get("WORKOUTLOG_RECOVERY_EMAIL", "").strip().lower()):
        return None
    return address, key


def classify(event, sub, snapshot, field, ref):
    """Solo transiciones confirmadas por el estado actual, nunca por el navegador."""
    data = field(event, "data")
    obj = field(data, "object")
    kind = field(event, "type")
    latest = ref(field(sub, "latest_invoice"))
    sid = snapshot["stripe_subscription_id"]
    if (any(field(o, "livemode") is not False for o in (event, obj, sub))
            or ref(sub) != sid or not latest
            or ref(field(obj, "customer")) != snapshot["stripe_customer_id"]
            or field(sub, "pause_collection") or field(sub, "schedule")):
        return
    active = snapshot["status"] == "active"
    if kind in ("invoice.paid", "invoice.payment_failed"):
        if (ref(obj) != latest or field(obj, "currency") != "mxn"
                or field(obj, "amount_due") != 9900):
            return
        reason = field(obj, "billing_reason")
        if (kind == "invoice.paid" and reason == "subscription_create" and active
                and field(obj, "status") == "paid" and field(obj, "amount_paid") == 9900):
            return "welcome", latest
        if (kind == "invoice.payment_failed" and reason == "subscription_cycle"
                and snapshot["status"] == "past_due" and field(obj, "status") == "open"
                and field(obj, "amount_remaining") == 9900 and field(obj, "attempt_count") == 1):
            return "failed", latest
        return
    if (kind != "customer.subscription.updated" or not active or ref(obj) != sid
            or ref(field(obj, "latest_invoice")) != latest or field(obj, "status") != "active"):
        return
    previous = field(data, "previous_attributes")
    if field(previous, "status") in ("past_due", "unpaid"):
        return "recovered", latest
    before = field(previous, "cancel_at_period_end")
    after = field(obj, "cancel_at_period_end")
    if (type(before) is bool and type(after) is bool and before != after
            and field(sub, "cancel_at_period_end") is after
            and (field(sub, "cancel_at") is None or
                 (after and field(sub, "cancel_at") == int(snapshot["expires_at"].timestamp())))):
        return ("canceled" if after else "resumed"), ref(event)


MONTHS = "ene feb mar abr may jun jul ago sep oct nov dic".split()


def facts(kind, cents, start, end, renews):
    # Nunca presentar el precio mensual como un cargo ni prometer acceso con deuda.
    if type(cents) is not int or cents <= 0 or not start.tzinfo or not end.tzinfo or end <= start:
        raise ValueError("Datos de membresía incompletos")
    try:
        tz, city = ZoneInfo("America/Tijuana"), "Tijuana"
    except ZoneInfoNotFoundError:
        tz, city = timezone.utc, "UTC"
    a, b = start.astimezone(tz), end.astimezone(tz)

    def day(d):
        return f"{d.day} {MONTHS[d.month - 1]} {d.year}"

    money = f"\u0024{cents // 100:,}.{cents % 100:02d} MXN"
    if kind == "failed":
        return [("Saldo pendiente", money), ("Periodo por cubrir", f"{day(a)} – {day(b)}")]
    label = "Pago recibido" if kind in ("welcome", "recovered") else "Precio mensual"
    rows = [(label, money), ("Periodo pagado", f"{day(a)} – {day(b)}")]
    if renews is not None:
        rows.append(("Próxima renovación" if renews else "Acceso hasta",
                     f"{day(b)} · {b:%H:%M} ({city})"))
    return rows


def billing_rows(kind, event, sub, snapshot, field):
    if kind == "failed":
        invoice = field(field(event, "data"), "object")
        cents = field(invoice, "amount_remaining")
    elif kind in ("welcome", "recovered"):
        cents = snapshot["paid_mxn_cents"]
    else:
        item = field(field(sub, "items"), "data")[0]
        cents = field(field(item, "price"), "unit_amount")
    end = snapshot["expires_at"]
    ending = field(sub, "cancel_at_period_end")
    cancel_at = field(sub, "cancel_at")
    renews = None
    if ending is True and cancel_at in (None, int(end.timestamp())):
        renews = False
    elif ending is False and cancel_at is None and field(sub, "collection_method") == "charge_automatically":
        renews = True
    return facts(kind, cents, snapshot["starts_at"], end, renews)


def sample_rows(kind):
    # Datos ficticios independientes de cualquier cuenta de Stripe.
    return facts(kind, 9900, datetime(2026, 12, 29, 20, tzinfo=timezone.utc),
                 datetime(2027, 1, 29, 20, tzinfo=timezone.utc), kind != "canceled")


def message(address, kind, preview=False, rows=()):
    subject, intro, copy, action = MESSAGES[kind]
    if preview:
        rows = sample_rows(kind)
    name = os.getenv("WORKOUTLOG_MEMBERSHIP_FIRST_NAME", "").strip()
    hello = f"Hola, {name}" if re.fullmatch(r"[^\W\d_]{1,28}", name) else "Hola"
    label = "Ejemplo con datos ficticios. Tu membresía personal sigue igual." if preview else "Entorno de prueba. Todos los pagos son simulados."
    link = ORIGIN + "/"
    info = "".join(f'<tr><td style="border-top:1px solid #496074;padding:9px 0;font:14px/19px Arial,sans-serif;color:#c9dae8">{escape(k)}<br><strong style="font-size:16px;line-height:22px;color:#ffffff">{escape(v)}</strong></td></tr>' for k, v in rows)
    footer = "Equipo de WorkoutLog"
    html = f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only"><meta name="supported-color-schemes" content="light">
<style>:root{{color-scheme:light only}}body{{margin:0;-webkit-text-size-adjust:100%}}@media screen and (max-width:440px){{.wl-outer{{padding:10px 6px!important}}.wl-card{{padding:17px!important}}}}</style></head>
<body style="margin:0;padding:0;background-color:#f0f5f9">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f0f5f9"><tr><td class="wl-outer" align="center" style="padding:22px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:500px;text-align:left;font:16px/23px Arial,sans-serif;color:#19334a">
<tr><td style="padding:0 6px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
<td width="34" height="34" align="center" bgcolor="#0869c7" style="background-color:#0869c7;color:#fff;font:bold 20px/34px Arial,sans-serif;border-radius:10px">W</td>
<td style="font:bold 19px/24px Arial,sans-serif;letter-spacing:-.6px;padding-left:8px;color:#16354e">WorkoutLog</td>
<td align="right" style="font:bold 11px/16px Arial,sans-serif;color:#076663;letter-spacing:1px">SANDBOX</td>
</tr></table>
<p style="font:13px/18px Arial,sans-serif;color:#50667a;margin:10px 0 13px">{label}</p>
<p style="font:bold 17px/23px Arial,sans-serif;margin:0 0 4px">{escape(hello)}</p>
<p style="font:16px/23px Arial,sans-serif;margin:0">{intro}</p></td></tr>
<tr><td class="wl-card" bgcolor="#203549" style="border-radius:16px;border-top:4px solid #53dccd;background-color:#203549;color:#fff;padding:20px 24px">
<h1 style="font:bold 21px/26px Arial,sans-serif;margin:0 0 12px;color:#fff;letter-spacing:-.4px">{subject}</h1>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{info}</table>
<p style="font:15px/21px Arial,sans-serif;color:#edf6ff;margin:6px 0 15px">{copy}</p>
<a href="{link}" style="display:block;text-align:center;background-color:#78efda;color:#102f42;border-radius:10px;font:bold 16px/21px Arial,sans-serif;text-decoration:none;padding:13px 8px">{action}</a></td></tr>
<tr><td style="padding:14px 6px 0;font:bold 14px/20px Arial,sans-serif;color:#36546a">{footer}</td></tr>
</table></td></tr></table></body></html>"""
    summary = "\n".join(f"{k} · {v}" for k, v in rows)
    plain = f"WorkoutLog · Sandbox\n{label}\n\n{hello}\n{intro}\n\n{subject}\n{summary}\n\n{copy}\n\n{action}\n{link}\n\n{footer}"
    return {"from": "WorkoutLog Sandbox <onboarding@resend.dev>", "to": [address],
            "subject": ("[Ejemplo Sandbox] " if preview else "[WorkoutLog Sandbox] ") + subject,
            "text": plain, "html": html}


def deliver(cfg, kind, identity, preview=False, rows=()):
    address, key = cfg
    body = json.dumps(message(address, kind, preview, rows), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(f"{preview}/{kind}/{identity}".encode()).hexdigest()
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
               "User-Agent": "WorkoutLogSandbox/1.0", "Idempotency-Key": "wl-notice/" + digest}
    for delay in (0, 2, 5):
        if delay:
            time.sleep(delay)
        client = http.client.HTTPSConnection("api.resend.com", timeout=6)
        try:
            client.request("POST", "/emails", body, headers)
            response = client.getresponse()
            if 200 <= response.status < 300:
                print("Aviso Sandbox aceptado", kind, "ejemplo" if preview else "evento", flush=True)
                return True
            if response.status < 500 and response.status not in (408, 409, 429):
                break
        except (OSError, http.client.HTTPException):
            pass
        finally:
            client.close()
    print("Aviso Sandbox sin confirmar", kind, flush=True)
    return False


_pending = queue.Queue(maxsize=32)


def dispatch(job, connect):
    uid, kind, identity, rows = job
    cfg = configuration()
    if not cfg:
        return
    with connect() as con:
        owner = con.execute("SELECT id FROM public.users WHERE id = %s AND lower(email) = %s",
                            (uid, cfg[0])).fetchone()
    if owner and str(owner["id"]) == uid:
        return deliver(cfg, kind, identity, rows=rows)


def enqueue(event, sub, snapshot, field, ref):
    if not configuration():
        return
    notice = classify(event, sub, snapshot, field, ref)
    if notice:
        rows = billing_rows(notice[0], event, sub, snapshot, field)
        _pending.put_nowait((snapshot["user_id"], *notice, rows))


def send_examples():
    """Lote solicitado desde Render, válido 10 minutos y sin ruta HTTP."""
    issued = os.getenv("WORKOUTLOG_MAIL_PREVIEW_AT", "")
    cfg = configuration()
    if not cfg or not re.fullmatch(r"[0-9]{10}", issued):
        return
    selection = os.getenv("WORKOUTLOG_MAIL_PREVIEW_KIND", "")
    if selection not in (*MESSAGES, "all"):
        return
    for kind in MESSAGES if selection == "all" else (selection,):
        if not 0 <= time.time() - int(issued) < 600:
            return
        try:
            deliver(cfg, kind, issued, preview=True)
        except Exception as exc:
            print("Ejemplo Sandbox no disponible", kind, type(exc).__name__, flush=True)
        time.sleep(1.2)


def start(connect):
    def run():
        while True:
            job = _pending.get()
            try:
                dispatch(job, connect)
            except Exception as exc:
                print("Aviso Sandbox no disponible", type(exc).__name__, flush=True)
            finally:
                _pending.task_done()
    if configuration():
        threading.Thread(target=run, daemon=True, name="membership-mail").start()
        print("Avisos de membresía Sandbox activos", flush=True)
        if os.getenv("WORKOUTLOG_MAIL_PREVIEW_AT"):
            threading.Thread(target=send_examples, daemon=True, name="mail-examples").start()

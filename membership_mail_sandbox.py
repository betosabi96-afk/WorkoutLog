"""Avisos de membresía solo para el buzón autorizado de WorkoutLog Sandbox."""
import hashlib
import http.client
import json
import os
import queue
import re
import threading
import time

ORIGIN = "https://workoutlog-stripe-sandbox.onrender.com"
MESSAGES = {
    "welcome": (
        "Tu membresía está activa",
        "¡Te damos la bienvenida a WorkoutLog! Recibimos tu primer pago de prueba y ya puedes empezar a registrar tus entrenamientos.",
        "Para registrar tu primera sesión desde el iPhone, entra a WorkoutLog y selecciona «Vincular iPhone».",
        "Ver mis entrenamientos"),
    "failed": (
        "Tu renovación está pendiente",
        "No pudimos procesar el pago de tu renovación mensual. Tu historial sigue guardado y puedes recuperar el acceso sin volver a suscribirte.",
        "Actualiza tu tarjeta si hace falta y elige «Pagar factura pendiente». Después vuelve a WorkoutLog y pulsa «Verificar pago».",
        "Revisar el pago"),
    "recovered": (
        "Pago confirmado y acceso restablecido",
        "Recibimos el pago pendiente y ya puedes volver a usar WorkoutLog. Tu historial está disponible en la misma cuenta.",
        "Si todavía ves «Pago pendiente», pulsa «Verificar pago» para actualizar la pantalla. No necesitas pagar otra vez.",
        "Volver a WorkoutLog"),
    "canceled": (
        "Renovación automática cancelada",
        "Desactivamos la renovación automática de tu plan mensual. Puedes seguir usando WorkoutLog y tus Atajos hasta que termine el periodo que ya pagaste.",
        "En «Mi membresía» puedes consultar la fecha de fin de acceso y reactivar la renovación antes de ese día.",
        "Consultar mi membresía"),
    "resumed": (
        "Renovación automática reactivada",
        "Tu plan mensual volverá a renovarse automáticamente al terminar el periodo actual. Puedes seguir entrenando con la misma cuenta.",
        "En «Mi membresía» puedes consultar la fecha del próximo pago o cambiar tu decisión antes de la renovación.",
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


def message(address, kind, preview=False):
    subject, intro, copy, action = MESSAGES[kind]
    label = "Ejemplo de prueba · Tu membresía personal sigue igual." if preview else "Aviso de tu cuenta de prueba."
    footer = "WorkoutLog Sandbox · Todos los pagos son simulados."
    link = ORIGIN + "/"
    html = f"""<!doctype html><html lang="es"><body style="background:#edf3f8;margin:0;padding:24px 12px">
<div style="box-sizing:border-box;max-width:520px;margin:0 auto;background:#fff;color:#203549;font:17px/1.55 Arial,sans-serif;padding:6px 12px 20px">
<p style="color:#466079;font-size:14px;margin:0 0 18px">{label}</p>
<p style="margin:0 0 8px">Hola,</p><p style="margin:0">{intro}</p></div>
<div style="box-sizing:border-box;max-width:520px;margin:auto;background:#203549;color:#fff;border-radius:18px;padding:28px;font:16px/1.6 Arial,sans-serif">
<strong style="color:#78efda">WorkoutLog &nbsp; / &nbsp; SANDBOX</strong>
<h1 style="font-size:25px;line-height:1.2">{subject}</h1><p>{copy}</p>
<a style="display:inline-block;margin:10px 0;background:#78efda;color:#112d3f;padding:12px 18px;border-radius:10px;text-decoration:none;font-weight:bold" href="{link}">{action}</a>
<p style="font-size:13px;color:#c6d7e5">{footer}</p></div></body></html>"""
    return {"from": "WorkoutLog Sandbox <onboarding@resend.dev>", "to": [address],
            "subject": ("[Ejemplo Sandbox] " if preview else "[WorkoutLog Sandbox] ") + subject,
            "text": f"{label}\n\nHola,\n\n{intro}\n\n{subject}\n\n{copy}\n\n{action}\n{link}\n\n{footer}", "html": html}


def deliver(cfg, kind, identity, preview=False):
    address, key = cfg
    body = json.dumps(message(address, kind, preview), ensure_ascii=False).encode("utf-8")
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
    uid, kind, identity = job
    cfg = configuration()
    if not cfg:
        return
    with connect() as con:
        owner = con.execute("SELECT id FROM public.users WHERE id = %s AND lower(email) = %s",
                            (uid, cfg[0])).fetchone()
    if owner and str(owner["id"]) == uid:
        return deliver(cfg, kind, identity)


def enqueue(event, sub, snapshot, field, ref):
    if not configuration():
        return
    notice = classify(event, sub, snapshot, field, ref)
    if notice:
        _pending.put_nowait((snapshot["user_id"], *notice))


def send_examples():
    """Lote solicitado desde Render, válido 10 minutos y sin ruta HTTP."""
    issued = os.getenv("WORKOUTLOG_MAIL_PREVIEW_AT", "")
    cfg = configuration()
    if not cfg or not re.fullmatch(r"[0-9]{10}", issued):
        return
    for kind in MESSAGES:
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

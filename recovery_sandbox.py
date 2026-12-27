"""Recuperación de contraseña para un único buzón de WorkoutLog Sandbox."""
import hashlib
import http.client
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

ORIGIN = "https://workoutlog-stripe-sandbox.onrender.com"
REQUEST = "/api/auth/forgot-password"
RESET = "/api/auth/reset-password"
GENERIC = "Si la cuenta está habilitada, recibirás un enlace válido por 15 minutos. Revisa también el correo no deseado."
INVALID = "El enlace no es válido o ya venció. Solicita otro."
UNAVAILABLE = "La recuperación todavía no está disponible. Intenta más tarde."
_mutex = threading.Lock()
_next_send = 0.0
_reset_slot = threading.BoundedSemaphore(1)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def lock_user(con, user_id):
    # Igual que la transacción de canje. Evita emitir una sesión con la clave anterior.
    con.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))", (str(user_id),))


def _mail(address, token, key):
    link = ORIGIN + "/#reset=" + token
    body = json.dumps({
        "from": "WorkoutLog Sandbox <onboarding@resend.dev>",
        "to": [address],
        "subject": "Cambia tu contraseña de WorkoutLog Sandbox",
        "text": (
            "Usa este enlace una sola vez durante los próximos 15 minutos.\n\n"
            + link + "\n\nAl confirmar se cerrarán tus sesiones y tendrás que volver "
            "a vincular tus Atajos. Si no lo solicitaste, ignora este mensaje. "
            "No compartas el enlace."
        )
    }).encode("utf-8")
    client = http.client.HTTPSConnection("api.resend.com", timeout=8)
    try:
        client.request("POST", "/emails", body, {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "WorkoutLogSandbox/1.0",
        })
        response = client.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError("Resend rechazó el envío")
    finally:
        client.close()


def _deliver(connect, address, key):
    try:
        token = secrets.token_urlsafe(32)
        with connect() as con:
            issued = con.execute(
                "SELECT wl_recovery.issue_link(%s, %s) AS ok",
                (address, _digest(token))
            ).fetchone()["ok"]
        if issued:
            _mail(address, token, key)
    except Exception as exc:
        # Nunca imprimir el cuerpo, destinatario, enlace, clave ni respuesta de Resend.
        print("Recuperación Sandbox, envío pendiente:", type(exc).__name__, flush=True)


def _queue(connect, address, key):
    global _next_send
    with _mutex:
        now = time.monotonic()
        if now < _next_send:
            return
        _next_send = now + 60
    threading.Thread(target=_deliver, args=(connect, address, key), daemon=True).start()


def _redeem(connect, hasher, token, password):
    digest = _digest(token)
    with connect() as con:
        if not con.execute("SELECT wl_recovery.usable(%s) AS ok", (digest,)).fetchone()["ok"]:
            return False
        # La función vuelve a comprobar el enlace bajo bloqueo antes de consumirlo.
        return con.execute(
            "SELECT wl_recovery.redeem(%s, %s) AS ok", (digest, hasher.hash(password))
        ).fetchone()["ok"]


def handle(handler, path, connect, hasher):
    def fail(status, message):
        return handler.send_auth_json(status, {"ok": False, "error": message})

    headers = handler.headers
    if (headers.get("Origin") != ORIGIN or
            headers.get("Host", "").lower() != urlsplit(ORIGIN).netloc or
            headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json"):
        return fail(403, "Solicitud no permitida.")
    key = os.getenv("RESEND_API_KEY", "").strip()
    target = os.getenv("WORKOUTLOG_RECOVERY_EMAIL", "").strip().lower()
    if (os.getenv("WORKOUTLOG_RECOVERY_ENABLED") != "1" or
            os.getenv("WORKOUTLOG_PUBLIC_BASE_URL", "").rstrip("/") != ORIGIN or
            not key or len(target) > 254 or
            not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,63}", target)):
        return fail(503, UNAVAILABLE)
    try:
        data = handler.request_json()
    except (ValueError, RecursionError):
        return fail(400, "Solicitud inválida.")
    try:
        if path == REQUEST:
            email = data.get("email")
            if not isinstance(email, str) or len(email) > 254 or not email.strip():
                return fail(400, "Revisa el correo electrónico.")
            if email.strip().lower() == target:
                _queue(connect, target, key)
            return handler.send_auth_json(202, {"ok": True, "message": GENERIC})
        token, password = data.get("token"), data.get("password")
        if path != RESET or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return fail(400, INVALID)
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            return fail(400, "Usa entre 12 y 128 caracteres.")
        if not _reset_slot.acquire(blocking=False):
            return fail(429, "Espera unos segundos e inténtalo de nuevo.")
        try:
            changed = _redeem(connect, hasher, token, password)
        finally:
            _reset_slot.release()
        if not changed:
            return fail(400, INVALID)
        return handler.send_auth_json(200, {"ok": True}, cookie=handler.set_login_cookie("", 0))
    except Exception as exc:
        print("Recuperación Sandbox no disponible:", type(exc).__name__, flush=True)
        return fail(503, UNAVAILABLE)

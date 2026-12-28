import uuid
import psycopg
from psycopg.rows import dict_row

from checkout_guardia_stripe import CierreConfirmado


class CheckoutMembresiaVigente(Exception):
    pass


def _conciliar(con, usuario, cierres):
    # Solo se invoca con el bloqueo por usuario y dentro de la misma
    # transacción que comprueba o crea la siguiente reserva.
    for cierre in cierres:
        if not isinstance(cierre, CierreConfirmado) or cierre.usuario != usuario:
            raise RuntimeError("Titular de la reserva no confirmado")
        fila = con.execute("""
            SELECT x.status
              FROM public.checkout_sessions x
              JOIN public.subscriptions s ON s.user_id = x.user_id
             WHERE x.user_id = %s AND x.id = %s AND x.stripe_session_id = %s
               AND s.stripe_subscription_id = %s AND s.stripe_customer_id = %s
               AND s.status = 'canceled'
             FOR UPDATE OF x, s
        """, (usuario, cierre.reserva, cierre.sesion,
              cierre.suscripcion, cierre.cliente)).fetchone()
        if not fila or fila["status"] not in ("open", "complete"):
            raise RuntimeError("Historial de Checkout sin confirmar")
        if fila["status"] == "complete":
            continue
        # La sesión se completó. Lo cancelado fue la suscripción.
        cambio = con.execute("""
            UPDATE public.checkout_sessions
               SET status = 'complete'
             WHERE id = %s AND user_id = %s AND stripe_session_id = %s
               AND status = 'open'
             RETURNING id
        """, (cierre.reserva, usuario, cierre.sesion)).fetchone()
        if not cambio:
            raise RuntimeError("Reserva modificada durante la conciliacion")


def checkout_reserve(user_id, billing_url, billing_password, *, cierres=()):
    """Reserva Checkout sin realizar pagos."""
    user_id = str(uuid.UUID(str(user_id)))

    with psycopg.connect(
        billing_url,
        password=billing_password,
        row_factory=dict_row
    ) as con:
        con.execute("SET LOCAL ROLE workoutlog_billing")
        con.execute("SET LOCAL lock_timeout = '5s'")

        con.execute("""
            SELECT pg_advisory_xact_lock(
                hashtextextended(%s, 0)
            )
        """, (user_id,))

        membresia = con.execute("""
            SELECT EXISTS (
                SELECT 1
                FROM public.subscriptions
                WHERE user_id = %s
                  AND status = 'active'
                  AND starts_at IS NOT NULL
                  AND starts_at <= NOW()
                  AND expires_at IS NOT NULL
                  AND expires_at > NOW()
            ) AS vigente
        """, (user_id,)).fetchone()

        if membresia["vigente"]:
            raise CheckoutMembresiaVigente(
                "Ya tienes una membresia vigente"
            )

        _conciliar(con, user_id, cierres)

        existente = con.execute("""
            SELECT id, user_id, stripe_session_id, status,
                   created_at, expires_at,
                   (status = 'creating'
                    AND expires_at <= NOW()) AS requiere_revision
            FROM public.checkout_sessions
            WHERE user_id = %s
              AND status IN ('creating', 'open')
            FOR UPDATE
        """, (user_id,)).fetchone()

        if existente:
            return {
                "created": False,
                "session": dict(existente)
            }

        nueva = con.execute("""
            INSERT INTO public.checkout_sessions
                (user_id, status, expires_at)
            VALUES (
                %s,
                'creating',
                NOW() + INTERVAL '10 minutes'
            )
            RETURNING id, user_id, status, expires_at
        """, (user_id,)).fetchone()

        return {
            "created": True,
            "session": dict(nueva)
        }

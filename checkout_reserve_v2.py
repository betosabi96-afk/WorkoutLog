import uuid
import psycopg
from psycopg.rows import dict_row

class CheckoutMembresiaVigente(Exception):
    pass


def checkout_reserve(user_id, billing_url, billing_password):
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

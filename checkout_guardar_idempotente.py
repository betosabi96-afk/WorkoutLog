import uuid
import psycopg
from psycopg.rows import dict_row


def guardar_checkout_idempotente(
    reserva_id,
    usuario_id,
    stripe_session_id,
    expires_at,
    billing_url,
    billing_password
):
    """
    Guarda o reconoce una sesion previamente registrada.
    No crea sesiones ni realiza cobros.
    """

    reserva_id = str(uuid.UUID(str(reserva_id)))
    usuario_id = str(uuid.UUID(str(usuario_id)))

    if (
        not isinstance(stripe_session_id, str)
        or not stripe_session_id.startswith("cs_test_")
    ):
        raise ValueError("Sesion Stripe Sandbox invalida")

    with psycopg.connect(
        billing_url,
        password=billing_password,
        row_factory=dict_row
    ) as con:

        con.execute("SET LOCAL ROLE workoutlog_billing")
        con.execute("SET LOCAL lock_timeout = '5s'")

        fila = con.execute("""
            UPDATE public.checkout_sessions
            SET stripe_session_id = %s,
                status = 'open',
                expires_at = to_timestamp(%s)
            WHERE id = %s
              AND user_id = %s
              AND status = 'creating'
              AND stripe_session_id IS NULL
            RETURNING id, status, stripe_session_id
        """, (
            stripe_session_id,
            expires_at,
            reserva_id,
            usuario_id
        )).fetchone()

        if fila:
            return dict(fila)

        # Reconocer una recuperacion ya completada.
        fila = con.execute("""
            SELECT id, status, stripe_session_id
            FROM public.checkout_sessions
            WHERE id = %s
              AND user_id = %s
              AND status = 'open'
              AND stripe_session_id = %s
              AND expires_at > NOW()
            FOR UPDATE
        """, (
            reserva_id,
            usuario_id,
            stripe_session_id
        )).fetchone()

        if fila:
            return dict(fila)

        raise RuntimeError(
            "Reserva diferente o pendiente de conciliacion"
        )

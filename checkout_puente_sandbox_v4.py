import uuid
import psycopg
from psycopg.rows import dict_row

from checkout_guardia_stripe import verificar_contrataciones_stripe
from checkout_puente_sandbox_v3 import preparar_checkout_sandbox_v3
from checkout_obtener_completo import obtener_checkout_completo
from checkout_validar_reserva_v2 import validar_sesion_reservada
from checkout_coordinador_integrado import CheckoutRevisionRequerida


def preparar_checkout_sandbox_v4(
    usuario_id,
    precio_id,
    stripe_key,
    billing_url,
    billing_password
):
    """
    Creacion protegida o reutilizacion validada.
    Exclusivamente Stripe Sandbox.
    """

    if not stripe_key.startswith("sk_test_"):
        raise RuntimeError("Solo Stripe Sandbox")

    if not precio_id.startswith("price_"):
        raise RuntimeError("Precio invalido")

    usuario = str(uuid.UUID(str(usuario_id)))

    guardia = verificar_contrataciones_stripe(
        usuario, stripe_key
    )

    if not isinstance(guardia, dict):
        raise CheckoutRevisionRequerida(
            "Respuesta comercial invalida"
        )

    # Sin contrataciones detectadas:
    # utilizar el flujo protegido anterior.
    if guardia.get("requiere_revision") is False:
        return preparar_checkout_sandbox_v3(
            usuario, precio_id, stripe_key,
            billing_url, billing_password
        )

    # Solo se considera reutilizacion cuando existe
    # exactamente un Checkout abierto y no hay
    # suscripciones ni Checkouts completados.
    if not (
        guardia.get("requiere_revision") is True
        and guardia.get("checkout_abiertos") == 1
        and guardia.get("checkout_completados") == 0
        and guardia.get("suscripciones_no_terminales") == 0
    ):
        raise CheckoutRevisionRequerida(
            "Contratacion requiere revision"
        )

    # Consultar la reserva local SIN crear otra.
    with psycopg.connect(
        billing_url,
        password=billing_password,
        row_factory=dict_row
    ) as con:
        con.execute("SET TRANSACTION READ ONLY")
        con.execute("SET LOCAL ROLE workoutlog_billing")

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
        """, (usuario,)).fetchone()

        filas = con.execute("""
            SELECT id::text AS id,
                   user_id::text AS user_id,
                   status, stripe_session_id,
                   expires_at
            FROM public.checkout_sessions
            WHERE user_id = %s
              AND status IN ('creating', 'open')
            LIMIT 2
        """, (usuario,)).fetchall()

        con.rollback()

    if membresia["vigente"]:
        raise CheckoutRevisionRequerida(
            "Membresia vigente detectada"
        )

    if len(filas) != 1:
        raise CheckoutRevisionRequerida(
            "Reserva unica no encontrada"
        )

    reserva = dict(filas[0])

    if (
        reserva["status"] != "open"
        or reserva["user_id"] != usuario
        or not isinstance(reserva["stripe_session_id"], str)
        or not reserva["stripe_session_id"].startswith("cs_test_")
    ):
        raise CheckoutRevisionRequerida(
            "Reserva no reutilizable"
        )

    # Consultar directamente la sesion identificada
    # en PostgreSQL y validar su correspondencia.
    sesion = obtener_checkout_completo(
        reserva["stripe_session_id"],
        stripe_key
    )

    if not validar_sesion_reservada(
        reserva, sesion, usuario, precio_id
    ):
        raise CheckoutRevisionRequerida(
            "Sesion Stripe no corresponde a la reserva"
        )

    return {
        "status": "verified",
        "session": sesion
    }

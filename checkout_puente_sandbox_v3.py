import stripe

from checkout_guardia_stripe import verificar_contrataciones_stripe
from checkout_reserve_v2 import checkout_reserve
from checkout_coordinador_v3 import coordinar_checkout_v3
from checkout_creacion_idempotente import crear_checkout_idempotente
from checkout_obtener_completo import obtener_checkout_completo
from checkout_guardar_idempotente import guardar_checkout_idempotente


def preparar_checkout_sandbox_v3(
    usuario_id,
    precio_id,
    stripe_key,
    billing_url,
    billing_password
):
    """
    Creacion protegida de Checkout en Sandbox.
    Requiere usuario autenticado desde el servidor.
    """

    if not stripe_key.startswith("sk_test_"):
        raise RuntimeError("Solo Stripe Sandbox")

    if not precio_id.startswith("price_"):
        raise RuntimeError("Precio invalido")

    usuario_id = str(usuario_id)

    # Comprobacion comercial previa.
    guardia = verificar_contrataciones_stripe(
        usuario_id, stripe_key
    )

    if (
        not isinstance(guardia, dict)
        or guardia.get("requiere_revision") is not False
    ):
        raise RuntimeError(
            "Contratacion pendiente de revision"
        )

    # Los cierres proceden de Stripe, nunca del formulario del cliente.
    resultado_reserva = checkout_reserve(
        usuario_id,
        billing_url,
        billing_password,
        cierres=guardia["cierres_confirmados"]
    )

    def crear_sesion(reserva):
        creada = crear_checkout_idempotente(
            stripe,
            reserva["id"],
            usuario_id,
            precio_id,
            stripe_key
        )

        stripe_id = getattr(creada, "id", None)

        if not stripe_id:
            raise RuntimeError(
                "Stripe no devolvio identificador"
            )

        return obtener_checkout_completo(
            stripe_id, stripe_key
        )

    def guardar_sesion(reserva, sesion):
        resultado = guardar_checkout_idempotente(
            reserva["id"],
            usuario_id,
            sesion["id"],
            sesion["expires_at"],
            billing_url,
            billing_password
        )

        if (
            not isinstance(resultado, dict)
            or str(resultado.get("id")) != str(reserva["id"])
            or resultado.get("status") != "open"
            or resultado.get("stripe_session_id") != sesion["id"]
        ):
            raise RuntimeError(
                "Registro PostgreSQL no confirmado"
            )

        return resultado

    def verificar_sesion(reserva):
        stripe_id = reserva.get("stripe_session_id")

        if not stripe_id:
            raise RuntimeError(
                "Identificador Stripe no disponible"
            )

        return obtener_checkout_completo(
            stripe_id, stripe_key
        )

    return coordinar_checkout_v3(
        resultado_reserva,
        usuario_id,
        precio_id,
        crear_sesion,
        guardar_sesion,
        verificar_sesion
    )

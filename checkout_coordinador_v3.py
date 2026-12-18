from checkout_coordinador_integrado import CheckoutRevisionRequerida
from checkout_validar_reutilizacion import verificar_reutilizacion
from checkout_validar_reserva_v2 import validar_sesion_reservada

def coordinar_checkout_v3(
    resultado_reserva,
    usuario_id,
    precio_id,
    crear_sesion,
    guardar_sesion,
    verificar_sesion
):
    if not isinstance(resultado_reserva, dict):
        raise CheckoutRevisionRequerida("Reserva invalida")

    reserva = resultado_reserva.get("session")

    if not isinstance(reserva, dict):
        raise CheckoutRevisionRequerida("Reserva invalida")

    if str(reserva.get("user_id")) != str(usuario_id):
        raise CheckoutRevisionRequerida("Usuario de reserva incorrecto")

    if resultado_reserva.get("created") is True:
        if reserva.get("status") != "creating" or not reserva.get("id"):
            raise CheckoutRevisionRequerida("Reserva nueva invalida")

        try:
            sesion = crear_sesion(reserva)

            if not isinstance(sesion, dict):
                raise ValueError("Respuesta Stripe invalida")

            metadata = sesion.get("metadata") or {}

            if metadata.get("workoutlog_reservation_id") != str(reserva["id"]):
                raise ValueError("Metadata de reserva incorrecta")

            if not str(sesion.get("id", "")).startswith("cs_test_"):
                raise ValueError("ID Stripe incorrecto")

            resultado = verificar_reutilizacion(
                sesion, usuario_id, precio_id
            )

            if resultado["permitido"] is not True:
                raise ValueError("Checkout no reutilizable")

            guardar_sesion(reserva, sesion)

            return {"status": "created", "session": sesion}

        except Exception as exc:
            raise CheckoutRevisionRequerida(
                "Operacion pendiente de conciliacion"
            ) from exc

    if reserva.get("status") == "open":
        try:
            sesion = verificar_sesion(reserva)

            if not validar_sesion_reservada(
                reserva, sesion, usuario_id, precio_id
            ):
                raise ValueError("Sesion no coincide con reserva")

            return {"status": "verified", "session": sesion}

        except Exception as exc:
            raise CheckoutRevisionRequerida(
                "Operacion pendiente de conciliacion"
            ) from exc

    raise CheckoutRevisionRequerida(
        "Reserva pendiente de revision"
    )

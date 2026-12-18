from checkout_flujo_reserva import decidir_respuesta_reserva

class CheckoutRevisionRequerida(Exception):
    pass

def coordinar_checkout(
    resultado_reserva,
    crear_sesion,
    guardar_sesion,
    verificar_sesion
):
    """
    Coordinador inicial con dependencias inyectadas.
    No hace llamadas externas por si mismo.
    """

    decision = decidir_respuesta_reserva(resultado_reserva)

    if decision == "create_stripe":
        reserva = resultado_reserva["session"]

        try:
            sesion = crear_sesion(reserva)

            if not sesion:
                raise CheckoutRevisionRequerida(
                    "Respuesta de Stripe desconocida"
                )

            guardar_sesion(reserva, sesion)

            return {
                "status": "created",
                "session": sesion
            }

        except Exception as exc:
            raise CheckoutRevisionRequerida(
                "Operacion pendiente de conciliacion"
            ) from exc

    if decision == "verify_stripe":
        reserva = resultado_reserva["session"]

        try:
            sesion = verificar_sesion(reserva)

            if not sesion:
                raise CheckoutRevisionRequerida(
                    "No se pudo verificar la sesion"
                )

            return {
                "status": "verified",
                "session": sesion
            }

        except Exception as exc:
            raise CheckoutRevisionRequerida(
                "Operacion pendiente de conciliacion"
            ) from exc

    raise CheckoutRevisionRequerida(
        "La reserva requiere revision antes de continuar"
    )

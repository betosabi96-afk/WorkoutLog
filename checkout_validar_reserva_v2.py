from checkout_validar_reutilizacion import verificar_reutilizacion

def validar_sesion_reservada(
    reserva,
    sesion,
    usuario_id,
    precio_id
):
    """Valida la correspondencia entre PostgreSQL y Stripe."""

    if not isinstance(reserva, dict) or not isinstance(sesion, dict):
        return False

    if reserva.get("status") != "open":
        return False

    reserva_id = str(reserva.get("id") or "")
    if not reserva_id:
        return False

    if reserva.get("user_id") != usuario_id:
        return False

    if reserva.get("stripe_session_id") != sesion.get("id"):
        return False

    if not sesion.get("id"):
        return False

    metadata = sesion.get("metadata") or {}

    if metadata.get("workoutlog_reservation_id") != reserva_id:
        return False

    resultado = verificar_reutilizacion(
        sesion,
        usuario_id,
        precio_id
    )

    return resultado["permitido"] is True

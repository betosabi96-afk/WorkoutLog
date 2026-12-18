def decidir_checkout(reserva):
    """
    Decide la siguiente operacion de Checkout.
    No ejecuta pagos ni modifica PostgreSQL.
    """

    if reserva is None:
        return "reserve"

    estado = reserva.get("status")
    stripe_id = reserva.get("stripe_session_id")

    if estado == "creating":
        return "review"

    if estado == "open" and stripe_id:
        return "verify_stripe"

    if estado == "open" and not stripe_id:
        return "review"

    if estado == "complete":
        return "verify_subscription"

    if estado in ("failed", "expired", "canceled"):
        return "reserve"

    return "review"


if __name__ == "__main__":
    casos = [
        (None, "reserve"),
        ({"status": "creating"}, "review"),
        ({"status": "open", "stripe_session_id": "cs_test_123"}, "verify_stripe"),
        ({"status": "open", "stripe_session_id": None}, "review"),
        ({"status": "complete"}, "verify_subscription"),
        ({"status": "failed"}, "reserve")
    ]

    aprobados = 0

    for reserva, esperado in casos:
        resultado = decidir_checkout(reserva)
        correcto = resultado == esperado

        print("Resultado:", resultado,
              "|", "OK" if correcto else "ERROR")

        aprobados += int(correcto)

    print("PRUEBAS:", aprobados, "/", len(casos))

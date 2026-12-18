from checkout_coordinador import decidir_checkout

def decidir_respuesta_reserva(resultado):
    """
    Decide la accion posterior a una reserva PostgreSQL.
    No llama a Stripe ni modifica datos.
    """
    if not isinstance(resultado, dict):
        return "review"

    reserva = resultado.get("session")

    if not isinstance(reserva, dict):
        return "review"

    if resultado.get("created") is True:
        if reserva.get("status") == "creating" and reserva.get("id"):
            return "create_stripe"
        return "review"

    return decidir_checkout(reserva)


casos = [
    (
        "Reserva nueva",
        {"created": True,
         "session": {"id": "reserva_1", "status": "creating"}},
        "create_stripe"
    ),
    (
        "Reserva existente en creacion",
        {"created": False,
         "session": {"id": "reserva_1", "status": "creating"}},
        "review"
    ),
    (
        "Sesion abierta",
        {"created": False,
         "session": {"status": "open",
                     "stripe_session_id": "cs_test_123"}},
        "verify_stripe"
    ),
    (
        "Respuesta invalida",
        {"created": False, "session": None},
        "review"
    )
]

aprobados = 0

if __name__ == "__main__":
    for nombre, entrada, esperado in casos:
        resultado = decidir_respuesta_reserva(entrada)
        correcto = resultado == esperado

        print(nombre + ":", "OK" if correcto else "ERROR",
              "|", resultado)

        aprobados += int(correcto)

    print("RESULTADO:", aprobados, "/", len(casos))

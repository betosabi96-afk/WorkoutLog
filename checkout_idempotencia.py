import uuid

def checkout_idempotency_key(reservation_id):
    """
    Genera una clave estable para una reserva.
    No modifica PostgreSQL ni llama a Stripe.
    """
    identificador = str(uuid.UUID(str(reservation_id)))
    return "workoutlog_checkout_" + identificador

if __name__ == "__main__":
    ejemplo = "85cbe5e4-6102-443e-a40f-b1b35d3b4e70"

    primera = checkout_idempotency_key(ejemplo)
    segunda = checkout_idempotency_key(ejemplo)

    print("Clave estable:", primera == segunda)
    print("Formato valido:", primera.startswith("workoutlog_checkout_"))

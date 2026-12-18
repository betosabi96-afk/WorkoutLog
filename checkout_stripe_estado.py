import stripe

def consultar_checkout(session_id, stripe_key):
    """
    Consulta el estado de Checkout.
    No crea ni modifica pagos.
    """
    if not stripe_key.startswith("sk_test_"):
        raise ValueError("Solo se permite Stripe Sandbox")

    if not isinstance(session_id, str) or not session_id.startswith("cs_test_"):
        raise ValueError("Sesion de prueba invalida")

    sesion = stripe.checkout.Session.retrieve(
        session_id,
        api_key=stripe_key
    )

    return {
        "id": sesion.id,
        "status": sesion.status,
        "payment_status": sesion.payment_status,
        "expires_at": sesion.expires_at,
        "subscription": sesion.subscription
    }

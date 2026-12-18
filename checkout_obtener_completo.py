import stripe

def obtener_checkout_completo(session_id, stripe_key):
    """Consulta Checkout y sus productos en Stripe Sandbox."""

    if not stripe_key.startswith("sk_test_"):
        raise ValueError("Solo Stripe Sandbox")

    if not session_id.startswith("cs_test_"):
        raise ValueError("Sesion invalida")

    sesion = stripe.checkout.Session.retrieve(
        session_id,
        api_key=stripe_key
    )

    lineas = stripe.checkout.Session.list_line_items(
        session_id,
        limit=100,
        expand=["data.price"],
        api_key=stripe_key
    )

    return {
        "id": sesion.id,
        "client_reference_id": sesion.client_reference_id,
        "mode": sesion.mode,
        "status": sesion.status,
        "payment_status": sesion.payment_status,
        "expires_at": sesion.expires_at,
        "url": sesion.url,
        "metadata": (sesion.metadata.to_dict() if sesion.metadata else {}),
        "line_items": {
            "data": [
                {
                    "quantity": item.quantity,
                    "price": {
                        "id": item.price.id,
                        "currency": item.price.currency,
                        "recurring": {
                            "interval": (
                                item.price.recurring.interval
                                if item.price.recurring else None
                            )
                        }
                    }
                }
                for item in lineas.data
            ]
        }
    }

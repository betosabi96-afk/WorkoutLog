from checkout_idempotencia import checkout_idempotency_key

def crear_checkout_idempotente(
    stripe_client,
    reserva_id,
    usuario_id,
    precio_id,
    clave_stripe
):
    """
    Crea Checkout con una clave de idempotencia.
    No se ejecuta automaticamente.
    """
    if not clave_stripe.startswith("sk_test_"):
        raise ValueError("Solo Stripe Sandbox")

    clave = checkout_idempotency_key(reserva_id)

    return stripe_client.checkout.Session.create(
        mode="subscription",
        line_items=[{
            "price": precio_id,
            "quantity": 1
        }],
        client_reference_id=usuario_id,
        metadata={
            "workoutlog_reservation_id": str(reserva_id)
        },
        subscription_data={
            "metadata": {
                "workoutlog_user_id": usuario_id
            }
        },
        success_url=url_checkout_publica("success"),
        cancel_url=url_checkout_publica("cancel"),
        api_key=clave_stripe,
        idempotency_key=clave
    )


def url_checkout_publica(tipo):
    import os
    from urllib.parse import urlsplit

    if tipo not in ("success", "cancel"):
        raise ValueError("Resultado Checkout invalido")

    base = os.environ.get(
        "WORKOUTLOG_PUBLIC_BASE_URL", ""
    ).strip().rstrip("/")

    solo_local = (
        os.environ.get("WORKOUTLOG_LOCAL_ONLY") == "1"
    )

    if not base:
        if solo_local:
            base = "http://localhost:3002"
        else:
            raise RuntimeError(
                "Falta WORKOUTLOG_PUBLIC_BASE_URL"
            )

    datos = urlsplit(base)
    host = (datos.hostname or "").lower()
    locales = ("localhost", "127.0.0.1", "::1")

    estructura_valida = (
        bool(host)
        and not datos.username
        and not datos.password
        and datos.path in ("", "/")
        and not datos.query
        and not datos.fragment
    )

    try:
        puerto = datos.port
    except ValueError:
        raise RuntimeError("Puerto invalido")

    publica = (
        datos.scheme == "https"
        and host not in locales
        and puerto in (None, 443)
    )

    desarrollo = (
        solo_local
        and datos.scheme == "http"
        and host in locales
        and puerto in (None, 3002)
    )

    if not estructura_valida or not (publica or desarrollo):
        raise RuntimeError(
            "Origen de Checkout no autorizado"
        )

    return base + "/?checkout=" + tipo

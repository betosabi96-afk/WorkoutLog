from datetime import datetime, timezone

def evaluar_checkout(sesion, usuario_esperado, precio_esperado):
    """Evalua una sesion Stripe Sandbox sin modificar datos."""

    if not isinstance(sesion, dict):
        return "invalid"

    if not str(sesion.get("id", "")).startswith("cs_test_"):
        return "invalid"

    if sesion.get("client_reference_id") != usuario_esperado:
        return "invalid"

    if sesion.get("mode") != "subscription":
        return "invalid"

    if not isinstance(precio_esperado, str) or not precio_esperado.startswith("price_"):
        return "invalid"

    items = sesion.get("line_items", {}).get("data", [])

    if len(items) != 1:
        return "invalid"

    item = items[0]
    precio = item.get("price", {})

    if precio.get("id") != precio_esperado:
        return "invalid"

    if item.get("quantity") != 1:
        return "invalid"

    if precio.get("currency") != "mxn":
        return "invalid"

    recurrente = precio.get("recurring") or {}

    if recurrente.get("interval") != "month":
        return "invalid"

    estado = sesion.get("status")

    if estado == "complete":
        return "complete"

    if estado == "expired":
        return "expired"

    if estado != "open":
        return "invalid"

    if sesion.get("payment_status") != "unpaid":
        return "invalid"

    vencimiento = sesion.get("expires_at")

    if not isinstance(vencimiento, int):
        return "invalid"

    if datetime.fromtimestamp(
        vencimiento, timezone.utc
    ) <= datetime.now(timezone.utc):
        return "expired"

    if not sesion.get("url"):
        return "invalid"

    return "reusable"

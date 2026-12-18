from checkout_conciliacion_v2 import evaluar_checkout

def verificar_reutilizacion(
    sesion,
    usuario_id,
    precio_id
):
    """
    Comprueba si una sesion puede reutilizarse.
    No realiza llamadas externas.
    """

    resultado = evaluar_checkout(
        sesion,
        usuario_id,
        precio_id
    )

    if resultado == "reusable":
        return {
            "permitido": True,
            "accion": "reutilizar"
        }

    if resultado == "complete":
        return {
            "permitido": False,
            "accion": "verificar_suscripcion"
        }

    if resultado == "expired":
        return {
            "permitido": False,
            "accion": "revisar_vencimiento"
        }

    return {
        "permitido": False,
        "accion": "revision_manual"
    }

import os
import stripe
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(".env"))

def verificar_contrataciones_stripe(user_id, clave):
    if not clave.startswith("sk_test_"):
        raise RuntimeError("Solo Stripe Sandbox")

    abiertas = 0
    completadas = 0
    suscripciones_vinculadas = set()

    for sesion in stripe.checkout.Session.list(
        limit=100,
        api_key=clave
    ).auto_paging_iter():

        if sesion.livemode:
            continue

        if (
            sesion.mode != "subscription"
            or sesion.client_reference_id != user_id
        ):
            continue

        if sesion.status == "open":
            abiertas += 1

        if sesion.status == "complete":
            completadas += 1

        if sesion.subscription:
            referencia = sesion.subscription
            sid = (
                referencia if isinstance(referencia, str)
                else referencia.id
            )
            suscripciones_vinculadas.add(sid)

    pendientes = 0

    for sub in stripe.Subscription.list(
        limit=100,
        status="all",
        api_key=clave
    ).auto_paging_iter():

        if sub.livemode:
            continue

        metadata = (
            sub.metadata.to_dict()
            if sub.metadata else {}
        )

        vinculada = (
            metadata.get("workoutlog_user_id") == user_id
            or sub.id in suscripciones_vinculadas
        )

        if vinculada and sub.status not in (
            "canceled", "incomplete_expired"
        ):
            pendientes += 1

    bloqueado = (
        abiertas > 0
        or completadas > 0
        or pendientes > 0
    )

    return {
        "checkout_abiertos": abiertas,
        "checkout_completados": completadas,
        "suscripciones_no_terminales": pendientes,
        "requiere_revision": bloqueado
    }


if __name__ == "__main__":
    clave = os.environ["STRIPE_SECRET_KEY"]
    usuario = "5d0467ff-4641-4b88-bf4b-96f4c56c987f"

    resultado = verificar_contrataciones_stripe(
        usuario, clave
    )

    for campo, valor in resultado.items():
        print(campo + ":", valor)

    print("Consulta Sandbox: OK")

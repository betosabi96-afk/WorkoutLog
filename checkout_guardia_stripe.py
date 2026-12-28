"""Protección de Checkout de WorkoutLog, exclusivamente en Stripe Sandbox."""
from dataclasses import dataclass
from uuid import UUID

import stripe


@dataclass(frozen=True)
class CierreConfirmado:
    usuario: str
    reserva: str
    sesion: str
    suscripcion: str
    cliente: str


def _id(objeto):
    return objeto if isinstance(objeto, str) else getattr(objeto, "id", None)


def _meta(objeto, campo):
    metadata = getattr(objeto, "metadata", None)
    if metadata is None:
        return None
    if hasattr(metadata, "to_dict"):
        metadata = metadata.to_dict()
    return metadata.get(campo) if isinstance(metadata, dict) else None


def _cierre(sesion, sub, usuario):
    # Un Checkout completado no caduca por el mero paso del tiempo.
    # Exigir evidencia de la cancelación y coincidencia de ambos titulares.
    if sub is None or sub.status != "canceled":
        return None
    cliente = _id(sesion.customer)
    reserva = _meta(sesion, "workoutlog_reservation_id")
    if not (
        sesion.livemode is False and sub.livemode is False
        and sesion.mode == "subscription" and sesion.status == "complete"
        and sesion.client_reference_id == usuario
        and _meta(sub, "workoutlog_user_id") == usuario
        and isinstance(sesion.id, str) and sesion.id.startswith("cs_test_")
        and isinstance(sub.id, str) and sub.id.startswith("sub_")
        and _id(sesion.subscription) == sub.id
        and isinstance(cliente, str) and cliente.startswith("cus_")
        and cliente == _id(sub.customer)
        and isinstance(reserva, str)
    ):
        return None
    try:
        reserva = str(UUID(reserva))
    except ValueError:
        return None
    return CierreConfirmado(usuario, reserva, sesion.id, sub.id, cliente)


def verificar_contrataciones_stripe(user_id, clave):
    if not isinstance(clave, str) or not clave.startswith("sk_test_"):
        raise RuntimeError("Solo Stripe Sandbox")
    usuario = str(UUID(str(user_id)))
    abiertas = pendientes = 0
    completas, vinculadas, anteriores = [], set(), {}
    for sesion in stripe.checkout.Session.list(
        limit=100, api_key=clave
    ).auto_paging_iter():
        if sesion.mode != "subscription" or sesion.client_reference_id != usuario:
            continue
        if sesion.livemode is not False:
            raise RuntimeError("Sesion ajena a Sandbox")
        sid = _id(sesion.subscription)
        if sid:
            vinculadas.add(sid)
        if sesion.status == "open":
            abiertas += 1
        elif sesion.status == "complete":
            completas.append(sesion)
        elif sesion.status != "expired":
            raise RuntimeError("Estado Checkout desconocido")

    for sub in stripe.Subscription.list(
        limit=100, status="all", api_key=clave
    ).auto_paging_iter():
        if sub.id not in vinculadas and _meta(sub, "workoutlog_user_id") != usuario:
            continue
        if sub.livemode is not False or sub.id in anteriores:
            raise RuntimeError("Suscripcion no verificable")
        anteriores[sub.id] = sub
        if sub.status not in ("canceled", "incomplete_expired"):
            pendientes += 1

    cierres = []
    for sesion in completas:
        sub = anteriores.get(_id(sesion.subscription))
        cierre = _cierre(sesion, sub, usuario)
        if cierre is not None:
            cierres.append(cierre)
    if any(len({getattr(c, campo) for c in cierres}) != len(cierres)
           for campo in ("sesion", "reserva", "suscripcion")):
        raise RuntimeError("Referencias duplicadas en Checkout")

    sin_confirmar = len(completas) - len(cierres)
    return {
        "checkout_abiertos": abiertas,
        # V4 solo admite reutilizar una sesión abierta sin pagos sin aclarar.
        "checkout_completados": sin_confirmar,
        "suscripciones_no_terminales": pendientes,
        "requiere_revision": bool(abiertas or sin_confirmar or pendientes),
        "cierres_confirmados": tuple(cierres),
    }

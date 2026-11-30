import logging
import threading
import time
import requests
from datetime import datetime, timezone

from app.clients.ghl_client import update_opportunity, create_opportunity
from app.core.config import (
    GHL_API_KEY,
    GHL_LOCATION_ID,
    CUSTOM_FIELD_NETSUITE_OPPORTUNITY_ID,
    MODO_SIMULACION,
    PIPELINE_ID,
    ADOPCION_ACTIVA,
    ADOPCION_DIAS_MAX,
    ADOPCION_ETAPAS,
    VENTANA_ALTAS_SEGUNDOS
)

logger = logging.getLogger("ghl_service")

GHL_BASE_URL = "https://services.leadconnectorhq.com"


# ===============================
# SEARCH OPPORTUNITY (ESTILO PRESUPUESTO)
# ===============================
def buscar_oportunidades_contacto(contact_id):
    """Todas las oportunidades del contacto (cualquier pipeline y estado).
    Devuelve None si GHL responde con error."""

    resp = requests.get(
        f"{GHL_BASE_URL}/opportunities/search",
        headers={
            "Authorization": f"Bearer {GHL_API_KEY}",
            "Accept": "application/json",
            "Version": "2021-07-28"
        },
        params={
            "location_id": GHL_LOCATION_ID,
            "contact_id": contact_id,
            "limit": 100
        },
        timeout=15
    )

    if resp.status_code not in (200, 201):
        logger.error(f"GHL search error: {resp.text}")
        return None

    return resp.json().get("opportunities", [])


def _valor_cf(cf):
    return (
        cf.get("fieldValue")
        or cf.get("fieldValueString")
        or cf.get("value")
    )


def id_netsuite_de(opp):
    """Valor del campo ID NetSuite de la oportunidad de GHL ("" si no tiene)."""
    for cf in opp.get("customFields", []) or []:
        if cf.get("id") == CUSTOM_FIELD_NETSUITE_OPPORTUNITY_ID:
            valor = _valor_cf(cf)
            return str(valor).strip() if valor not in (None, "") else ""
    return ""


def find_opportunity(contact_id, opportunity_id, opportunities=None):

    logger.info("========== GHL OPPORTUNITY SEARCH ==========")
    logger.info(f"Contact ID: {contact_id}")
    logger.info(f"NS Opportunity ID: {opportunity_id}")

    if opportunities is None:
        opportunities = buscar_oportunidades_contacto(contact_id)
        if opportunities is None:
            return None

    logger.info(f"📦 Opportunities found: {len(opportunities)}")

    for opp in opportunities:
        logger.info(f"Checking Opportunity ID: {opp.get('id')} - {opp.get('name')}")
        if id_netsuite_de(opp) == str(opportunity_id):
            logger.info("🎯 MATCH FOUND BY NS ID")
            return opp

    logger.warning("❌ No matching opportunity found")
    return None


# ===============================
# ADOPCIÓN (opción D)
# ===============================
def _fecha(valor):
    if not valor:
        return None
    try:
        fecha = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except ValueError:
        return None
    return fecha if fecha.tzinfo else fecha.replace(tzinfo=timezone.utc)


def _ultimo_movimiento(opp):
    fechas = [
        _fecha(opp.get(k))
        for k in ("lastStageChangeAt", "lastStatusChangeAt", "updatedAt", "createdAt")
    ]
    fechas = [f for f in fechas if f]
    return max(fechas) if fechas else None


def elegir_para_adoptar(opportunities):
    """Oportunidad del contacto que se puede adoptar: abierta, en el
    pipeline Visitas (PIPELINE_ID), en una etapa previa al presupuesto
    (ADOPCION_ETAPAS), sin ID de NetSuite y con un movimiento
    en los últimos ADOPCION_DIAS_MAX días. Si hay varias, la más reciente.
    Devuelve (oportunidad o None, cantidad de candidatas)."""
    ahora = datetime.now(timezone.utc)
    candidatas = []

    for opp in opportunities or []:
        if opp.get("pipelineId") != PIPELINE_ID:
            continue
        if opp.get("status") != "open":
            continue
        if opp.get("pipelineStageId") not in ADOPCION_ETAPAS:
            continue
        if id_netsuite_de(opp):
            continue
        movimiento = _ultimo_movimiento(opp)
        if not movimiento or (ahora - movimiento).days > ADOPCION_DIAS_MAX:
            logger.info(
                f"Oportunidad {opp.get('id')} sin ID NS descartada para adoptar: "
                f"último movimiento {movimiento} (máximo {ADOPCION_DIAS_MAX} días)"
            )
            continue
        candidatas.append((movimiento, opp))

    if not candidatas:
        return None, 0

    candidatas.sort(key=lambda t: t[0], reverse=True)
    return candidatas[0][1], len(candidatas)


def build_adopt_payload(create_payload):
    """Mismo contenido que el alta, sin los campos que el PUT no acepta
    (locationId y contactId): pipeline, etapa, nombre, estado, campos
    personalizados (con el ID de NetSuite) y propietario."""
    return {
        k: v for k, v in (create_payload or {}).items()
        if k not in ("locationId", "contactId")
    }


# ===============================
# PROPIETARIO RECHAZADO → REINTENTO SIN PROPIETARIO
# ===============================
# Si GHL rechaza el envío (4xx) y llevaba propietario (ID de usuario
# inexistente o mal cargado en NetSuite), se reintenta sin él para que la
# oportunidad se guarde igual. Devuelve (respuesta, info del propietario).
def _enviar_con_propietario(enviar, payload, representante):
    assigned_to = payload.get("assignedTo")

    if not assigned_to:
        return enviar(payload), {"estado": "sin_dato", "representante": representante}

    resp = enviar(payload)

    if 400 <= resp.status_code < 500:
        logger.warning(
            f"GHL rechazó el envío con propietario {assigned_to} ({representante}): "
            f"se reintenta sin propietario"
        )
        detalle = resp.text[:300]
        sin_propietario = {k: v for k, v in payload.items() if k != "assignedTo"}
        resp = enviar(sin_propietario)
        return resp, {
            "estado": "rechazado",
            "ghl_user_id": assigned_to,
            "representante": representante,
            "detalle": detalle
        }

    return resp, {"estado": "asignado", "ghl_user_id": assigned_to, "representante": representante}


# ===============================
# ALTAS RECIENTES (anti-duplicado)
# ===============================
# ID de oportunidad de NetSuite -> (momento, ID de la oportunidad de GHL).
# En memoria: alcanza porque el servicio corre en un solo proceso y la
# ventana es corta. Un reinicio sólo la vacía.
_altas_recientes = {}
_altas_lock = threading.Lock()


def _alta_reciente(ns_id):
    if VENTANA_ALTAS_SEGUNDOS <= 0 or not ns_id:
        return None
    ahora = time.monotonic()
    with _altas_lock:
        for clave, (momento, _) in list(_altas_recientes.items()):
            if ahora - momento > VENTANA_ALTAS_SEGUNDOS:
                del _altas_recientes[clave]
        dato = _altas_recientes.get(str(ns_id))
    return dato[1] if dato else None


def _registrar_alta(ns_id, ghl_id):
    if VENTANA_ALTAS_SEGUNDOS <= 0 or not ns_id or not ghl_id:
        return
    with _altas_lock:
        _altas_recientes[str(ns_id)] = (time.monotonic(), ghl_id)


def _id_creado(resp):
    try:
        cuerpo = resp.json()
        return (cuerpo.get("opportunity") or cuerpo).get("id")
    except Exception:
        return None


# ===============================
# SYNC OPPORTUNITY (CREATE + UPDATE)
# ===============================
def sync_opportunity(
    contact_id,
    opportunity_id=None,
    netsuite_opportunity_id=None,
    create_payload=None,
    update_payload_builder=None,
    representante=None
):

    # ===============================
    # COMPATIBILIDAD DE NOMBRE
    # ===============================
    if opportunity_id is None:
        opportunity_id = netsuite_opportunity_id

    logger.info("========== OPPORTUNITY SYNC NS → GHL ==========")
    logger.info(f"NS Opportunity ID: {opportunity_id}")

    # ===============================
    # VALIDACIÓN
    # ===============================
    if not contact_id:
        logger.error("❌ Missing contact_id → aborting")
        return {"error": "missing_contact_id"}

    # ===============================
    # SEARCH
    # ===============================
    reciente = _alta_reciente(opportunity_id)

    if reciente:
        # Ya se creó (o adoptó) hace instantes: GHL puede no devolverla
        # todavía en la búsqueda. Se trata como existente, sin buscar.
        logger.info(
            f"Oportunidad NS {opportunity_id} creada hace menos de "
            f"{VENTANA_ALTAS_SEGUNDOS} s ({reciente}) → no se vuelve a crear"
        )
        opportunities = []
        matching = {"id": reciente, "reciente": True}
    else:
        opportunities = buscar_oportunidades_contacto(contact_id)
        if opportunities is None:
            # Sin respuesta de GHL no se crea: podría duplicar.
            return {"error": "ghl_search_error"}

        matching = find_opportunity(contact_id, opportunity_id, opportunities)

    # ===============================
    # ADOPT (opción D)
    # ===============================
    # No hay ninguna con el ID de NetSuite: se adopta la oportunidad que el
    # workflow movió a Visitas al agendar la visita, si existe.
    if not matching and ADOPCION_ACTIVA:

        candidata, cantidad = elegir_para_adoptar(opportunities)

        if candidata:
            ghl_id = candidata["id"]
            payload = build_adopt_payload(create_payload)

            logger.info("========== ADOPTING OPPORTUNITY ==========")
            logger.info(
                f"GHL ID: {ghl_id} ({candidata.get('name')}) - "
                f"candidatas: {cantidad}"
            )

            if MODO_SIMULACION:
                logger.info(f"[SIMULACION] PUT {GHL_BASE_URL}/opportunities/{ghl_id}")
                logger.info(f"[SIMULACION] Payload: {payload}")
                return {
                    "action": "adopted",
                    "status": 200,
                    "simulado": True,
                    "id": ghl_id,
                    "candidatas": cantidad,
                    "payload": payload
                }

            resp, propietario = _enviar_con_propietario(
                lambda p: update_opportunity(opportunity_id=ghl_id, payload=p),
                payload,
                representante
            )

            resultado = {
                "action": "adopted",
                "status": resp.status_code,
                "id": ghl_id,
                "candidatas": cantidad,
                "propietario": propietario
            }
            if resp.status_code not in (200, 201):
                resultado["ghl_error"] = resp.text[:1000]
            else:
                _registrar_alta(opportunity_id, ghl_id)
            return resultado

        logger.info("Sin oportunidad para adoptar → se crea una nueva")

    # ===============================
    # CREATE
    # ===============================
    if not matching:

        logger.warning("⚠️ Opportunity not found → creating")

        # ===============================
        # MODO SIMULACIÓN (servidor local)
        # ===============================
        # No crea en GHL: registra el alta exacta que habría hecho. Sólo
        # aplica a este flujo (webhook de NetSuite), no al sitio interno.
        if MODO_SIMULACION:
            logger.info(f"[SIMULACION] POST {GHL_BASE_URL}/opportunities/")
            logger.info(f"[SIMULACION] Payload: {create_payload}")
            return {
                "action": "created",
                "status": 201,
                "simulado": True,
                "payload": create_payload
            }

        resp, propietario = _enviar_con_propietario(
            create_opportunity, create_payload, representante
        )

        resultado = {
            "action": "created",
            "status": resp.status_code,
            "propietario": propietario
        }
        if resp.status_code not in (200, 201):
            resultado["ghl_error"] = resp.text[:1000]
        else:
            ghl_id_nuevo = _id_creado(resp)
            if ghl_id_nuevo:
                resultado["id"] = ghl_id_nuevo
                _registrar_alta(opportunity_id, ghl_id_nuevo)
            else:
                logger.warning("No se pudo leer el ID de la oportunidad creada: sin control de duplicado")
        return resultado

    # ===============================
    # EXISTS → UPDATE (nombre, título y unidad comercial)
    # ===============================
    # Pasa al reenviar desde el botón "Enviar a GHL" de NetSuite. No cambia
    # etapa ni estado (ver build_update_payload).
    ghl_id = matching["id"]

    logger.info("========== EXISTING OPPORTUNITY ==========")
    logger.info(f"GHL ID: {ghl_id}")

    if not update_payload_builder:
        logger.info("⏭ Opportunity already exists → no update builder, no action taken")
        return {
            "action": "already_exists",
            "id": ghl_id
        }

    payload = update_payload_builder(matching)

    if MODO_SIMULACION:
        logger.info(f"[SIMULACION] PUT {GHL_BASE_URL}/opportunities/{ghl_id}")
        logger.info(f"[SIMULACION] Payload: {payload}")
        return {
            "action": "updated",
            "status": 200,
            "simulado": True,
            "id": ghl_id,
            "payload": payload
        }

    resp, propietario = _enviar_con_propietario(
        lambda p: update_opportunity(opportunity_id=ghl_id, payload=p),
        payload,
        representante
    )

    resultado = {
        "action": "updated",
        "status": resp.status_code,
        "id": ghl_id,
        "custom_fields_enviados": payload.get("customFields"),
        "propietario": propietario
    }
    if matching.get("reciente"):
        resultado["alta_reciente"] = True
    if resp.status_code not in (200, 201):
        resultado["ghl_error"] = resp.text[:1000]
    return resultado


# ===============================
# UPDATE (DESHABILITADO - FUTURO)
# ===============================
# def update_flow(matching, update_payload_builder):
#
#     ghl_id = matching["id"]
#
#     logger.info("========== EXISTING OPPORTUNITY ==========")
#     logger.info(f"GHL ID: {ghl_id}")
#
#     payload = update_payload_builder(matching)
#
#     current_stage = matching.get("pipelineStageId")
#     current_status = matching.get("status")
#
#     if (
#         current_stage == payload.get("pipelineStageId")
#         and current_status == payload.get("status")
#     ):
#         logger.info("⏭ No changes (idempotent)")
#         return {"status": "already_updated"}
#
#     logger.info("========== FINAL UPDATE ==========")
#     logger.info(f"Stage: {current_stage} → {payload.get('pipelineStageId')}")
#     logger.info(f"Status: {current_status} → {payload.get('status')}")
#
#     resp = update_opportunity(
#         opportunity_id=ghl_id,
#         payload=payload
#     )
#
#     logger.info("========== GHL UPDATE RESPONSE ==========")
#     logger.info(f"STATUS: {resp.status_code}")
#     logger.info(f"BODY: {resp.text}")
#
#     return {"action": "updated"}


# backward compatibility
upsert_opportunity = sync_opportunity
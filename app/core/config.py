# app/core/config.py

import os
from dotenv import load_dotenv

load_dotenv()

# =========================
# GHL CORE
# =========================
GHL_API_KEY = os.getenv("GHL_API_KEY")
GHL_LOCATION_ID = os.getenv("LOCATION_ID")

PIPELINE_ID = os.getenv("PIPELINE_ID")
PIPELINE_STAGE_ID = os.getenv("PIPELINE_STAGE_ID")

# =========================
# CUSTOM FIELDS
# =========================
CUSTOM_FIELD_NETSUITE_OPPORTUNITY_ID = os.getenv("CUSTOM_FIELD_NETSUITE_OPPORTUNITY_ID")

# =========================
# SUPABASE (prueba piloto — sincronización Oportunidad → GHL)
# =========================
# Se usa la anon key + el access token del usuario logueado en la web
# interna (reenviado en el Authorization header), NUNCA una service_role
# key acá: la autorización real la dan las políticas RLS de
# integracion-ghl-ns sobre las tablas contacto/oportunidad.
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY")

# =========================
# CORS (para que la web interna pueda llamar a este servicio desde el navegador)
# =========================
# Lista separada por comas, ej: "https://interna.spseguridad.com.ar,https://otra.com"
# Si queda vacía, se permite cualquier origen (útil mientras la web interna
# todavía no tiene un dominio de producción fijo) — restringir apenas se
# tenga el dominio definitivo.
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]

# =========================
# MIGRACIÓN AL SERVIDOR LOCAL (Parte II)
# =========================
# Interruptores para la réplica de la Etapa 2. Apagados por defecto: sin
# estas variables el webhook se comporta igual que en Render.
# Afectan SÓLO a /webhook/opportunity (el que llama NetSuite). El endpoint
# del sitio interno (/admin/sync-oportunidad) no los usa y sigue creando
# oportunidades reales en GHL.

# MODO_SIMULACION=true -> el webhook hace la búsqueda real en GHL pero no
# crea la oportunidad: registra en el log, con el prefijo [SIMULACION], el
# alta exacta que habría hecho.
MODO_SIMULACION = os.getenv("MODO_SIMULACION", "false").strip().lower() in (
    "true", "1", "si", "sí", "yes"
)

# WEBHOOK_SECRET con valor -> /webhook/opportunity exige el header
# X-Integration-Secret (o el parámetro ?token=) y rechaza con 401 lo que no
# lo traiga. Vacío -> no exige nada.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

# =========================
# ADOPCIÓN DE LA OPORTUNIDAD DE LA VISITA (opción D, 30/11/2026)
# =========================
# Al agendar la visita, el workflow "Visita Agendada (Comercial)" mueve la
# oportunidad del contacto de Comercial a Visitas, sin ID de NetSuite. Cuando
# llega la oportunidad de NetSuite y no hay ninguna con ese ID, la Etapa 2
# "adopta" esa oportunidad (le carga el ID y los datos de NetSuite) en lugar
# de crear otra. Sólo crea una nueva si no hay ninguna para adoptar.
#
# ADOPCION_ACTIVA=true -> adopta. Apagado por defecto: sin la variable el
# servicio se comporta como antes (busca por ID de NetSuite o crea).
ADOPCION_ACTIVA = os.getenv("ADOPCION_ACTIVA", "false").strip().lower() in (
    "true", "1", "si", "sí", "yes"
)

# Antigüedad máxima (días desde el último movimiento) de la oportunidad a
# adoptar. Evita tomar una visita vieja para una venta nueva.
try:
    ADOPCION_DIAS_MAX = int(os.getenv("ADOPCION_DIAS_MAX", "30"))
except ValueError:
    ADOPCION_DIAS_MAX = 30

# Etapas de Visitas desde las que se puede adoptar: las previas al
# presupuesto (donde deja la oportunidad el workflow de la visita). No se
# adopta desde "Presupuesto enviado" ni posteriores, porque ahí hay
# oportunidades que ya creó la integración. Lista separada por comas.
ADOPCION_ETAPAS = {
    e.strip() for e in os.getenv(
        "ADOPCION_ETAPAS",
        "71989c58-aeee-4c5a-bfc6-02997375065b,"   # Visita coordinada
        "5dc95c7f-0b33-4a04-aa45-d078cc571920,"   # Reagendar
        "3bcc1dd2-70de-47af-b123-2aaa6e6bc818"    # Efectuada
    ).split(",") if e.strip()
}

# =========================
# ALTAS RECIENTES (evita duplicados, 30/11/2026)
# =========================
# Si NetSuite manda dos veces seguidas la misma oportunidad, la búsqueda de
# GHL puede no encontrar todavía la recién creada (tarda unos segundos en
# indexarla) y se creaba otra. Durante esta ventana el servicio recuerda
# las altas y adopciones que hizo y no vuelve a crear: actualiza esa misma
# oportunidad. 0 desactiva el control.
try:
    VENTANA_ALTAS_SEGUNDOS = int(os.getenv("VENTANA_ALTAS_SEGUNDOS", "120"))
except ValueError:
    VENTANA_ALTAS_SEGUNDOS = 120

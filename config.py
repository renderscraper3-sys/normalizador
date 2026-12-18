from __future__ import annotations

import os
import re
from dotenv import load_dotenv

load_dotenv()

EN_CLOUD = os.getenv("GITHUB_ACTIONS", "").lower() == "true" or os.getenv("MODO_CLOUD", "") == "1"

# Tiempo máximo por corrida en GitHub Actions (335 min = 5h 35m, dejando 25 min de margen antes del corte de 6h)
MAX_RUNTIME_MIN = int(os.getenv("MAX_RUNTIME_MIN", "335" if EN_CLOUD else "0"))
MARGEN_CIERRE_SEG = int(os.getenv("MARGEN_CIERRE_SEG", "480"))  # 8 minutos para sincronizar Supabase y cerrar

# Modelos Gemini operativos
GEMINI_MODEL = str(os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")).strip() or "gemini-3.5-flash-lite"
MODELOS_OPERATIVOS = list(
    dict.fromkeys(
        m for m in [GEMINI_MODEL, "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
        if m and not any(x in m for x in ("2.0", "2.5", "3.6", "image"))
    )
)
TIMEOUT_GEMINI_SEG = int(os.getenv("TIMEOUT_GEMINI_SEG", "45"))

# Telegram (prioriza el chat de pruebas si está definido)
TELEGRAM_BOT_TOKEN = re.sub(r"[\[\]\(\)\s]", "", os.getenv("TELEGRAM_BOT_TOKEN", ""))
TELEGRAM_CHAT_ID = (
    os.getenv("TELEGRAM_TEST_CHAT_ID", "").strip()
    or os.getenv("TELEGRAM_CHAT_ID", "").strip()
)
TG_API_BASE = "https://api.telegram.org/bot"

# Supabase
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://grehiohdpbtjdfdffxhg.supabase.co").strip()
def resolver_supabase_key(entorno=None) -> str:
    """Prioriza la credencial explícita de servidor sobre la clave genérica heredada."""
    entorno = os.environ if entorno is None else entorno
    return (
        str(entorno.get("SUPABASE_SERVICE_ROLE_KEY", "") or "").strip()
        or str(entorno.get("SUPABASE_KEY", "") or "").strip()
    )


SUPABASE_KEY = resolver_supabase_key()
SUPABASE_TABLA_PRODUCTOS = os.getenv("SUPABASE_TABLA_PRODUCTOS", "productos").strip()
SUPABASE_TABLA_ESTADO = os.getenv("SUPABASE_TABLA_ESTADO", "pipeline_estado").strip()
SUPABASE_TABLA_OBSERVACIONES = os.getenv("SUPABASE_TABLA_OBSERVACIONES", "observaciones_productos").strip()\nSUPABASE_TABLA_SCRAPERS = os.getenv("SUPABASE_TABLA_SCRAPERS", "scrapers_codigo").strip()\nSUPABASE_TABLA_AUDITORIA = os.getenv("SUPABASE_TABLA_AUDITORIA", "auditoria_semantica").strip()\nSUPABASE_TABLA_MEMORIA = os.getenv("SUPABASE_TABLA_MEMORIA", "memoria_semantica").strip()
SUPABASE_BATCH_SIZE = int(os.getenv("SUPABASE_BATCH_SIZE", "60"))

# Rutas y carpetas
OUT_DIR = "scrapers_generados"
BACKUP_DIR = ".backups"
INCIDENTE_FILE = "ultimo_incidente.json"
PROGRESO_FILE = "progreso_scrapers.json"
REPORTE_FILE = "reporte_scrapers_no_vtex.json"
MEMORIA_PATRONES_FILE = "memoria_patrones.json"
SENSORES_RADIOGRAFIA_FILE = "sensores_radiografia.json"
VTEX_ARCHIVE_FILE = "urls_vtex_analisis.json"
MAPA_MERCADOS_FILE = os.getenv("MAPA_MERCADOS_FILE", "mapa_mercados_tiendas.json")
INTERVALO_LOGS_CMD_SEG = int(os.getenv("INTERVALO_LOGS_CMD_SEG", "300"))
ESTADO_AUDITORIA_FILE = "estado_auditoria_viva.json"
LIVE_LOG_FILE = "guardian_live.log"

EXIT_CODE_INCIDENTE_SCRAPER = 42

# Concurrencia cloud: 8 procesos IO-bound, configurable por entorno; local: 10 por defecto.
MAX_PROCESOS_SIMULTANEOS = int(os.getenv("MAX_PROCESOS_SIMULTANEOS", "8" if EN_CLOUD else "10"))
INTERVALO_AUDITORIA_VIVA_SEG = int(os.getenv("INTERVALO_AUDITORIA_VIVA_SEG", "90"))
CICLOS_ESTANCAMIENTO_RESCATE = 3
CICLOS_META_EVOLUCION_SISTEMA = 6
UMBRAL_VISITADAS_CERO_GUARDADAS = 50
UMBRAL_INACTIVIDAD_CERO_GUARDADAS_SEG = 180
MAX_SILENCIO_WORKER_SEG = 120

MAX_INTENTOS_SIN_MEJORA = 3
MAX_INTENTOS_TOTALES_CON_PROGRESO = 8

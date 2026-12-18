from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

MAPA_MERCADOS_FILE = os.getenv("MAPA_MERCADOS_FILE", "mapa_mercados_tiendas.json")
_LOCK = threading.RLock()
_MAPA_CACHE: Optional[Dict[str, Any]] = None
_MAPA_CACHE_MTIME: Optional[float] = None
_MAPA_CACHE_CARGADO_EN = 0.0
_MAPA_CACHE_TTL_SEG = 30.0

# Los TLD de país se usan como evidencia fuerte del mercado del sitio,
# nunca del origen geográfico del producto ni del prefijo del EAN.
_TLD_PAIS = {
    "mx": "MX", "cl": "CL", "co": "CO", "pe": "PE", "uy": "UY",
    "br": "BR", "es": "ES", "uk": "GB", "de": "DE", "fr": "FR",
    "it": "IT", "nl": "NL", "se": "SE", "ca": "CA", "au": "AU",
    "ec": "EC", "sg": "SG",
    "jp": "JP", "cn": "CN", "in": "IN", "eu": "EU",
}
_PAISES_VALIDOS = {"AR", *_TLD_PAIS.values()}

_ALIAS_PAIS = {
    "ARGENTINA": "AR", "CHILE": "CL", "MEXICO": "MX", "MÉXICO": "MX",
    "BRASIL": "BR", "BRAZIL": "BR", "ESPAÑA": "ES", "ESPANA": "ES",
    "COLOMBIA": "CO", "PERU": "PE", "PERÚ": "PE", "URUGUAY": "UY",
    "ESTADOS UNIDOS": "US", "USA": "US", "UNITED STATES": "US",
}


def normalizar_dominio(valor: Any) -> str:
    texto = str(valor or "").strip().lower()
    if not texto:
        return ""
    if "://" not in texto:
        texto = "//" + texto
    try:
        host = (urlsplit(texto).hostname or "").strip(".").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    try:
        host = host.encode("idna").decode("ascii")
    except (UnicodeError, UnicodeEncodeError):
        return host
    return host


def _normalizar_pais(valor: Any) -> str:
    pais = str(valor or "").strip().upper()
    pais = _ALIAS_PAIS.get(pais, pais)
    if pais == "US":
        return "US"
    return pais if pais in _PAISES_VALIDOS else "UNKNOWN"


def inferir_mercado_html(html: str) -> Dict[str, Any]:
    """
    Clasifica dominios genéricos solo con al menos dos señales independientes.
    Un '$' sin código de moneda no se considera evidencia geográfica.
    """
    texto = str(html or "").lower()
    señales = {
        "AR": {
            "moneda_ars": bool(re.search(r"\bars\b|ar\$\s*\d|pesos argentinos", texto)),
            "identificador_cuit": bool(re.search(r"\bcuit\b|\bcuil\b", texto)),
            "telefono_54": bool(re.search(r"\+54[\s().-]*\d", texto)),
            "envios_argentina": bool(re.search(
                r"env[ií]os? (?:a|dentro de) (?:toda )?argentina|env[ií]os? a todo el pa[ií]s",
                texto,
            )),
        },
        "MX": {
            "moneda_mxn": bool(re.search(r"\bmxn\b|pesos mexicanos", texto)),
            "identificador_rfc": bool(re.search(r"\brfc\b", texto)),
            "telefono_52": bool(re.search(r"\+52[\s().-]*\d", texto)),
        },
        "CL": {
            "moneda_clp": bool(re.search(r"\bclp\b|pesos chilenos", texto)),
            "identificador_rut": bool(re.search(r"\brut\b", texto)),
            "telefono_56": bool(re.search(r"\+56[\s().-]*\d", texto)),
        },
        "CO": {
            "moneda_cop": bool(re.search(r"\bcop\b|pesos colombianos", texto)),
            "identificador_nit": bool(re.search(r"\bnit\b", texto)),
            "telefono_57": bool(re.search(r"\+57[\s().-]*\d", texto)),
        },
        "PE": {
            "moneda_pen": bool(re.search(r"\bpen\b|soles peruanos", texto)),
            "identificador_ruc": bool(re.search(r"\bruc\b", texto)),
            "telefono_51": bool(re.search(r"\+51[\s().-]*\d", texto)),
        },
        "UY": {
            "moneda_uyu": bool(re.search(r"\buyu\b|pesos uruguayos", texto)),
            "identificador_rut": bool(re.search(r"\brut\b", texto)),
            "telefono_598": bool(re.search(r"\+598[\s().-]*\d", texto)),
        },
        "BR": {
            "moneda_brl": bool(re.search(r"\bbrl\b|reais|r\$\s*\d", texto)),
            "identificador_cnpj": bool(re.search(r"\bcnpj\b|\bcpf\b", texto)),
            "telefono_55": bool(re.search(r"\+55[\s().-]*\d", texto)),
        },
        "ES": {
            "moneda_eur": bool(re.search(r"\beur\b|€", texto)),
            "identificador_nif": bool(re.search(r"\bnif\b|\bcif\b", texto)),
            "telefono_34": bool(re.search(r"\+34[\s().-]*\d", texto)),
        },
    }
    puntuaciones = {
        pais: sum(1 for presente in pistas.values() if presente)
        for pais, pistas in señales.items()
    }
    ordenados = sorted(puntuaciones.items(), key=lambda item: item[1], reverse=True)
    if not ordenados or ordenados[0][1] < 2:
        return {
            "mercado": "UNKNOWN", "confianza": 0.0,
            "fuente": "sin_evidencia", "evidencias": [],
        }
    pais, puntos = ordenados[0]
    if len(ordenados) > 1 and ordenados[1][1] == puntos:
        return {
            "mercado": "UNKNOWN", "confianza": 0.0,
            "fuente": "evidencia_ambigua", "evidencias": [],
        }
    evidencias = [nombre for nombre, presente in señales[pais].items() if presente]
    return {
        "mercado": pais,
        "confianza": min(0.95, 0.65 + (puntos - 2) * 0.1),
        "fuente": "evidencia_html",
        "evidencias": evidencias,
    }


def _buscar_override(dominio: str, mapa: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    registros = (mapa or {}).get("dominios", {})
    if not isinstance(registros, dict):
        return None
    host = normalizar_dominio(dominio)
    candidatos = sorted(
        ((normalizar_dominio(k), v) for k, v in registros.items() if isinstance(v, dict)),
        key=lambda par: len(par[0]),
        reverse=True,
    )
    for clave, registro in candidatos:
        if not clave or not (host == clave or host.endswith("." + clave)):
            continue
        pais = _normalizar_pais(registro.get("mercado"))
        if pais == "UNKNOWN":
            continue
        fuente = str(registro.get("fuente") or "mapa")
        return {
            "mercado": pais,
            "estado": "AR_ACTIVO" if pais == "AR" else "INTERNACIONAL",
            "confianza": float(registro.get("confianza", 1.0)),
            "fuente": fuente,
            "evidencias": list(registro.get("evidencias") or ["clasificación guardada"]),
            "dominio": host,
        }
    return None


def clasificar_dominio(
    dominio: Any,
    mapa: Optional[Dict[str, Any]] = None,
    html: str = "",
    mercado_hint: str = "",
) -> Dict[str, Any]:
    host = normalizar_dominio(dominio)
    if not host:
        return {
            "mercado": "UNKNOWN", "estado": "REVISION", "confianza": 0.0,
            "fuente": "sin_dominio", "evidencias": [], "dominio": "",
        }

    # El TLD geográfico es evidencia determinística y prevalece sobre
    # cualquier clasificación anterior, incluso un override equivocado.
    tld = host.rsplit(".", 1)[-1] if "." in host else ""
    if tld == "ar":
        return {
            "mercado": "AR", "estado": "AR_ACTIVO", "confianza": 1.0,
            "fuente": "tld", "evidencias": [".ar"], "dominio": host,
        }
    if tld in _TLD_PAIS:
        pais = _TLD_PAIS[tld]
        return {
            "mercado": pais, "estado": "INTERNACIONAL", "confianza": 0.98,
            "fuente": "tld", "evidencias": [f".{tld}"], "dominio": host,
        }

    # Solo los dominios genéricos pueden usar clasificaciones guardadas.
    override = _buscar_override(host, mapa)
    if override:
        return override

    # Para dominios genéricos (.com, .net, etc.) se admite un mercado
    # previamente verificado o una clasificación por señales del HTML.
    hint = _normalizar_pais(mercado_hint)
    if hint != "UNKNOWN":
        return {
            "mercado": hint,
            "estado": "AR_ACTIVO" if hint == "AR" else "INTERNACIONAL",
            "confianza": 0.85,
            "fuente": "registro_verificado",
            "evidencias": ["mercado explícito en registro de URL verificada"],
            "dominio": host,
        }

    inferido = inferir_mercado_html(html) if html else {
        "mercado": "UNKNOWN", "confianza": 0.0,
        "fuente": "sin_evidencia", "evidencias": [],
    }
    pais = _normalizar_pais(inferido.get("mercado"))
    return {
        "mercado": pais,
        "estado": "AR_ACTIVO" if pais == "AR" else (
            "INTERNACIONAL" if pais != "UNKNOWN" else "REVISION"
        ),
        "confianza": float(inferido.get("confianza", 0.0)),
        "fuente": inferido.get("fuente", "sin_evidencia"),
        "evidencias": list(inferido.get("evidencias") or []),
        "dominio": host,
    }


def clasificar_url_o_tienda(
    url: Any,
    tienda: Any = "",
    mapa: Optional[Dict[str, Any]] = None,
    html: str = "",
    mercado_hint: str = "",
) -> Dict[str, Any]:
    # El dominio de la tienda es la señal principal. La URL se usa como respaldo
    # cuando el identificador de tienda no puede resolverse.
    dominio_tienda = normalizar_dominio(tienda)
    dominio_url = normalizar_dominio(url)
    if dominio_tienda:
        # Si conocemos el dominio de la tienda, un resultado UNKNOWN debe quedar
        # en revisión: no inferir Argentina por una URL secundaria distinta.
        return clasificar_dominio(dominio_tienda, mapa, html, mercado_hint)
    if dominio_url:
        return clasificar_dominio(dominio_url, mapa, html, mercado_hint)
    return clasificar_dominio("", mapa)


def _fusionar_mapas(local: Dict[str, Any], remoto: Dict[str, Any]) -> Dict[str, Any]:
    salida: Dict[str, Any] = {"schema_version": 1, "dominios": {}}
    for fuente in (local, remoto):
        dominios = fuente.get("dominios", {}) if isinstance(fuente, dict) else {}
        if not isinstance(dominios, dict):
            continue
        for dominio, registro in dominios.items():
            if not isinstance(registro, dict):
                continue
            anterior = salida["dominios"].get(dominio, {})
            if anterior.get("fuente") == "manual" and registro.get("fuente") != "manual":
                continue
            salida["dominios"][dominio] = copy.deepcopy(registro)
    return salida


def cargar_mapa_mercados(forzar: bool = False, remoto: bool = True) -> Dict[str, Any]:
    global _MAPA_CACHE, _MAPA_CACHE_MTIME, _MAPA_CACHE_CARGADO_EN
    with _LOCK:
        try:
            mtime_local = os.path.getmtime(MAPA_MERCADOS_FILE)
        except OSError:
            mtime_local = None
        ahora = time.monotonic()
        archivo_cambio = mtime_local != _MAPA_CACHE_MTIME
        cache_vigente = (
            _MAPA_CACHE is not None
            and not forzar
            and not archivo_cambio
            and (ahora - _MAPA_CACHE_CARGADO_EN) < _MAPA_CACHE_TTL_SEG
        )
        if cache_vigente:
            return copy.deepcopy(_MAPA_CACHE)

        local: Dict[str, Any] = {"schema_version": 1, "dominios": {}}
        if os.path.exists(MAPA_MERCADOS_FILE):
            try:
                with open(MAPA_MERCADOS_FILE, "r", encoding="utf-8") as f:
                    contenido = json.load(f)
                if isinstance(contenido, dict):
                    local = contenido
            except (OSError, json.JSONDecodeError):
                pass

        remoto_data: Dict[str, Any] = {}
        if remoto and os.getenv("SUPABASE_URL") and (
            os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        ):
            try:
                from core.supabase_sync import cargar_estado_cloud
                remoto_data = cargar_estado_cloud("mapa_mercados_tiendas") or {}
            except Exception:
                remoto_data = {}
        _MAPA_CACHE = _fusionar_mapas(local, remoto_data)
        _MAPA_CACHE_MTIME = mtime_local
        _MAPA_CACHE_CARGADO_EN = ahora
        return copy.deepcopy(_MAPA_CACHE)


def guardar_mapa_mercados(
    mapa: Dict[str, Any],
    sincronizar_cloud: bool = True,
) -> None:
    global _MAPA_CACHE
    limpio = _fusionar_mapas(mapa or {}, {})
    carpeta = os.path.dirname(os.path.abspath(MAPA_MERCADOS_FILE))
    os.makedirs(carpeta, exist_ok=True)
    temporal = f"{MAPA_MERCADOS_FILE}.{os.getpid()}.tmp"
    with _LOCK:
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(limpio, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, MAPA_MERCADOS_FILE)
        _MAPA_CACHE = copy.deepcopy(limpio)
        try:
            _MAPA_CACHE_MTIME = os.path.getmtime(MAPA_MERCADOS_FILE)
        except OSError:
            _MAPA_CACHE_MTIME = None
        _MAPA_CACHE_CARGADO_EN = time.monotonic()
    if sincronizar_cloud and os.getenv("SUPABASE_URL") and (
        os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    ):
        try:
            from core.supabase_sync import guardar_estado_cloud
            guardar_estado_cloud("mapa_mercados_tiendas", limpio)
        except Exception:
            pass


def registrar_clasificacion_verificada(
    mapa: Dict[str, Any],
    clasificacion: Dict[str, Any],
) -> Dict[str, Any]:
    dominio = normalizar_dominio(clasificacion.get("dominio"))
    pais = _normalizar_pais(clasificacion.get("mercado"))
    if not dominio or pais == "UNKNOWN":
        return mapa
    salida = copy.deepcopy(mapa or {"schema_version": 1, "dominios": {}})
    dominios = salida.setdefault("dominios", {})
    previo = dominios.get(dominio, {})
    if isinstance(previo, dict) and previo.get("fuente") == "manual":
        return salida
    dominios[dominio] = {
        "mercado": pais,
        "estado": "AR_ACTIVO" if pais == "AR" else "INTERNACIONAL",
        "confianza": float(clasificacion.get("confianza", 0.8)),
        "fuente": str(clasificacion.get("fuente") or "evidencia"),
        "evidencias": list(clasificacion.get("evidencias") or []),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return salida


def agregar_override_manual(
    mapa: Dict[str, Any],
    dominio: str,
    mercado: str,
    evidencias: Optional[list] = None,
) -> Dict[str, Any]:
    host = normalizar_dominio(dominio)
    pais = _normalizar_pais(mercado)
    if not host or pais == "UNKNOWN":
        raise ValueError("Dominio o código de mercado no válido.")
    salida = copy.deepcopy(mapa or {"schema_version": 1, "dominios": {}})
    salida.setdefault("dominios", {})[host] = {
        "mercado": pais,
        "estado": "AR_ACTIVO" if pais == "AR" else "INTERNACIONAL",
        "confianza": 1.0,
        "fuente": "manual",
        "evidencias": list(evidencias or ["clasificación manual del operador"]),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return salida

from __future__ import annotations

import atexit
import collections
import hashlib
import json
import os
import re
import runpy
import signal
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.scraper_telemetria import (  # noqa: E402
    contar_productos_y_urls,
    limpiar_url_para_log,
    guardar_json_atomico,
)

ESTADO: Dict[str, Any] = {}
CONTADORES = {
    "requests": 0,
    "http_2xx": 0,
    "http_3xx": 0,
    "http_4xx": 0,
    "http_5xx": 0,
    "exceptions": 0,
    "html_responses": 0,
    "snapshots": 0,
    "product_candidates": 0,
}
_MAX_SNAPSHOTS = 8
_MAX_HTML_CHARS = 180000
_LOCK = None
_RUTA_EVENTOS: Path | None = None
_RUTA_EVENTOS_COLA: Path | None = None
_EVENTOS_COLA_ESCRITOS = 0
_DIR: Path | None = None
_ORIGINAL_REQUEST = None
_DEQUE_ORIGINAL = collections.deque
_SQLITE_CONNECT_ORIGINAL = sqlite3.connect
_COLAS_ACOTADAS = []
_HOST_SCRAPER = str(os.environ.get("SCRAPER_DOMAIN", "") or "").strip().lower().removeprefix("www.")
try:
    _MAX_COLA_URLS = min(3000, max(1, int(os.environ.get("SCRAPER_MAX_PENDING_URLS", "3000"))))
except (TypeError, ValueError):
    _MAX_COLA_URLS = 3000
_MAX_URLS_UNICAS_COLA = min(20000, max(3000, _MAX_COLA_URLS * 10))
try:
    _MAX_EVENTOS = max(100, min(5000, int(os.environ.get("SCRAPER_MAX_TELEMETRY_EVENTS", "5000"))))
except (TypeError, ValueError):
    _MAX_EVENTOS = 5000


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


def _escribir_evento(evento: Dict[str, Any]) -> None:
    if _RUTA_EVENTOS is None:
        return
    if CONTADORES["requests"] + CONTADORES["exceptions"] > _MAX_EVENTOS:
        return
    linea = json.dumps(evento, ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        with _RUTA_EVENTOS.open("a", encoding="utf-8") as archivo:
            archivo.write(linea + "\n")



def _url_cola_para_log(url: str) -> str:
    """Conserva parámetros útiles para depurar URLs, ocultando credenciales y datos sensibles."""
    try:
        partes = urlsplit(str(url or ""))
        sensibles = ("token", "key", "secret", "session", "auth", "password", "email", "phone")
        query = [
            (k, "[REDACTED]" if any(x in k.lower() for x in sensibles) else v)
            for k, v in parse_qsl(partes.query, keep_blank_values=True)
        ]
        return urlunsplit((partes.scheme, partes.netloc, partes.path, urlencode(query, doseq=True), ""))
    except Exception:
        return str(url or "")[:500]


def _registrar_evento_cola(accion: str, item: Any, motivo: str = "", **extra: Any) -> None:
    global _EVENTOS_COLA_ESCRITOS
    if _RUTA_EVENTOS_COLA is None or _EVENTOS_COLA_ESCRITOS >= 10000:
        return
    candidato = item[0] if isinstance(item, (tuple, list)) and item else item
    url = str(candidato) if isinstance(candidato, str) else repr(item)[:500]
    try:
        path = urlsplit(url).path.lower() if isinstance(candidato, str) else ""
    except ValueError:
        path = ""
    if re.search(r"/(?:p|producto|product|articulo|item)/", path):
        tipo = "producto_probable"
    elif re.search(r"(?:page|pagina|p=|paged=|offset=)", url, re.I):
        tipo = "paginacion"
    elif re.search(r"(?:filter|filtro|brand|marca|sort|orden|facet|atributo)=", url, re.I):
        tipo = "filtro_o_faceta"
    elif re.search(r"/(?:categoria|category|cat|catalogo)/", path):
        tipo = "categoria_probable"
    else:
        tipo = "otra"
    pila = traceback.extract_stack(limit=6)
    origen = pila[-4] if len(pila) >= 4 else (pila[-2] if len(pila) >= 2 else None)
    evento = {
        "time": _ahora(), "event": "QUEUE_URL", "action": accion,
        "reason": motivo, "url": _url_cola_para_log(url), "url_type": tipo,
        "source_file": origen.filename if origen else "",
        "source_line": origen.lineno if origen else 0,
        "source_function": origen.name if origen else "",
        **extra,
    }
    try:
        with _LOCK:
            with _RUTA_EVENTOS_COLA.open("a", encoding="utf-8") as archivo:
                archivo.write(json.dumps(evento, ensure_ascii=False, separators=(",", ":")) + "\n")
        _EVENTOS_COLA_ESCRITOS += 1
    except Exception as exc:
        print(f"[QUEUE_LOG_ERROR] {type(exc).__name__}: {str(exc)[:160]}", flush=True)

def _extraer_resumen_html(html: str) -> Dict[str, Any]:
    title = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.I | re.S)
    h1 = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.I | re.S)
    product_jsonld = len(re.findall(
        r'"@type"\s*:\s*(?:\[\s*)?"Product"',
        html,
        re.I,
    ))
    ean_count = len(set(re.findall(r"(?<!\d)\d{8,14}(?!\d)", html)))
    def texto(match):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", match.group(1))).strip()[:160] if match else ""
    return {
        "title": texto(title),
        "h1": texto(h1),
        "product_jsonld": product_jsonld,
        "ean_like_values": ean_count,
    }


def _capturar_respuesta(method: str, url: str, response: Any, elapsed_ms: int) -> None:
    try:
        status = int(response.status_code)
        headers = getattr(response, "headers", {}) or {}
        content_type = str(headers.get("Content-Type") or "")[:120]
        body = response.content or b""
        bytes_n = len(body)
        html = ""
        if "html" in content_type.lower() or body[:300].lower().find(b"<html") >= 0:
            try:
                html = response.text or ""
            except Exception:
                html = body[:_MAX_HTML_CHARS].decode("utf-8", errors="replace")
        if status < 300:
            CONTADORES["http_2xx"] += 1
        elif status < 400:
            CONTADORES["http_3xx"] += 1
        elif status < 500:
            CONTADORES["http_4xx"] += 1
        else:
            CONTADORES["http_5xx"] += 1

        meta = _extraer_resumen_html(html) if html else {}
        path = urlsplit(str(url)).path.lower()
        parece_producto_url = bool(re.search(
            r"/(?:producto|product|articulo|item|p)/|/(?:producto|product|articulo)-",
            path,
        ))
        candidata = bool(
            html and (
                meta.get("product_jsonld", 0) > 0
                or (parece_producto_url and (meta.get("h1") or meta.get("ean_like_values", 0)))
                or (meta.get("ean_like_values", 0) > 0 and meta.get("h1"))
            )
        )
        snapshot_file = ""
        if html:
            CONTADORES["html_responses"] += 1

        if html and _DIR is not None:
            capturar = (
                candidata and CONTADORES["product_candidates"] < 6
            ) or (
                not candidata and status >= 400 and sum(
                    1 for s in ESTADO.get("snapshots", []) if s.get("http_status", 200) >= 400
                ) < 2
            ) or (
                not candidata and CONTADORES["snapshots"] < 2
            )
            if capturar and CONTADORES["snapshots"] < _MAX_SNAPSHOTS:
                indice = CONTADORES["snapshots"] + 1
                digest = hashlib.sha1((str(url) + html[:400]).encode("utf-8", errors="ignore")).hexdigest()[:10]
                snapshot_file = f"pagina_{indice:02d}_{digest}.html"
                (_DIR / snapshot_file).write_text(html[:_MAX_HTML_CHARS], encoding="utf-8")
                CONTADORES["snapshots"] += 1
                if candidata:
                    CONTADORES["product_candidates"] += 1
                ESTADO.setdefault("snapshots", []).append({
                    "file": snapshot_file,
                    "url": limpiar_url_para_log(url),
                    "http_status": status,
                    "content_type": content_type,
                    "product_candidate": candidata,
                    "product_jsonld": int(meta.get("product_jsonld", 0)),
                    "html_chars": len(html),
                    "title": meta.get("title", ""),
                    "h1": meta.get("h1", ""),
                    "ean_like_values": int(meta.get("ean_like_values", 0)),
                })

        ESTADO["http"] = dict(CONTADORES)
        if CONTADORES["requests"] % 10 == 0 or snapshot_file:
            try:
                guardar_json_atomico(_DIR / "estado.json", ESTADO)
            except Exception:
                pass

        _escribir_evento({
            "time": _ahora(),
            "method": str(method).upper(),
            "url": limpiar_url_para_log(url),
            "status": status,
            "elapsed_ms": elapsed_ms,
            "content_type": content_type,
            "bytes": bytes_n,
            "snapshot": snapshot_file,
            "title": meta.get("title", ""),
            "h1": meta.get("h1", ""),
            "product_jsonld": int(meta.get("product_jsonld", 0)),
            "product_candidate": candidata,
        })
    except Exception as exc:
        _escribir_evento({
            "time": _ahora(),
            "method": str(method).upper(),
            "url": limpiar_url_para_log(url),
            "telemetry_error": f"{type(exc).__name__}: {str(exc)[:180]}",
        })


def _instalar_interceptor_requests() -> bool:
    global _ORIGINAL_REQUEST
    try:
        import requests
    except Exception as exc:
        print(f"[TELEMETRIA] requests no disponible: {exc}", flush=True)
        return False

    _ORIGINAL_REQUEST = requests.sessions.Session.request

    def request_interceptado(self, method, url, *args, **kwargs):
        inicio = time.monotonic()
        CONTADORES["requests"] += 1
        try:
            response = _ORIGINAL_REQUEST(self, method, url, *args, **kwargs)
            _capturar_respuesta(
                str(method),
                str(url),
                response,
                int((time.monotonic() - inicio) * 1000),
            )
            return response
        except Exception as exc:
            CONTADORES["exceptions"] += 1
            _escribir_evento({
                "time": _ahora(),
                "method": str(method).upper(),
                "url": limpiar_url_para_log(str(url)),
                "exception": f"{type(exc).__name__}: {str(exc)[:220]}",
                "elapsed_ms": int((time.monotonic() - inicio) * 1000),
            })
            raise

    requests.sessions.Session.request = request_interceptado
    return True


def _finalizar(exit_code: int, status: str, error: str = "") -> None:
    if not ESTADO:
        return
    ESTADO["finished_at"] = _ahora()
    ESTADO["status"] = status
    ESTADO["exit_code"] = int(exit_code)
    ESTADO["error"] = str(error or "")[:1200]
    ESTADO["http"] = dict(CONTADORES)
    ESTADO["cola_control"] = _resumen_control_colas()
    ESTADO["db_fin"] = contar_productos_y_urls(str(ESTADO.get("db_path") or ""))
    inicio = ESTADO.get("db_inicio") or {}
    fin = ESTADO.get("db_fin") or {}
    for clave, campo in (("productos", "productos_delta"), ("urls_visitadas", "urls_delta")):
        a, b = inicio.get(clave), fin.get(clave)
        ESTADO[campo] = max(0, b - a) if isinstance(a, int) and isinstance(b, int) else None
    try:
        guardar_json_atomico(_DIR / "estado.json", ESTADO)
    except Exception as exc:
        print(f"[TELEMETRIA] No se pudo guardar estado final: {exc}", flush=True)
    print(
        "[TELEMETRIA RESUMEN] "
        f"dominio={ESTADO.get('domain')} | status={status} | exit={exit_code} | "
        f"HTTP={CONTADORES['requests']} | 2xx={CONTADORES['http_2xx']} | "
        f"4xx={CONTADORES['http_4xx']} | 5xx={CONTADORES['http_5xx']} | "
        f"excepciones={CONTADORES['exceptions']} | HTML={CONTADORES['html_responses']} | "
        f"muestras_HTML={CONTADORES['snapshots']} | "
        f"productos_delta={ESTADO.get('productos_delta')} | urls_delta={ESTADO.get('urls_delta')}",
        flush=True,
    )
    print(
        "[TELEMETRIA COLA] " + json.dumps(ESTADO.get("cola_control", {}), ensure_ascii=False),
        flush=True,
    )


class _BoundedUniqueDeque(_DEQUE_ORIGINAL):
    """Cola de URLs acotada incluso si Gemini genera un crawler defectuoso."""

    def __init__(self, iterable=(), maxlen=None):
        solicitado = _MAX_COLA_URLS if maxlen is None else max(1, int(maxlen))
        self._limite_scraper = min(_MAX_COLA_URLS, solicitado)
        self._claves_vistas = set()
        self._duplicadas = 0
        self._descartadas = 0
        self._externas_bloqueadas = 0
        self._aceptadas = 0
        self._limite_unicas = _MAX_URLS_UNICAS_COLA
        super().__init__(maxlen=self._limite_scraper)
        _COLAS_ACOTADAS.append(self)
        self.extend(iterable)

    @staticmethod
    def _es_host_permitido(item):
        candidato = item[0] if isinstance(item, (tuple, list)) and item else item
        if not isinstance(candidato, str):
            return True
        try:
            partes = urlsplit(candidato.strip())
            host = (partes.hostname or "").lower().removeprefix("www.")
        except ValueError:
            return True
        if not partes.scheme or not host or not _HOST_SCRAPER:
            return True
        return host == _HOST_SCRAPER or host.endswith("." + _HOST_SCRAPER)

    def _puede_encolar(self, item):
        if not self._es_host_permitido(item):
            self._externas_bloqueadas += 1
            self._descartadas += 1
            _registrar_evento_cola("blocked", item, "host_externo", queue_id=id(self), pending=len(self))
            return False
        clave = self._clave(item)
        if clave in self._claves_vistas:
            self._duplicadas += 1
            _registrar_evento_cola("rejected", item, "duplicada", queue_id=id(self), pending=len(self))
            return False
        if len(self._claves_vistas) >= self._limite_unicas:
            self._descartadas += 1
            _registrar_evento_cola("rejected", item, "limite_urls_unicas", queue_id=id(self), pending=len(self))
            return False
        return True

    @staticmethod
    def _clave(item):
        candidato = item[0] if isinstance(item, (tuple, list)) and item else item
        if isinstance(candidato, str):
            valor = candidato.strip()
            try:
                partes = urlsplit(valor)
                if partes.scheme and partes.netloc:
                    return "url:" + str((partes.scheme.lower(), partes.netloc.lower(), partes.path or "/", partes.query))
            except ValueError:
                pass
            return "str:" + valor
        return repr(item)

    def append(self, item):
        if not self._puede_encolar(item):
            return
        if len(self) >= self._limite_scraper:
            self._descartadas += 1
            _registrar_evento_cola("rejected", item, "cola_llena", queue_id=id(self), pending=len(self), limit=self._limite_scraper)
            return
        self._claves_vistas.add(self._clave(item))
        super().append(item)
        self._aceptadas += 1
        _registrar_evento_cola("enqueued", item, "append", queue_id=id(self), pending=len(self), limit=self._limite_scraper)

    def appendleft(self, item):
        if not self._puede_encolar(item):
            return
        if len(self) >= self._limite_scraper:
            # appendleft representa prioridad alta: se desplaza el último elemento.
            expulsado = self[-1]
            super().pop()
            self._descartadas += 1
            _registrar_evento_cola("evicted", expulsado, "desplazada_por_appendleft", queue_id=id(self), pending=len(self), replacement=_url_cola_para_log(str(item[0] if isinstance(item, (tuple, list)) and item else item)))
        self._claves_vistas.add(self._clave(item))
        super().appendleft(item)
        self._aceptadas += 1
        _registrar_evento_cola("enqueued_priority", item, "appendleft", queue_id=id(self), pending=len(self), limit=self._limite_scraper)

    def popleft(self):
        item = super().popleft()
        _registrar_evento_cola("dequeued", item, "popleft", queue_id=id(self), pending=len(self))
        return item

    def pop(self):
        item = super().pop()
        _registrar_evento_cola("dequeued", item, "pop", queue_id=id(self), pending=len(self))
        return item

    def extend(self, iterable):
        for item in iterable:
            self.append(item)

    def extendleft(self, iterable):
        for item in iterable:
            self.appendleft(item)

    def __iadd__(self, iterable):
        self.extend(iterable)
        return self

    def clear(self):
        super().clear()
        self._claves_vistas.clear()

    def resumen_control(self):
        return {
            "pendientes": len(self),
            "limite": self._limite_scraper,
            "urls_unicas_vistas": len(self._claves_vistas),
            "limite_urls_unicas": self._limite_unicas,
            "duplicadas_bloqueadas": self._duplicadas,
            "externas_bloqueadas": self._externas_bloqueadas,
            "descartadas_por_limite": self._descartadas,
            "aceptadas": self._aceptadas,
        }


def _resumen_control_colas():
    resumenes = [cola.resumen_control() for cola in _COLAS_ACOTADAS]
    return {
        "limite_por_cola": _MAX_COLA_URLS,
        "limite_urls_unicas_por_cola": _MAX_URLS_UNICAS_COLA,
        "colas_creadas": len(resumenes),
        "pendientes_totales": sum(x["pendientes"] for x in resumenes),
        "duplicadas_bloqueadas": sum(x["duplicadas_bloqueadas"] for x in resumenes),
        "descartadas_por_limite": sum(x["descartadas_por_limite"] for x in resumenes),
        "externas_bloqueadas": sum(x["externas_bloqueadas"] for x in resumenes),
        "aceptadas": sum(x["aceptadas"] for x in resumenes),
        "eventos_detallados_escritos": _EVENTOS_COLA_ESCRITOS,
    }


def _conectar_sqlite_seguro(*args, **kwargs):
    """Abre SQLite con espera explícita y activa WAL solo si todavía no está habilitado."""
    # El timeout de conexión cubre el primer acceso; busy_timeout cubre las consultas
    # posteriores. No sobrescribir un timeout que el scraper haya especificado.
    if len(args) < 2 and "timeout" not in kwargs:
        kwargs["timeout"] = 30.0
    conn = _SQLITE_CONNECT_ORIGINAL(*args, **kwargs)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        modo_actual = conn.execute("PRAGMA journal_mode").fetchone()
        if not modo_actual or str(modo_actual[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        # No bloquear la extracción por un cambio de journal mode no disponible.
        # El sincronizador difiere las DB activas para evitar competir con el scraper.
        pass
    return conn


class _CapturadorProgreso:
    def __init__(self, destino):
        self.destino = destino
        self.buffer = ""

    def write(self, texto):
        escrito = self.destino.write(texto)
        self.buffer += str(texto)
        while "\n" in self.buffer:
            linea, self.buffer = self.buffer.split("\n", 1)
            coincidencia = re.search(
                r"Visitadas\s*:\s*(\d+).*?Guardadas\s*:\s*(\d+)",
                linea,
                re.I,
            )
            if coincidencia:
                ESTADO["progreso_scraper"] = {
                    "visitadas": int(coincidencia.group(1)),
                    "guardadas": int(coincidencia.group(2)),
                    "linea": linea[:300],
                    "actualizado_en": _ahora(),
                }
                if _DIR is not None:
                    try:
                        guardar_json_atomico(_DIR / "estado.json", ESTADO)
                    except Exception:
                        pass
        return escrito

    def flush(self):
        return self.destino.flush()

    def fileno(self):
        return self.destino.fileno()

    def isatty(self):
        return self.destino.isatty()

    @property
    def encoding(self):
        return getattr(self.destino, "encoding", "utf-8")


def main() -> int:
    global _LOCK, _RUTA_EVENTOS, _RUTA_EVENTOS_COLA, _EVENTOS_COLA_ESCRITOS, _DIR
    if len(sys.argv) < 2:
        print("[TELEMETRIA] Uso: scraper_runner.py RUTA_SCRAPER [ARGS...]", flush=True)
        return 64

    script = os.path.abspath(sys.argv[1])
    args_scraper = sys.argv[2:]
    dominio = os.environ.get("SCRAPER_DOMAIN", "")
    attempt_id = os.environ.get("SCRAPER_ATTEMPT_ID", "sin-intento")
    directorio = os.environ.get("SCRAPER_TELEMETRY_DIR", "")
    db_path = os.environ.get("SCRAPER_DB_PATH", "")
    _DIR = Path(directorio) if directorio else Path.cwd() / "telemetria_scraper"
    _DIR.mkdir(parents=True, exist_ok=True)
    _LOCK = __import__("threading").Lock()
    _RUTA_EVENTOS = _DIR / "requests.jsonl"
    _RUTA_EVENTOS_COLA = _DIR / "queue_events.jsonl"
    _EVENTOS_COLA_ESCRITOS = 0
    CONTADORES.update({k: 0 for k in CONTADORES})

    ESTADO.update({
        "version": 1,
        "domain": dominio,
        "script": os.path.basename(script),
        "run_id": os.environ.get("SCRAPER_RUN_ID", "local"),
        "attempt_id": attempt_id,
        "started_at": _ahora(),
        "status": "running",
        "db_path": db_path,
        "db_inicio": contar_productos_y_urls(db_path),
        "http": dict(CONTADORES),
        "snapshots": [],
        "queue_events_file": "queue_events.jsonl",
        "requests_events_file": "requests.jsonl",
    })
    guardar_json_atomico(_DIR / "estado.json", ESTADO)
    print(
        f"[SCRAPER_START] dominio={dominio} intento={attempt_id} script={os.path.basename(script)} "
        f"db={db_path} db_inicio={ESTADO['db_inicio']}",
        flush=True,
    )
    print(
        f"[SCRAPER_LIMITS] queue_pending={_MAX_COLA_URLS} queue_unique={_MAX_URLS_UNICAS_COLA} "
        f"queue_event_cap=10000 request_event_cap={_MAX_EVENTOS}",
        flush=True,
    )
    _instalar_interceptor_requests()

    exit_code = 0
    status = "completed"
    error = ""

    def manejar_sigterm(_signum, _frame):
        raise SystemExit(143)

    try:
        signal.signal(signal.SIGTERM, manejar_sigterm)
    except Exception:
        pass

    sys.argv = [script] + args_scraper
    stdout_original = sys.stdout
    sys.stdout = _CapturadorProgreso(stdout_original)
    try:
        # Los scrapers generados importan deque desde collections. Se sustituye
        # solo durante su ejecución para imponer un límite real y deduplicación,
        # sin depender de que Gemini obedezca el prompt.
        _COLAS_ACOTADAS.clear()
        import bs4  # precarga dependencias antes de los parches temporales
        collections.deque = _BoundedUniqueDeque
        sqlite3.connect = _conectar_sqlite_seguro
        try:
            runpy.run_path(script, run_name="__main__")
        finally:
            collections.deque = _DEQUE_ORIGINAL
            sqlite3.connect = _SQLITE_CONNECT_ORIGINAL
    except SystemExit as exc:
        valor = exc.code
        exit_code = int(valor) if isinstance(valor, int) else (0 if valor is None else 1)
        if exit_code == 143:
            status = "interrupted"
            error = "Proceso detenido mediante SIGTERM (pausa, reparación o cierre del supervisor)."
        else:
            status = "completed" if exit_code == 0 else "failed"
    except BaseException as exc:
        exit_code = 1
        status = "failed"
        error = f"{type(exc).__name__}: {str(exc)}"
        traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stdout = stdout_original
        collections.deque = _DEQUE_ORIGINAL
        sqlite3.connect = _SQLITE_CONNECT_ORIGINAL
        _finalizar(exit_code, status, error)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

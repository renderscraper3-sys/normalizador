from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from typing import Dict

from config import MAX_PROCESOS_SIMULTANEOS, OUT_DIR, PROGRESO_FILE, REPORTE_FILE
from core.memoria_evolutiva import cargar_progreso, guardar_progreso
from core.mercados import cargar_mapa_mercados, clasificar_dominio
from core.scraper_telemetria import (
    directorio_intento,
    obtener_run_id,
    reiniciar_historial_urls_para_corrida,
)

_LOCK_PROC = threading.Lock()
_PROCESOS_HIJOS: Dict[str, subprocess.Popen] = {}

_CIERRE_EN_CURSO = threading.Event()


def activar_modo_cierre() -> None:
    """Bloquea nuevos lanzamientos/rotaciones durante el cierre de la corrida."""
    _CIERRE_EN_CURSO.set()


def cierre_en_curso() -> bool:
    return _CIERRE_EN_CURSO.is_set()
PIDS_FILE = os.path.join(OUT_DIR, ".pids_activos.json")


def quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d


def slug_dominio(dominio: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", quitar_www(dominio)).strip("_")


def _pid_vivo(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        if os.path.exists(f"/proc/{pid}/stat"):
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="ignore") as f:
                    estado = f.read().split(")")[1].strip().split()[0]
                return estado != "Z"
            except Exception:
                pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _leer_pids_disco() -> Dict[str, int]:
    if not os.path.exists(PIDS_FILE):
        return {}
    try:
        with open(PIDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {quitar_www(k): int(v) for k, v in data.items() if int(v) > 0}
    except Exception:
        pass
    return {}


def _guardar_pids_disco(mapa: Dict[str, int]) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = PIDS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(mapa, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PIDS_FILE)
    except Exception:
        pass


def construir_mapa_slug_a_dominio() -> Dict[str, str]:
    mapa: Dict[str, str] = {}
    for archivo in (PROGRESO_FILE, REPORTE_FILE, "urls_con_ean_verificado.json"):
        if not os.path.exists(archivo):
            continue
        try:
            with open(archivo, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for dom in (
                    data.get("scrapers_validados", [])
                    + data.get("completados", [])
                    + data.get("cola_ejecucion", [])
                ):
                    d_clean = quitar_www(dom)
                    if d_clean:
                        mapa[slug_dominio(d_clean)] = d_clean
                for t in data.get("tiendas_agrupadas", []):
                    d_clean = quitar_www(t.get("dominio", ""))
                    if d_clean:
                        mapa[slug_dominio(d_clean)] = d_clean
        except Exception:
            continue
    return mapa


def obtener_scrapers_activos() -> Dict[str, int]:
    """Devuelve {dominio: pid} combinando hijos locales y el registro compartido en disco."""
    activos: Dict[str, int] = {}
    with _LOCK_PROC:
        registrados = _leer_pids_disco()
        for dom, proc in list(_PROCESOS_HIJOS.items()):
            if proc.poll() is None:
                registrados[quitar_www(dom)] = int(proc.pid)
            else:
                _PROCESOS_HIJOS.pop(dom, None)

        cambio = False
        for dom, pid in list(registrados.items()):
            if _pid_vivo(pid):
                activos[dom] = pid
            else:
                cambio = True

        if cambio or len(activos) != len(registrados):
            _guardar_pids_disco(activos)
    return activos


def _terminar_grupo_pid(pid: int) -> None:
    if pid <= 0:
        return
    if os.name != "nt" and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
            time.sleep(0.4)
            if _pid_vivo(pid):
                os.killpg(pgid, signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.4)
        if _pid_vivo(pid):
            os.kill(pid, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
    except Exception:
        pass


def detener_scraper_dominio(dominio: str) -> None:
    dom_clean = quitar_www(dominio)
    with _LOCK_PROC:
        proc = _PROCESOS_HIJOS.pop(dom_clean, None)
        registrados = _leer_pids_disco()
        pid_disco = registrados.pop(dom_clean, 0)
        _guardar_pids_disco(registrados)

    pid_objetivo = int(proc.pid) if proc is not None else pid_disco
    _terminar_grupo_pid(pid_objetivo)
    if proc is not None:
        try:
            proc.wait(timeout=2)
        except Exception:
            pass


def detener_todos_los_scrapers() -> int:
    activos = list(obtener_scrapers_activos().keys())
    for dom in activos:
        detener_scraper_dominio(dom)
    return len(activos)


def lanzar_scraper_dominio(dominio: str, respetar_tope: bool = True) -> bool:
    dom_clean = quitar_www(dominio)
    if cierre_en_curso():
        return False
    clasificacion = clasificar_dominio(dom_clean, cargar_mapa_mercados(remoto=True))
    if clasificacion["mercado"] != "AR":
        print(
            f"[CUARENTENA MERCADO] No se lanza {dom_clean}: "
            f"{clasificacion['mercado']} / {clasificacion['estado']}.",
            flush=True,
        )
        return False
    activos = obtener_scrapers_activos()
    if dom_clean in activos:
        return True

    if respetar_tope and len(activos) >= MAX_PROCESOS_SIMULTANEOS:
        prog = cargar_progreso()
        cola = prog.setdefault("cola_ejecucion", [])
        if dom_clean not in {quitar_www(d) for d in cola}:
            cola.append(dom_clean)
            guardar_progreso(prog, sync_nube=False)
        return False

    slug = slug_dominio(dom_clean)
    out_abs = os.path.abspath(OUT_DIR)
    os.makedirs(out_abs, exist_ok=True)
    ruta_py = os.path.join(out_abs, f"scraper_{slug}.py")
    final_db = os.path.join(out_abs, f"datos_{slug}.db")
    log_file = os.path.join(out_abs, f"log_{slug}.txt")

    if not os.path.exists(ruta_py):
        return False

    env_sub = os.environ.copy()
    env_sub["PYTHONIOENCODING"] = "utf-8"
    run_id = obtener_run_id()
    attempt_id = uuid.uuid4().hex[:12]
    telemetria_dir = directorio_intento(dom_clean, attempt_id, base_dir=out_abs, run_id=run_id)
    telemetria_dir.mkdir(parents=True, exist_ok=True)
    env_sub["SCRAPER_DOMAIN"] = dom_clean
    env_sub["SCRAPER_ATTEMPT_ID"] = attempt_id
    env_sub["SCRAPER_RUN_ID"] = run_id
    env_sub["SCRAPER_OUT_DIR"] = out_abs
    env_sub["SCRAPER_DB_PATH"] = final_db
    env_sub["SCRAPER_TELEMETRY_DIR"] = str(telemetria_dir)

    with _LOCK_PROC:
        if cierre_en_curso():
            return False
        registrados = {d: p for d, p in _leer_pids_disco().items() if _pid_vivo(p)}
        if dom_clean in registrados:
            return True
        if respetar_tope and len(registrados) >= MAX_PROCESOS_SIMULTANEOS:
            return False

        try:
            urls_reiniciadas = reiniciar_historial_urls_para_corrida(final_db)
        except Exception as exc:
            urls_reiniciadas = -1
            print(
                f"[SCRAPER NUEVA CORRIDA] {dom_clean}: no se pudo limpiar urls_visitadas "
                f"({type(exc).__name__}: {str(exc)[:180]}). Se lanza igualmente; productos preservados.",
                flush=True,
            )
        if urls_reiniciadas > 0:
            print(
                f"[SCRAPER NUEVA CORRIDA] {dom_clean}: se reabren {urls_reiniciadas} URLs visitadas "
                "para volver a extraer y actualizar el catálogo; productos preservados.",
                flush=True,
            )
        else:
            print(
                f"[SCRAPER NUEVA CORRIDA] {dom_clean}: historial de URLs preservado; "
                "solo se rastrearán URLs nuevas. Recaptura integral opt-in con SCRAPER_REVISITAR_URLS=1.",
                flush=True,
            )
        f_log = open(log_file, "a", encoding="utf-8")
        try:
            runner_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scraper_runner.py")
            comando = (
                [sys.executable, "-u", runner_py, ruta_py, "--db", final_db]
                if os.path.isfile(runner_py)
                else [sys.executable, "-u", ruta_py, "--db", final_db]
            )
            # Registro explícito del comando y del contexto del subproceso.
            # Nunca se vuelca el entorno completo: podría contener secretos.
            cmd_event = {
                "event": "SCRAPER_PROCESS_START",
                "timestamp_epoch": time.time(),
                "domain": dom_clean,
                "pid_parent": os.getpid(),
                "attempt_id": attempt_id,
                "run_id": run_id,
                "command": comando,
                "cwd": out_abs,
                "scraper_file": ruta_py,
                "database": final_db,
                "log_file": log_file,
                "telemetry_dir": str(telemetria_dir),
                "max_processes": MAX_PROCESOS_SIMULTANEOS,
                "revisit_urls_opt_in": os.getenv("SCRAPER_REVISITAR_URLS", "0") == "1",
            }
            f_log.write("[SCRAPER CMD] " + json.dumps(cmd_event, ensure_ascii=False) + "\\n")
            f_log.flush()
            print("[SCRAPER CMD] " + json.dumps(cmd_event, ensure_ascii=False), flush=True)
            proc = subprocess.Popen(
                comando,
                cwd=out_abs,
                stdin=subprocess.DEVNULL,
                stdout=f_log,
                stderr=subprocess.STDOUT,
                env=env_sub,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            f_log.close()

        _PROCESOS_HIJOS[dom_clean] = proc
        registrados[dom_clean] = int(proc.pid)
        print(
            f"[SCRAPER LAUNCH] {dom_clean} | pid={proc.pid} | intento={attempt_id} | "
            f"telemetria={telemetria_dir}",
            flush=True,
        )
        _guardar_pids_disco(registrados)
        time.sleep(0.3)
        return True


def _registrar_cuarentena_mercado(
    progreso: dict,
    dominio: str,
    clasificacion: dict,
) -> None:
    dominio = quitar_www(dominio)
    mercado = str(clasificacion.get("mercado") or "UNKNOWN")
    clave = "cola_internacional" if mercado != "UNKNOWN" else "cola_revision_mercado"
    otra_clave = "cola_revision_mercado" if mercado != "UNKNOWN" else "cola_internacional"
    otra_lista = progreso.setdefault(otra_clave, [])
    progreso[otra_clave] = [d for d in otra_lista if quitar_www(str(d)) != dominio]
    lista = progreso.setdefault(clave, [])
    if dominio and dominio not in lista:
        lista.append(dominio)
    progreso.setdefault("mercados_tiendas", {})[dominio] = {
        "mercado": mercado,
        "estado": clasificacion.get("estado", "REVISION"),
        "confianza": clasificacion.get("confianza", 0.0),
        "fuente": clasificacion.get("fuente", "sin_evidencia"),
        "evidencias": list(clasificacion.get("evidencias") or []),
    }


def encolar_scrapers_validados_pendientes() -> Dict[str, int]:
    """
    Recupera el trabajo de scraping en cada ejecución programada.

    scrapers_validados significa que el código superó la prueba inicial; no
    significa que el catálogo ya se haya rastreado. Por eso esos scrapers deben
    volver a entrar en cola en cada corrida, salvo que estén activos, ya
    encolados, explícitamente saltados/descartados o fuera del mercado AR.
    """
    progreso = cargar_progreso()
    cola_actual = [
        quitar_www(str(dominio))
        for dominio in progreso.get("cola_ejecucion", [])
        if quitar_www(str(dominio))
    ]
    cola_normalizada = set(cola_actual)
    activos = set(obtener_scrapers_activos())
    cuarentena = progreso.get("scrapers_cuarentena") or {}
    dominios_cuarentena = {
        quitar_www(str(dominio))
        for dominio in cuarentena.keys()
        if quitar_www(str(dominio))
    } if isinstance(cuarentena, dict) else set()
    omitidos = {
        quitar_www(str(dominio))
        for clave in ("saltados", "descartados_triaje")
        for dominio in progreso.get(clave, [])
        if quitar_www(str(dominio))
    }
    mapa_mercados = cargar_mapa_mercados(remoto=True)
    cambio_progreso = False

    resultado = {
        "validados": 0,
        "encolados": 0,
        "ya_en_cola": 0,
        "ya_activos": 0,
        "sin_archivo": 0,
        "fuera_mercado": 0,
        "omitidos": 0,
        "en_cuarentena": 0,
    }

    for dominio_original in progreso.get("scrapers_validados", []):
        dominio = quitar_www(str(dominio_original))
        if not dominio:
            continue
        resultado["validados"] += 1

        if dominio in dominios_cuarentena:
            resultado["en_cuarentena"] += 1
            continue
        if dominio in omitidos:
            resultado["omitidos"] += 1
            continue
        if dominio in activos:
            resultado["ya_activos"] += 1
            continue
        if dominio in cola_normalizada:
            resultado["ya_en_cola"] += 1
            continue

        ruta_scraper = os.path.join(
            os.path.abspath(OUT_DIR),
            f"scraper_{slug_dominio(dominio)}.py",
        )
        if not os.path.isfile(ruta_scraper):
            resultado["sin_archivo"] += 1
            continue

        clasificacion = clasificar_dominio(dominio, mapa_mercados)
        if clasificacion.get("mercado") != "AR":
            _registrar_cuarentena_mercado(progreso, dominio, clasificacion)
            cambio_progreso = True
            resultado["fuera_mercado"] += 1
            continue

        cola_actual.append(dominio)
        cola_normalizada.add(dominio)
        resultado["encolados"] += 1

    if resultado["encolados"] or cambio_progreso or cola_actual != progreso.get("cola_ejecucion", []):
        progreso["cola_ejecucion"] = cola_actual
        guardar_progreso(progreso, sync_nube=False)

    return resultado


def gestionar_cola_slots() -> Dict[str, int]:
    mapa = cargar_mapa_mercados(remoto=True)
    activos = obtener_scrapers_activos()
    if cierre_en_curso():
        return activos

    progreso = cargar_progreso()
    cambio = False

    # Corta scrapers no argentinos que hubieran quedado activos de ejecuciones anteriores.
    for dominio in list(activos):
        clasificacion = clasificar_dominio(dominio, mapa)
        if clasificacion["mercado"] != "AR":
            print(
                f"[CUARENTENA MERCADO] Deteniendo {dominio}: "
                f"{clasificacion['mercado']} / {clasificacion['estado']}.",
                flush=True,
            )
            _registrar_cuarentena_mercado(progreso, dominio, clasificacion)
            detener_scraper_dominio(dominio)
            cambio = True

    activos = obtener_scrapers_activos()
    cola = progreso.get("cola_ejecucion", [])
    pendientes: list[str] = []

    for dominio in cola:
        dominio_limpio = quitar_www(dominio)
        clasificacion = clasificar_dominio(dominio_limpio, mapa)
        if clasificacion["mercado"] != "AR":
            _registrar_cuarentena_mercado(progreso, dominio_limpio, clasificacion)
            cambio = True
            continue

        if dominio_limpio in activos:
            cambio = True
            continue

        if len(activos) < MAX_PROCESOS_SIMULTANEOS:
            if lanzar_scraper_dominio(dominio_limpio, respetar_tope=True):
                activos = obtener_scrapers_activos()
                cambio = True
            else:
                activos = obtener_scrapers_activos()
                if dominio_limpio not in activos:
                    pendientes.append(dominio_limpio)
                cambio = True
        else:
            pendientes.append(dominio_limpio)

    if cambio or pendientes != cola:
        progreso["cola_ejecucion"] = pendientes
        guardar_progreso(progreso, sync_nube=False)

    return activos


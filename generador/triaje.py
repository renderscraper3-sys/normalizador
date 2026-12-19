from __future__ import annotations

import copy
import json
import os
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

from config import REPORTE_FILE, VTEX_ARCHIVE_FILE
from core.memoria_evolutiva import cargar_progreso, guardar_progreso
from core.procesos import quitar_www
from core.supabase_sync import cargar_estado_cloud, guardar_estado_cloud
from core.mercados import (
    cargar_mapa_mercados,
    clasificar_dominio,
    registrar_clasificacion_verificada,
    guardar_mapa_mercados,
)

RUBROS_ALTO_VALOR = (
    "super", "almacen", "farmacia", "perfumeria", "ferreteria", "mayorista",
    "bebida", "mercado", "corralon", "dietetica", "pet", "mascota", "limpieza",
    "bazar", "kiosco", "vinoteca", "distribuidora", "hogar", "electro",
)

DOMINIOS_BLOQUEADOS_TRIAJE = (
    "blog.", "foro.", "noticias.", ".gob.", ".edu.", "mercadolibre.", "amazon.",
    "ebay.", "walmart.", "target.", "costco.", "pricesmart.", "sneakerdistrict.",
    "brickowl.", "stockx.", "goat.", "farfetch.", "ssense.", "asos.", "zalando.",
)

TLDS_EXTRANJEROS_EXCLUIR = (
    ".mx", ".cl", ".co", ".pe", ".uy", ".br", ".es", ".uk", ".de", ".fr",
    ".it", ".nl", ".se", ".ca", ".au", ".jp", ".cn", ".in", ".eu",
)


def cargar_datos_entrada() -> Dict[str, Any]:
    candidatos = [
        "urls_con_ean_verificado.json",
        os.path.join("..", "GEMINI DETECTOR VTEX", "urls_con_ean_verificado.json"),
    ]
    for ruta in candidatos:
        if os.path.exists(ruta):
            with open(ruta, "r", encoding="utf-8") as f:
                return json.load(f)

    remoto = cargar_estado_cloud("urls_con_ean_verificado")
    if remoto:
        with open("urls_con_ean_verificado.json", "w", encoding="utf-8") as f:
            json.dump(remoto, f, ensure_ascii=False)
        return remoto

    raise FileNotFoundError("No se encontró 'urls_con_ean_verificado.json' ni local ni en Supabase.")


def _guardar_json_atomico(ruta: str, payload: Dict[str, Any]) -> None:
    carpeta = os.path.dirname(os.path.abspath(ruta))
    os.makedirs(carpeta, exist_ok=True)
    temporal = ruta + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporal, ruta)


def normalizar_tiendas_entrada(
    data: Dict[str, Any],
    mapa_mercados: Dict[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    """
    Consolida tiendas conservando mercado, evidencias y URLs históricas.
    La función no borra ni descarta tiendas internacionales/desconocidas.
    """
    agrupadas: Dict[str, Dict[str, Any]] = {}
    vtex_tiendas: List[Dict[str, Any]] = []
    vtex_registros: List[Dict[str, Any]] = []
    mapa = mapa_mercados or cargar_mapa_mercados(remoto=True)

    def es_vtex(item: Dict[str, Any]) -> bool:
        return str(item.get("plataforma", "")).strip().upper() == "VTEX"

    def clasificar(dom: str, fuente: Dict[str, Any]) -> Dict[str, Any]:
        estado = str(fuente.get("estado_mercado") or "").upper()
        fuente_clasif = str(fuente.get("fuente_mercado") or "")
        hint = ""
        if estado in {"AR_ACTIVO", "INTERNACIONAL"} and fuente_clasif in {
            "evidencia_html", "tld", "manual", "registro_verificado"
        }:
            hint = str(fuente.get("mercado") or "")
        return clasificar_dominio(dom, mapa, mercado_hint=hint)

    def obtener_bucket(dom: str, fuente: Dict[str, Any]) -> Dict[str, Any]:
        dom = quitar_www(dom)
        clasif = clasificar(dom, fuente)
        bucket = agrupadas.setdefault(dom, {
            "dominio": dom,
            "plataforma": fuente.get("plataforma", "Desconocida"),
            "urls_muestra": [],
            "mercado": clasif["mercado"],
            "estado_mercado": clasif["estado"],
            "confianza_mercado": clasif["confianza"],
            "fuente_mercado": clasif["fuente"],
            "evidencias_mercado": list(clasif["evidencias"]),
        })
        if clasif["mercado"] != "UNKNOWN" and (
            bucket.get("mercado") == "UNKNOWN"
            or float(clasif["confianza"]) >= float(bucket.get("confianza_mercado", 0.0))
        ):
            bucket.update({
                "mercado": clasif["mercado"],
                "estado_mercado": clasif["estado"],
                "confianza_mercado": clasif["confianza"],
                "fuente_mercado": clasif["fuente"],
                "evidencias_mercado": list(clasif["evidencias"]),
            })
        if fuente.get("plataforma"):
            bucket["plataforma"] = fuente["plataforma"]
        return bucket

    for tienda in data.get("tiendas_agrupadas", []):
        if not isinstance(tienda, dict):
            continue
        if es_vtex(tienda):
            vtex_tiendas.append(copy.deepcopy(tienda))
            continue
        dominio = quitar_www(str(tienda.get("dominio") or ""))
        if not dominio:
            continue
        bucket = obtener_bucket(dominio, tienda)
        urls_existentes = {m.get("url") for m in bucket["urls_muestra"]}
        for muestra in tienda.get("urls_muestra", []):
            if isinstance(muestra, dict) and muestra.get("url") and muestra["url"] not in urls_existentes:
                bucket["urls_muestra"].append(copy.deepcopy(muestra))
                urls_existentes.add(muestra["url"])

    # Acepta tanto formatos históricos como el formato acumulativo actual del extractor.
    for clave in ("urls", "resultados", "items", "todas_las_urls_verificadas"):
        if not isinstance(data.get(clave), list):
            continue
        for item in data[clave]:
            if not isinstance(item, dict):
                continue
            if es_vtex(item):
                vtex_registros.append({"origen": clave, "registro": copy.deepcopy(item)})
                continue
            url = str(item.get("url") or "").strip()
            ean = str(item.get("ean") or item.get("ean_buscado") or "").strip()
            if not url or not ean:
                continue
            dominio = quitar_www(urlparse(url).netloc)
            if not dominio:
                continue
            bucket = obtener_bucket(dominio, item)
            if url not in {m.get("url") for m in bucket["urls_muestra"]}:
                bucket["urls_muestra"].append({
                    "url": url,
                    "ean": ean,
                    "producto": item.get("producto", item.get("nombre", item.get("producto_referencia", ""))),
                    "rubro": item.get("rubro", ""),
                    "ubicacion_ean": item.get("ubicacion_ean", []),
                    "mercado": item.get("mercado", bucket.get("mercado", "UNKNOWN")),
                })

    mapa_actualizado = mapa
    for tienda in agrupadas.values():
        mapa_actualizado = registrar_clasificacion_verificada(mapa_actualizado, {
            "dominio": tienda["dominio"],
            "mercado": tienda.get("mercado"),
            "confianza": tienda.get("confianza_mercado", 0.0),
            "fuente": tienda.get("fuente_mercado", "registro_verificado"),
            "evidencias": tienda.get("evidencias_mercado", []),
        })
    if mapa_actualizado != mapa:
        guardar_mapa_mercados(mapa_actualizado, sincronizar_cloud=True)

    archivo_vtex = {
        "schema_version": 1,
        "uso": "solo_analisis_usuario",
        "usable_en_scraping": False,
        "advertencia": "Archivo de consulta. No cargar como entrada del pipeline NO-VTEX.",
        "tiendas_agrupadas": vtex_tiendas,
        "registros": vtex_registros,
        "total_tiendas": len(vtex_tiendas),
        "total_registros": len(vtex_registros),
    }
    _guardar_json_atomico(VTEX_ARCHIVE_FILE, archivo_vtex)
    guardar_estado_cloud("urls_vtex_analisis", archivo_vtex)
    if vtex_tiendas or vtex_registros:
        print(
            f"[VTEX ARCHIVO] Conservadas {len(vtex_tiendas)} tiendas y {len(vtex_registros)} registros "
            f"en {VTEX_ARCHIVE_FILE}; excluidos del scraping.",
            flush=True,
        )

    return list(agrupadas.values())



def calcular_score_conveniencia(tienda: Dict[str, Any], memoria: Dict[str, Any]) -> Tuple[int, str]:
    dom = tienda["dominio"].lower()
    plat = str(tienda.get("plataforma") or "Desconocida").strip()
    muestras = tienda.get("urls_muestra") or []
    score = 0
    razones: List[str] = []

    estado = str(tienda.get("estado_mercado") or "").upper()
    fuente_clasif = str(tienda.get("fuente_mercado") or "")
    hint = str(tienda.get("mercado") or "") if (
        estado in {"AR_ACTIVO", "INTERNACIONAL"}
        and fuente_clasif in {"evidencia_html", "tld", "manual", "registro_verificado"}
    ) else ""
    clasif = clasificar_dominio(dom, cargar_mapa_mercados(remoto=True), mercado_hint=hint)
    if any(bad in dom for bad in DOMINIOS_BLOQUEADOS_TRIAJE):
        return -100, "dominio bloqueado"
    if clasif["mercado"] != "AR":
        return -100, f"mercado {clasif['mercado']} ({clasif['estado']})"

    es_ar = True
    score += 20
    razones.append(f"mercado AR ({clasif['fuente']})")

    n_muestras = len(muestras)
    score += min(45, n_muestras * 9)
    razones.append(f"{n_muestras} muestras EAN")

    exitos_plat = int(memoria.get("plataformas", {}).get(plat, {}).get("exitos", 0))
    if exitos_plat > 0:
        score += min(35, 15 + exitos_plat * 3)
        razones.append(f"{plat} ({exitos_plat} éxitos)")
    elif plat in ("WooCommerce", "PrestaShop", "Tienda Nube", "Magento", "Shopify"):
        score += 20
        razones.append(plat)

    texto_rubro = " ".join(
        [dom] + [f"{m.get('rubro', '')} {m.get('producto', '')}" for m in muestras[:4]]
    ).lower()
    if any(r in texto_rubro for r in RUBROS_ALTO_VALOR):
        score += 25
        razones.append("rubro prioritario")
    elif not es_ar:
        # Si es .com sin rubro local reconocible, se descarta para no meter tiendas extranjeras
        return -50, ".com sin rubro local"

    return score, ", ".join(razones)



def ordenar_pendientes_por_fallos(
    evaluadas: List[Tuple[int, str, Dict[str, Any]]],
    fallos_generacion: Dict[str, Any] | None = None,
) -> List[Tuple[int, str, Dict[str, Any]]]:
    """Prioriza tiendas nunca intentadas y difiere las que fallaron recientemente.

    No descarta ni pone en cuarentena una tienda: evita que un dominio con
    validaciones lentas monopolice el primer lugar de cada workflow cloud.
    Entre tiendas ya fallidas, atiende primero la que menos intentos acumula.
    """
    fallos = fallos_generacion if isinstance(fallos_generacion, dict) else {}

    def clave(item: Tuple[int, str, Dict[str, Any]]) -> tuple:
        score, _motivo, tienda = item
        dominio = quitar_www(str(tienda.get("dominio") or ""))
        registro = fallos.get(dominio, {})
        intentos = int(registro.get("intentos", 0) or 0) if isinstance(registro, dict) else 0
        retry_after = float(registro.get("reintento_despues_epoch", 0) or 0) if isinstance(registro, dict) else 0.0
        en_espera_http = retry_after > time.time()
        return (en_espera_http, intentos > 0, intentos, -int(score), dominio)

    return sorted(evaluadas, key=clave)


def obtener_pendientes_ordenadas(
    todas_tiendas: List[Dict[str, Any]],
    memoria: Dict[str, Any],
) -> List[Tuple[int, str, Dict[str, Any]]]:
    progreso = cargar_progreso()
    ya_procesadas = (
        set(progreso.get("scrapers_validados", []))
        | set(progreso.get("completados", []))
        | set(progreso.get("descartados_triaje", []))
        | set((progreso.get("scrapers_cuarentena") or {}).keys())
    )
    cola_internacional = progreso.setdefault("cola_internacional", [])
    cola_revision = progreso.setdefault("cola_revision_mercado", [])
    clasificaciones = progreso.setdefault("mercados_tiendas", {})
    evaluadas: List[Tuple[int, str, Dict[str, Any]]] = []
    cambio_prog = False
    conteo_mercados = {"AR": 0, "INTERNACIONAL": 0, "UNKNOWN": 0}
    mapa = cargar_mapa_mercados(remoto=True)

    def agregar_unico(lista: List[str], dominio: str) -> None:
        if dominio not in lista:
            lista.append(dominio)

    def quitar_de_lista(lista: List[str], dominio: str) -> List[str]:
        return [d for d in lista if quitar_www(str(d)) != dominio]

    for tienda in todas_tiendas:
        dominio = quitar_www(tienda["dominio"])
        estado = str(tienda.get("estado_mercado") or "").upper()
        fuente_clasif = str(tienda.get("fuente_mercado") or "")
        hint = str(tienda.get("mercado") or "") if (
            estado in {"AR_ACTIVO", "INTERNACIONAL"}
            and fuente_clasif in {"evidencia_html", "tld", "manual", "registro_verificado"}
        ) else ""
        clasif = clasificar_dominio(dominio, mapa, mercado_hint=hint)
        tienda.update({
            "mercado": clasif["mercado"],
            "estado_mercado": clasif["estado"],
            "confianza_mercado": clasif["confianza"],
            "fuente_mercado": clasif["fuente"],
            "evidencias_mercado": clasif["evidencias"],
        })
        clasificaciones[dominio] = {
            "mercado": clasif["mercado"],
            "estado": clasif["estado"],
            "confianza": clasif["confianza"],
            "fuente": clasif["fuente"],
            "evidencias": clasif["evidencias"],
        }
        conteo_mercados[clasif["mercado"] if clasif["mercado"] in {"AR", "UNKNOWN"} else "INTERNACIONAL"] += 1

        if clasif["mercado"] != "AR":
            if clasif["mercado"] == "UNKNOWN":
                cola_internacional[:] = quitar_de_lista(cola_internacional, dominio)
                agregar_unico(cola_revision, dominio)
            else:
                cola_revision[:] = quitar_de_lista(cola_revision, dominio)
                agregar_unico(cola_internacional, dominio)
            nueva_cola = quitar_de_lista(progreso.setdefault("cola_ejecucion", []), dominio)
            if nueva_cola != progreso["cola_ejecucion"]:
                progreso["cola_ejecucion"] = nueva_cola
            cambio_prog = True
            continue

        cola_internacional[:] = quitar_de_lista(cola_internacional, dominio)
        cola_revision[:] = quitar_de_lista(cola_revision, dominio)
        if dominio in ya_procesadas:
            continue
        sc, motivo = calcular_score_conveniencia(tienda, memoria)
        if sc < 0:
            agregar_unico(progreso.setdefault("descartados_triaje", []), dominio)
            cambio_prog = True
            continue
        evaluadas.append((sc, motivo, tienda))

    if cambio_prog:
        guardar_progreso(progreso, sync_nube=True)

    print(
        "[MERCADOS] Clasificación de tiendas: "
        f"AR={conteo_mercados['AR']} | "
        f"Internacionales={conteo_mercados['INTERNACIONAL']} | "
        f"Revisión={conteo_mercados['UNKNOWN']} | "
        f"Total={sum(conteo_mercados.values())}.",
        flush=True,
    )

    fallos_generacion = progreso.get("generacion_fallida", {})
    evaluadas = ordenar_pendientes_por_fallos(evaluadas, fallos_generacion)
    con_fallos = sum(
        1 for _score, _motivo, tienda in evaluadas
        if quitar_www(str(tienda.get("dominio") or "")) in fallos_generacion
    )
    print(
        f"[TRIAJE GENERACIÓN] elegibles={len(evaluadas)} | "
        f"con_intentos_previos={con_fallos} | "
        f"sin_intentos={len(evaluadas) - con_fallos}. "
        "Se priorizan dominios sin fallos previos para evitar monopolio de la cola.",
        flush=True,
    )
    return evaluadas



def cargar_reporte() -> List[Dict[str, Any]]:
    if os.path.exists(REPORTE_FILE):
        try:
            with open(REPORTE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def guardar_reporte(reporte: List[Dict[str, Any]]) -> None:
    with open(REPORTE_FILE, "w", encoding="utf-8") as f:
        json.dump(reporte, f, ensure_ascii=False, indent=2)

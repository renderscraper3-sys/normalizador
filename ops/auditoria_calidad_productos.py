#!/usr/bin/env python3
"""Auditoría histórica de calidad de productos en Supabase. Solo lectura y agregada."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from supabase import create_client

from config import SUPABASE_KEY, SUPABASE_TABLA_PRODUCTOS, SUPABASE_URL
from core.mercados import normalizar_dominio
from core.validacion_producto import validar_producto_catalogo


def auditar_calidad_catalogo(
    cliente: Any,
    tabla: str = SUPABASE_TABLA_PRODUCTOS,
    page_size: int = 1000,
) -> Dict[str, Any]:
    """Revisa todo el catálogo por páginas; nunca escribe ni devuelve filas individuales."""
    if page_size < 1 or page_size > 1000:
        raise ValueError("page_size debe estar entre 1 y 1000")

    total = 0
    rechazadas = 0
    motivos_globales = Counter()
    motivos_por_dominio: Dict[str, Counter] = defaultdict(Counter)
    rechazadas_por_dominio = Counter()
    pares_categoria = Counter()
    pares_categoria_rechazados = Counter()
    offset = 0

    while True:
        respuesta = (
            cliente.table(tabla)
            .select("ean,nombre,marca,cat1,cat2,precio,tienda,url")
            .order("ean", desc=False)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        pagina = respuesta.data or []
        if not pagina:
            break

        for fila in pagina:
            total += 1
            tienda = str(fila.get("tienda") or "")
            url = str(fila.get("url") or "")
            dominio = normalizar_dominio(url) or normalizar_dominio(tienda)
            etiqueta_dominio = dominio or "DOMINIO_DESCONOCIDO"

            cat1 = str(fila.get("cat1") or "").strip()
            cat2 = str(fila.get("cat2") or "").strip()
            if cat1 or cat2:
                pares_categoria[(cat1 or "(vacía)", cat2 or "(vacía)")] += 1

            ok, motivos = validar_producto_catalogo(
                fila,
                tienda_origen=tienda,
                dominio_origen=dominio,
            )
            if ok:
                continue

            rechazadas += 1
            motivos_globales.update(motivos)
            rechazadas_por_dominio[etiqueta_dominio] += 1
            motivos_por_dominio[etiqueta_dominio].update(motivos)
            if cat1 or cat2:
                pares_categoria_rechazados[
                    (cat1 or "(vacía)", cat2 or "(vacía)")
                ] += 1

        offset += len(pagina)
        if len(pagina) < page_size:
            break

    pct = round((rechazadas / total * 100.0), 2) if total else 0.0
    dominios = [
        {
            "dominio": dominio,
            "filas_rechazadas": cantidad,
            "motivos_principales": dict(motivos_por_dominio[dominio].most_common(6)),
        }
        for dominio, cantidad in sorted(
            rechazadas_por_dominio.items(),
            key=lambda item: (-item[1], item[0]),
        )[:30]
    ]

    def pares_top(contador: Counter, limite: int = 30) -> list[Dict[str, Any]]:
        return [
            {"cat1": padre, "cat2": hijo, "filas": cantidad}
            for (padre, hijo), cantidad in contador.most_common(limite)
        ]

    return {
        "fecha_utc": datetime.now(timezone.utc).isoformat(),
        "tabla": tabla,
        "solo_lectura": True,
        "filas_revisadas": total,
        "filas_rechazadas": rechazadas,
        "filas_sin_alertas_deterministicas": total - rechazadas,
        "porcentaje_rechazado": pct,
        "motivos_rechazo": dict(motivos_globales.most_common()),
        "dominios_con_mas_rechazos": dominios,
        "pares_categoria_mas_frecuentes": pares_top(pares_categoria),
        "pares_categoria_dentro_de_filas_rechazadas": pares_top(pares_categoria_rechazados),
        "privacidad": {
            "incluye_ean": False,
            "incluye_nombres_producto": False,
            "incluye_filas_individuales": False,
            "incluye_urls_producto": False,
        },
    }


def markdown_reporte(reporte: Dict[str, Any]) -> str:
    lineas = [
        "# Auditoría histórica de calidad del catálogo",
        "",
        "> Solo lectura. No se modificó ni eliminó ningún registro de Supabase.",
        "",
        f"- Fecha UTC: {reporte['fecha_utc']}",
        f"- Tabla: {reporte['tabla']}",
        f"- Filas revisadas: **{reporte['filas_revisadas']}**",
        f"- Filas con alertas determinísticas: **{reporte['filas_rechazadas']}** ({reporte['porcentaje_rechazado']}%)",
        f"- Filas sin alertas determinísticas: **{reporte['filas_sin_alertas_deterministicas']}**",
        "",
        "## Motivos de rechazo",
        "",
        "| Motivo | Ocurrencias |",
        "|---|---:|",
    ]
    for motivo, cantidad in reporte["motivos_rechazo"].items():
        lineas.append(f"| {motivo} | {cantidad} |")

    lineas.extend([
        "",
        "## Dominios con más filas rechazadas",
        "",
        "| Dominio | Filas | Motivos principales |",
        "|---|---:|---|",
    ])
    for item in reporte["dominios_con_mas_rechazos"]:
        motivos = ", ".join(
            f"{k} ({v})" for k, v in item["motivos_principales"].items()
        )
        lineas.append(f"| {item['dominio']} | {item['filas_rechazadas']} | {motivos} |")

    lineas.extend([
        "",
        "## Pares de categorías dentro de filas rechazadas",
        "",
        "| cat1 | cat2 | Filas |",
        "|---|---|---:|",
    ])
    for item in reporte["pares_categoria_dentro_de_filas_rechazadas"]:
        lineas.append(f"| {item['cat1']} | {item['cat2']} | {item['filas']} |")

    lineas.extend([
        "",
        "## Pares de categorías más frecuentes en todo el catálogo",
        "",
        "| cat1 | cat2 | Filas |",
        "|---|---|---:|",
    ])
    for item in reporte["pares_categoria_mas_frecuentes"]:
        lineas.append(f"| {item['cat1']} | {item['cat2']} | {item['filas']} |")

    lineas.extend([
        "",
        "## Alcance y limitaciones",
        "",
        "- Las alertas son estructurales: EAN GS1 no numérico/inválido, marcas vacías o aparentemente asociadas al comercio/plataforma, EAN/URL/HTML dentro de campos y categorías de navegación.",
        "- Un par de categorías incoherente puede no ser detectable por reglas determinísticas. Los pares se entregan agregados para revisión semántica; no se etiquetan automáticamente como incorrectos.",
        "- Este informe no contiene EAN, nombre de producto, URL de producto ni registros individuales.",
        "- No se corrigen, actualizan ni eliminan datos.",
        "",
    ])
    return "\n".join(lineas)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="product_quality_audit")
    parser.add_argument("--page-size", type=int, default=1000)
    args = parser.parse_args()

    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("Faltan SUPABASE_URL o SUPABASE_KEY.")

    cliente = create_client(SUPABASE_URL, SUPABASE_KEY)
    reporte = auditar_calidad_catalogo(cliente, page_size=args.page_size)

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "resumen_calidad_productos.json").write_text(
        json.dumps(reporte, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (output / "resumen_calidad_productos.md").write_text(
        markdown_reporte(reporte),
        encoding="utf-8",
    )
    print(
        "[CALIDAD AUDITORÍA] "
        f"filas={reporte['filas_revisadas']} | "
        f"rechazadas={reporte['filas_rechazadas']} | "
        f"porcentaje={reporte['porcentaje_rechazado']}% | "
        "solo_lectura=true",
        flush=True,
    )


if __name__ == "__main__":
    main()

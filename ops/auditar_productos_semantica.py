#!/usr/bin/env python3
"""Auditoría semántica acotada de productos ya ingeridos en Supabase.

No descarga páginas ni inventa marcas/categorías. Gemini decide si los campos
capturados son comercialmente coherentes; solo APROBADO rellena *_norm.
RECHAZADO y REVISION quedan auditados pero sin valores normalizados.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from typing import Any, Dict, List
from urllib.parse import urlsplit

from supabase import create_client

from config import SUPABASE_KEY, SUPABASE_URL, SUPABASE_TABLA_PRODUCTOS
from core.validacion_producto import auditar_lote_semantico_gemini, limpiar_campos_secundarios
from core.semantic_quality import validar_categoria_comercial


CAMPOS = ("ean", "nombre", "marca", "cat1", "cat2", "tienda", "url")


def dominio_producto(url: Any, tienda: Any) -> str:
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower().strip(".")
    except ValueError:
        host = ""
    if host:
        return host.removeprefix("www.")
    return re.sub(r"[^a-z0-9.-]+", "-", str(tienda or "dominio-desconocido").lower()).strip("-") or "dominio-desconocido"


def preparar_decision(producto: Dict[str, Any], decision: Dict[str, str]) -> Dict[str, Any]:
    """Aplica guardas deterministas antes de permitir una escritura APROBADO."""
    estado = str(decision.get("estado") or "REVISION").upper()
    motivo = str(decision.get("motivo") or "")[:220]
    if estado not in {"APROBADO", "RECHAZADO", "REVISION"}:
        estado, motivo = "REVISION", "ESTADO_GEMINI_NO_RECONOCIDO"

    limpios = limpiar_campos_secundarios(
        producto,
        tienda_origen=producto.get("tienda"),
        dominio_origen=producto.get("url"),
    )
    cat_motivos = (
        validar_categoria_comercial(limpios.get("cat1")),
        validar_categoria_comercial(limpios.get("cat2")),
    )
    if estado == "APROBADO":
        if any(cat_motivos):
            estado = "RECHAZADO"
            motivo = "CATEGORIA_INVALIDA_DETECTADA_LOCALMENTE"
        elif not limpios.get("marca") or not limpios.get("cat1"):
            estado = "REVISION"
            motivo = "FALTAN_CAMPOS_OBLIGATORIOS_PARA_NORMALIZAR"

    aprobado = estado == "APROBADO"
    return {
        "ean": str(producto.get("ean") or ""),
        "dominio": dominio_producto(producto.get("url"), producto.get("tienda")),
        "estado": estado,
        "motivo": motivo,
        "marca_norm": limpios["marca"] if aprobado else "",
        "norm_cat1": limpios["cat1"] if aprobado else "",
        "norm_cat2": limpios["cat2"] if aprobado else "",
        "expected_source": {campo: producto.get(campo) for campo in CAMPOS if campo != "ean"},
    }


def extraer_modelo(mensaje: str) -> str:
    match = re.search(r"\(([^()]+)\):", str(mensaje or ""))
    return match.group(1)[:100] if match else "gemini-modelo-no-informado"


def auditar_pendientes(
    cliente: Any,
    batch_size: int = 20,
    max_batches: int = 1,
    dry_run: bool = False,
) -> Dict[str, int]:
    if not 1 <= batch_size <= 60:
        raise ValueError("batch_size debe estar entre 1 y 60")
    if not 1 <= max_batches <= 100:
        raise ValueError("max_batches debe estar entre 1 y 100")

    corrida_id = str(uuid.uuid4())
    totales = {"leidos": 0, "aprobados": 0, "rechazados": 0, "revision": 0, "escritos": 0, "lotes": 0}
    for numero in range(1, max_batches + 1):
        respuesta = (
            cliente.table(SUPABASE_TABLA_PRODUCTOS)
            .select(",".join(CAMPOS))
            .eq("auditado", False)
            .order("ean")
            .limit(batch_size)
            .execute()
        )
        productos = respuesta.data or []
        if not productos:
            print("[AUDITORÍA SEMÁNTICA] No quedan productos pendientes.", flush=True)
            break

        ok, decisiones, mensaje = auditar_lote_semantico_gemini(
            productos,
            dominio_origen="lote multi-tienda",
            motivo="auditoria_semantica",
        )
        if not ok:
            raise RuntimeError(f"El lote no se pudo auditar; no se escribió nada: {mensaje}")

        modelo = extraer_modelo(mensaje)
        items = [
            preparar_decision(producto, decisiones.get(i, {}))
            for i, producto in enumerate(productos)
        ]
        resumen = {estado.lower(): sum(1 for item in items if item["estado"] == estado)
                   for estado in ("APROBADO", "RECHAZADO", "REVISION")}
        print(
            f"[AUDITORÍA SEMÁNTICA] lote={numero}/{max_batches} leídos={len(items)} "
            f"aprobados={resumen['aprobado']} rechazados={resumen['rechazado']} "
            f"revision={resumen['revision']} modelo={modelo}",
            flush=True,
        )
        totales["leidos"] += len(items)
        for clave in ("aprobados", "rechazados", "revision"):
            totales[clave] += resumen[clave[:-1] if clave.endswith("s") else clave] if False else 0
        totales["aprobados"] += resumen["aprobado"]
        totales["rechazados"] += resumen["rechazado"]
        totales["revision"] += resumen["revision"]

        if dry_run:
            print("[AUDITORÍA SEMÁNTICA] DRY RUN: no se modificó Supabase.", flush=True)
            break

        resultado = cliente.rpc(
            "procesar_auditoria_semantica_lote",
            {"p_items": items, "p_corrida_id": corrida_id, "p_modelo": modelo},
        ).execute()
        data = resultado.data
        if isinstance(data, list) and data:
            data = data[0]
        if not isinstance(data, dict):
            raise RuntimeError(f"Respuesta inesperada de RPC de auditoría: {type(data).__name__}")
        escritos = int(data.get("productos", 0) or 0)
        if escritos != len(items):
            raise RuntimeError(
                f"Conflicto optimista: Gemini auditó {len(items)} filas pero Supabase escribió "
                f"{escritos}. No se avanza a otro lote."
            )
        totales["escritos"] += escritos
        totales["lotes"] += 1
        print(f"[AUDITORÍA SEMÁNTICA] RPC confirmó {escritos} productos y "
              f"{data.get('registros_auditoria', 0)} decisiones de campo.", flush=True)

    print("[AUDITORÍA SEMÁNTICA] RESUMEN " + json.dumps(totales, ensure_ascii=False), flush=True)
    return totales


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=int(os.getenv("AUDIT_BATCH_SIZE", "20")))
    parser.add_argument("--max-batches", type=int, default=int(os.getenv("AUDIT_MAX_BATCHES", "1")))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("Faltan SUPABASE_URL o credencial de servidor.")
    cliente = create_client(SUPABASE_URL, SUPABASE_KEY)
    auditar_pendientes(cliente, args.batch_size, args.max_batches, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

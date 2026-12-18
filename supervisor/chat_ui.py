from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from config import EN_CLOUD, MAX_PROCESOS_SIMULTANEOS, OUT_DIR, PROGRESO_FILE
from core.procesos import obtener_scrapers_activos, slug_dominio
from supervisor.auditor_vivo import diagnosticar_terminales, obtener_muestras_dominio
from supervisor.reparador import consultar_gemini_reparacion, ejecutar_plan_multi_archivo

try:
    import tkinter as tk
    from tkinter import scrolledtext
    TK_DISPONIBLE = True
except Exception:
    TK_DISPONIBLE = False


def puede_abrir_ui() -> bool:
    return TK_DISPONIBLE and not EN_CLOUD and os.name == "nt"


def iniciar_chat_ui(
    registrar_callback_ui: Callable[[Optional[Callable[[str, str], None]]], None],
    log_fn: Callable[[str], None],
    obtener_logs_fn: Callable[[int], str],
    on_restart_worker: Callable[[], None],
    evento_autorestart_guardian: threading.Event,
) -> None:
    root = tk.Tk()
    root.title("Gemini — Control Evolutivo")
    root.geometry("490x520")
    root.configure(bg="#111317")

    lbl_estado = tk.Label(
        root, text="Activos: -- | Vivo", bg="#181b20", fg="#8ab4f8",
        font=("Segoe UI", 9, "bold"), anchor="w", padx=10, pady=6,
    )
    lbl_estado.pack(fill=tk.X)

    area_chat = scrolledtext.ScrolledText(
        root, wrap=tk.WORD, bg="#111317", fg="#e8eaed", font=("Consolas", 9),
        relief=tk.FLAT, padx=10, pady=8, state=tk.DISABLED,
    )
    area_chat.pack(fill=tk.BOTH, expand=True)
    area_chat.tag_config("usuario", foreground="#81c995", font=("Consolas", 9, "bold"))
    area_chat.tag_config("gemini", foreground="#8ab4f8", font=("Consolas", 9, "bold"))

    def agregar_msg(remitente: str, texto: str) -> None:
        def _ins() -> None:
            hora = datetime.now().strftime("%H:%M:%S")
            area_chat.configure(state=tk.NORMAL)
            area_chat.insert(tk.END, f"[{remitente} {hora}]\n", "usuario" if remitente == "Vos" else "gemini")
            area_chat.insert(tk.END, f"{texto.strip()}\n\n")
            area_chat.see(tk.END)
            area_chat.configure(state=tk.DISABLED)
        root.after(0, _ins)

    registrar_callback_ui(agregar_msg)

    def procesar_orden(peticion: str) -> None:
        try:
            activos = obtener_scrapers_activos()
            diag = diagnosticar_terminales(activos)
            archivos: Dict[str, str] = {}
            for dom in list(activos.keys())[:3]:
                if dom in peticion.lower() or slug_dominio(dom) in peticion.lower():
                    p_sc = os.path.join(OUT_DIR, f"scraper_{slug_dominio(dom)}.py")
                    if os.path.exists(p_sc):
                        with open(p_sc, "r", encoding="utf-8") as f:
                            archivos[p_sc] = f.read()[:12000]

            ctx = {
                "tipo": "ORDEN_CHAT_TIEMPO_REAL",
                "peticion_usuario": peticion,
                "terminales": diag,
                "logs_recientes": obtener_logs_fn(50),
                "archivos_relevantes": archivos,
            }
            plan, modelo = consultar_gemini_reparacion(ctx, log_fn=log_fn)
            if not plan.requiere_aplicar_codigo or not plan.soluciones:
                agregar_msg(f"Gemini ({modelo})", plan.respuesta_directa)
                return
            ap, rt = ejecutar_plan_multi_archivo(plan, on_restart_worker, evento_autorestart_guardian.set)
            salida = f"{plan.respuesta_directa}\n" + "\n".join(ap)
            if rt:
                salida += "\nRuntime: " + " | ".join(rt)
            agregar_msg(f"Gemini ({modelo})", salida)
        except Exception as e:
            agregar_msg("Error", str(e))

    frame = tk.Frame(root, bg="#181b20", padx=8, pady=8)
    frame.pack(fill=tk.X)
    entrada = tk.Entry(frame, bg="#20242c", fg="#ffffff", insertbackground="#ffffff", relief=tk.FLAT, font=("Segoe UI", 10))
    entrada.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 8))

    def enviar(_ev: Any = None) -> None:
        txt = entrada.get().strip()
        if not txt:
            return
        entrada.delete(0, tk.END)
        agregar_msg("Vos", txt)
        threading.Thread(target=procesar_orden, args=(txt,), daemon=True).start()

    tk.Button(frame, text="Aplicar", command=enviar, bg="#1a73e8", fg="#ffffff", relief=tk.FLAT, padx=14, pady=5).pack(side=tk.RIGHT)
    entrada.bind("<Return>", enviar)

    def tick() -> None:
        try:
            act = obtener_scrapers_activos()
            cola_n = 0
            if os.path.exists(PROGRESO_FILE):
                with open(PROGRESO_FILE, "r", encoding="utf-8") as f:
                    cola_n = len(json.load(f).get("cola_ejecucion", []))
            lbl_estado.config(text=f"Activos: {len(act)}/{MAX_PROCESOS_SIMULTANEOS} | Cola: {cola_n}")
        except Exception:
            pass
        if evento_autorestart_guardian.is_set():
            root.destroy()
            subprocess.Popen([sys.executable] + sys.argv)
            os._exit(0)
        root.after(2500, tick)

    agregar_msg("Gemini", "Control evolutivo listo.")
    root.after(1500, tick)
    root.mainloop()
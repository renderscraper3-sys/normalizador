# Scraper y Normalizador Cloud (NO-VTEX)

Pipeline Python para descubrir tiendas online NO-VTEX, analizar sus páginas, generar scrapers específicos con Gemini, validarlos con productos reales, ejecutarlos y sincronizar sus resultados con Supabase. Mantiene progreso entre corridas mediante SQLite y caché de GitHub Actions; incluye supervisión, reparación, auditorías y telemetría.

> **Objetivo operativo:** no alcanza con que GitHub Actions termine en verde. El sistema debe incorporar productos únicos, conservar avances, distinguir altas de actualizaciones/repetidos, generar scrapers válidos y medir el consumo real de cada integración.

Repositorio: [renderscraper3-sys/normalizador](https://github.com/renderscraper3-sys/normalizador)

---

## Índice

- [Qué hace](#qué-hace)
- [Arquitectura](#arquitectura)
- [Flujo de scraping y generación](#flujo-de-scraping-y-generación)
- [Gemini: claves, cuotas y telemetría](#gemini-claves-cuotas-y-telemetría)
- [Logs y diagnósticos](#logs-y-diagnósticos)
- [Supabase y catálogo](#supabase-y-catálogo)
- [SQLite, caché y continuidad](#sqlite-caché-y-continuidad)
- [Workflows](#workflows)
- [Configuración](#configuración)
- [Ejecución local](#ejecución-local)
- [Pruebas](#pruebas)
- [Solución de problemas](#solución-de-problemas)
- [Seguridad y límites conocidos](#seguridad-y-límites-conocidos)

---

## Qué hace

1. **Descubrimiento y triaje:** agrupa URLs por dominio, filtra tiendas VTEX/no elegibles y prioriza tiendas NO-VTEX.
2. **Radiografía:** inspecciona HTML, JSON-LD, meta tags, breadcrumbs, EAN de referencia, enlaces, sitemap y estructura de catálogo.
3. **Generación con Gemini:** crea un scraper Python por tienda con reglas estrictas de EAN GS1, marca, categorías, paginación y persistencia.
4. **Validación real:** compila y ejecuta el scraper; exige al menos 10 productos válidos y controles de paginación/cola antes de promoverlo.
5. **Scraping concurrente:** ejecuta scrapers independientes como subprocesos, con límite de concurrencia y logs por tienda.
6. **Persistencia local:** usa una SQLite por tienda, con WAL/journal cuando corresponde.
7. **Sincronización Supabase:** distingue productos nuevos, actualizaciones, repetidos de la misma tienda y productos existentes en otras tiendas.
8. **Memoria evolutiva:** conserva patrones, errores, anti-patrones y señales de infraestructura.
9. **Supervisor y reparación:** detecta anomalías, recopila evidencia y solicita diagnósticos/parches a Gemini.
10. **Auditoría semántica:** worker independiente, manual y acotado, para revisar marca/categorías y registrar decisiones.
11. **Auditoría de mercados/calidad:** herramientas y workflows separados del scraping productivo.
12. **Telemetría:** registra llamadas, consumo de tokens, errores, cooldowns, identidad de clave/proyecto y métricas de cada corrida.

## Historial de hitos integrados

Resumen de las principales mejoras acumuladas en `main` antes de esta actualización:

| PR | Cambio principal |
|---|---|
| #13 | Instrumentación de colas limitada al código de cada scraper, resúmenes de eventos omitidos y persistencia explícita de SQLite/WAL aunque el supervisor cierre con error recuperable. |
| #14 | Comprobación de disponibilidad de Gemini antes de generar; los cooldowns globales pausan la generación sin consumir intentos ni mandar tiendas a cuarentena. |
| #15 | Recuperación controlada de tiendas en cuarentena por errores transitorios de Gemini y rechazos estructurales corregibles; se conserva el historial de fallos. |
| #16 | Separación de estadísticas simuladas de pruebas respecto del consumo real y protección de la cancelación manual frente a continuaciones automáticas. |
| #17 | Presupuesto de reintentos Gemini acotado, errores 400/INVALID_ARGUMENT sin fallback redundante y registro del motivo de cada generación/corrección. |
| #18 | Triaje que prioriza tiendas sin oportunidad previa y reduce trabajo de pruebas duplicado dentro del workflow productivo. |
| #19 | Worker independiente de auditoría semántica, con lotes controlados, validación de decisiones y escritura protegida en Supabase. |
| #20 | Conservación del historial de URLs visitadas, correcciones de scrapers defectuosos y pipeline productivo sin disparo automático por push/merge. |
| #21 | Reparación de credenciales y continuidad operativa del worker de auditoría semántica. |
| #22 | Telemetría Gemini por key/proyecto, cooldown calculado según el reset de Google, eliminación de reintentos ocultos, logs de prompts/respuestas/subprocesos y README actualizado. |\n| #23 (propuesto) | Reparaciones con evidencia obligatoria: no se consulta Gemini para parches de parser sin HTML de ficha y todo parche no evaluable o sin productos válidos se revierte; solo se relanza tras smoke-test positivo. |

Estos hitos describen cambios de código y operación; no implican que todas las tiendas estén validadas ni que todos los productos estén normalizados. El estado real se determina por los diagnósticos y los registros de Supabase de cada ejecución.

## Arquitectura

| Capa | Módulos | Responsabilidad |
|---|---|---|
| Configuración | `config.py` | Variables, modelos, límites, tablas y rutas. |
| Descubrimiento/generación | `generador/` | Triaje, radiografía, prompts, síntesis y validación. |
| Worker | `generar_scrapers_no_vtex.py` | Generar, validar y promover scrapers. |
| Supervisor | `supervisor_guardian.py`, `supervisor/` | Supervisión, watchdog, diagnóstico y reparación. |
| Servicios | `core/` | Gemini, telemetría, SQLite, procesos, Supabase, mercados y continuidad. |
| Auditorías | `ops/` | Auditoría semántica, calidad de catálogo e historial de mercados. |
| Workflows | `.github/workflows/` | Pipeline, CI, auditorías y pruebas manuales. |

### Flujo resumido

```mermaid
flowchart TD
    A[URLs con EAN verificado] --> B[Triaje NO-VTEX]
    B --> C[Radiografía HTML / JSON-LD / sitemap]
    C --> D[Memoria + prompt]
    D --> E[Pool Gemini]
    E --> F[Generación Python]
    F --> G[Compilación y validación real]
    G -->|No válido| H[Feedback / corrección limitada]
    H --> E
    G -->|Válido: mínimo 10 productos| I[Scraper promovido]
    I --> J[Subproceso por tienda]
    J --> K[SQLite por tienda]
    K --> L[Sincronización Supabase]
    M[Supervisor / watchdog] --> J
    M --> N[Diagnóstico y reparación]
    N --> E
    O[Auditoría semántica manual] --> P[Gemini + controles]
    P --> L
```

## Flujo de scraping y generación

### Generación

### Diagnóstico de autorreparación sin servicios externos

### Continuidad de reparación entre workflows

Cuando un dominio vuelve a quedar pendiente por un fallo de generación, el siguiente workflow consulta su registro persistido de `generacion_fallida`. Si el candidato Python anterior fue restaurado desde el respaldo de scrapers, Gemini recibe ese archivo como base y el diagnóstico anterior como feedback de reparación; no vuelve automáticamente a generar desde cero. Si el archivo no está disponible, conserva al menos el error previo para orientar la nueva generación. La reutilización se limita al mismo dominio y a candidatos de tamaño acotado.

La cantidad máxima de llamadas Gemini por dominio no aumenta: se reutilizan los dos intentos internos ya configurados. La validación sigue exigiendo 10 productos válidos; una reparación previa nunca se considera aprobada por haber sido guardada o restaurada.

La validación aprovecha los snapshots HTML que el propio runner ya capturó durante el smoke-test. Sin descargar páginas adicionales ni hacer llamadas extra a Gemini, vuelve a analizarlos con Extruct/Scrapling y adjunta al feedback una evidencia JSON acotada: códigos HTTP, candidatos de producto, EAN visibles, JSON-LD Product, metadatos, encabezados y nodos candidatos.

El diagnóstico distingue hipótesis de acceso HTTP/rutas inválidas, descubrimiento/renderizado y mapeo del extractor. Son hipótesis basadas en evidencia, no aprobaciones automáticas: Gemini debe conservar las partes del crawler que funcionan, corregir el componente indicado y volver a pasar la validación completa. Si no hay evidencia suficiente, el sistema lo declara y no autoriza a inventar selectores, marcas, categorías o EAN.

El feedback de reparación también clasifica fallos deterministas para que Gemini reciba una corrección acotada: nombres/sintaxis Python, paginación ausente, EAN de referencia no extraído, campos rechazados por calidad semántica, auditoría estructurada incompleta y extractor sin coincidencia. Cada instrucción indica qué componente revisar y qué capacidades preservar. Un rechazo de calidad nunca se resuelve relajando GS1, inventando marca/categoría o forzando productos sin evidencia. Estas reglas no agregan llamadas ni reintentos: se incorporan al prompt de los dos intentos ya existentes.

Este mecanismo reutiliza archivos de la misma prueba, no agrega proveedores, dependencias, requests de red ni consumo de cuota de Gemini. La aprobación sigue exigiendo 10 productos válidos y los controles semánticos existentes.

- `generador/triaje.py`: prioriza tiendas elegibles y mantiene historial de fallos.
- `generador/radiografia.py`: descarga muestras y extrae señales estructurales.
- `generador/sintetizador.py`: arma el prompt, incorpora memoria y llama a `core/gemini_pool.py`. La radiografía enviada a Gemini se compacta mediante una lista explícita de campos: conserva EAN esperado, JSON-LD Product, marca, breadcrumbs de ficha, atributos, nodos candidatos, señales de Scrapling/Extruct, huella de infraestructura y sitemaps; limita muestras y longitudes y excluye HTML crudo redundante. Cada generación registra caracteres originales/compactados y porcentaje de reducción para medir el ahorro real sin inferir tokens no informados por Google.
- `generador/validador.py`: compila, ejecuta y valida el scraper. Antes de promover, el laboratorio offline reutiliza HTML/snapshots ya capturados y ejecuta el extractor contra esas fichas sin nuevas peticiones de red; comprueba GS1, calidad semántica y coincidencia del EAN de referencia. Esta prueba es diagnóstica y no sustituye el smoke-test de ejecución ni el umbral de 10 productos válidos para aprobar el scraper.
- `generar_scrapers_no_vtex.py`: conserva pendientes cuando la API está temporalmente indisponible; no debería poner tiendas en cuarentena por un cooldown global.

### Contrato mínimo de un scraper

- Función `extraer_producto(url, html)`.
- EAN real extraído de la página y validado por GS1; nunca fabricar EAN.
- Nombre, marca real y categorías con evidencia explícita.
- Variantes con EAN propio cuando la ficha las exponga.
- Cola de navegación real con prioridad: muestras y fichas de producto mediante `appendleft()`, categorías/paginación mediante `append()`; el runner promueve automáticamente rutas de ficha reconocibles aunque el scraper generado use `append()`.
- Paginación/sitemap, límites anti-bucle y filtro de host.
- SQLite mediante `--db`, commits incrementales y tabla `urls_visitadas`.
- La validación de promoción requiere **10 productos válidos**. Un parche generado, compilado o no evaluable no equivale a un scraper validado. En el supervisor, una reparación de parser exige al menos una muestra HTML identificada como ficha de producto y el extractor corregido debe producir al menos un producto que supere GS1/calidad en el smoke-test offline. Si solo existe evidencia de sitemap, se permite una reparación acotada de descubrimiento: `main()` debe usar `extraer_sitemaps_o_links(xml, base_netloc)` y ese helper debe devolver URLs del mismo host al probarlo con XML cacheado y red deshabilitada, sin borrar `urls_visitadas`. El helper de aprobación está importado explícitamente en el auditor vivo. Al evaluar resultados completados, el delta real de SQLite corrige falsos positivos de `COMPLETED_WITHOUT_PRODUCTS` cuando los logs del scraper omiten las guardadas. Si no hay evidencia de ficha ni de sitemap, o el smoke-test correspondiente falla/no puede evaluarse, se revierte el archivo y no se relanza ni se reabre el historial de URLs. Los fallos de descarga, HTTP, sitemap y descubrimiento se investigan como problemas de adquisición, no se corrigen inventando selectores.

### Subprocesos de scrapers

`core/procesos.py` lanza cada scraper como proceso independiente. El log de arranque registra comando, argumentos, directorio de trabajo, archivo Python, SQLite, PID, intento y carpeta de telemetría. No vuelca el entorno completo ni secretos.

Los logs detallados por tienda se guardan en `scrapers_generados/log_<slug>.txt`. La telemetría HTTP y los snapshots HTML se guardan bajo `scrapers_generados/telemetria_scrapers/` y `scrapers_generados/telemetria_validacion/`.

---

## Gemini: claves, cuotas y telemetría

### Claves admitidas

El pool detecta dinámicamente:

- `GEMINI_API_KEY`
- `GEMINI_API_KEY_2` hasta `GEMINI_API_KEY_10` en los workflows cloud actuales.
- Variables numeradas adicionales presentes en el entorno local.
- `GEMINI_API_KEYS`: lista opcional separada por coma, punto y coma o espacios.

Las claves duplicadas se deduplican por valor. Los diagnósticos nunca muestran el secreto. La telemetría identifica cada credencial mediante una huella SHA-256 truncada y el nombre de la variable de entorno.

**Importante sobre las cuotas de Google:** Gemini aplica límites por proyecto y modelo, no por API key. Dos claves del mismo proyecto comparten cuota; proyectos diferentes tienen contadores separados. Que las claves provengan de cuentas distintas no permite inferir automáticamente sus project IDs. Para que el reporte agrupe correctamente, hay que configurar `GEMINI_PROJECT_MAP`. Referencia: [documentación oficial de límites de Gemini API](https://ai.google.dev/gemini-api/docs/rate-limits).

Ejemplo de secreto `GEMINI_PROJECT_MAP` (JSON; usar los IDs/nombres reales de los proyectos de Google):

```json
{
  "GEMINI_API_KEY": "google-project-a",
  "GEMINI_API_KEY_2": "google-project-b",
  "GEMINI_API_KEY_3": "google-project-c",
  "GEMINI_API_KEY_4": "google-project-d",
  "GEMINI_API_KEY_5": "google-project-e",
  "GEMINI_API_KEY_6": "google-project-f"
}
```

Si dos claves pertenecen al mismo proyecto, asignarles el mismo valor. No colocar API keys en este mapa.

### Política de intentos y reparto

- Presupuesto predeterminado: **4 intentos de red por consulta lógica**, independiente de cuántas claves estén configuradas.
- El pool rota el orden de las claves entre consultas para repartir oportunidades entre todas, en lugar de comenzar siempre por la primera.
- Las claves disponibles no multiplican automáticamente los reintentos.
- Se puede configurar `GEMINI_MAX_INTENTOS_POR_CONSULTA`; el workflow productivo lo fija en `4`.
- Los reintentos HTTP automáticos del SDK están desactivados (`HttpRetryOptions(attempts=1)`) y también la continuación automática de respuestas. Cada intento del pool equivale así a una petición HTTP observable.
- Los errores de solicitud permanente (por ejemplo, 400/INVALID_ARGUMENT) no se reintentan cambiando de clave.
- Los errores temporales se registran y se prueban alternativas disponibles dentro del presupuesto.

### Reinicio de cuotas y cooldown

Google documenta que las cuotas diarias RPD se reinician a las **00:00 de Pacific Time (PT)**. El cálculo utiliza `America/Los_Angeles`, por lo que contempla automáticamente PST/PDT y los cambios de horario de verano.

Política aplicada:

1. Si Google devuelve `RetryInfo.retryDelay`, se respeta ese plazo.
2. Si el error identifica cuota diaria/RPD, el cooldown no supera el próximo reinicio de medianoche PT; si el plazo de Google es menor, se usa el menor.
3. Para cuotas por minuto u otros límites temporales, se respeta `RetryInfo`.
4. Si no existe información de reintento, se aplica una espera corta de respaldo (60 segundos), no una pausa fija de ocho horas.
5. Los cooldowns se persisten y restauran entre workflows.

La hora de medianoche PT se convierte también a hora de Argentina en el reporte diario. La hora local puede variar durante el año porque PT cambia entre PST y PDT.

### Qué registra la telemetría

Por intento:

- Fecha/hora UTC y Pacific Time, y día de cuota.
- Nombre de variable y huella de la API key (nunca el secreto).
- Proyecto configurado o estado explícito `sin_asignar`.
- Modelo, motivo (generación inicial, corrección, reparación, auditoría, etc.) y número de intento.
- Estado: iniciado, éxito, HTTP 429, HTTP 400, HTTP 5xx, timeout u otro error.
- Duración, tamaño/hash del prompt, tamaño de respuesta y tokens de entrada/salida cuando Google los informa.
- Con `GEMINI_LOG_PROMPTS=1`, texto completo (limitado a 100.000 caracteres por defecto) del prompt y de la respuesta generada, con redacción de patrones comunes de credenciales.
- `RetryInfo`, tipo de cuota detectado y hora estimada de reintento.

Archivos:

| Archivo | Contenido |
|---|---|
| `scrapers_generados/gemini_usage_daily.json` | Totales diarios por proyecto/modelo y desglose por huella de key. |
| `scrapers_generados/gemini_requests.jsonl` | Evento JSONL por solicitud, respuesta, error y metadatos del prompt. |
| `scrapers_generados/gemini_cooldowns.json` | Bloqueos temporales persistidos por proyecto/modelo o huella/modelo si falta el mapeo. |
| `scrapers_generados/metricas_corrida_<run>.json` | Resumen de consumo y métricas de la corrida. |

El prompt y la respuesta completa se incorporan al JSONL cuando `GEMINI_LOG_PROMPTS=1`, con un máximo configurable de caracteres y redacción de patrones comunes de credenciales. El workflow productivo activa este registro y publica los archivos como artifact. Los prompts pueden contener fragmentos HTML y datos públicos de las tiendas; revisar los artifacts antes de compartirlos fuera del equipo.

**Límite de observabilidad:** el ledger cuenta las llamadas realizadas por este worker. No puede observar llamadas hechas desde AI Studio, otras aplicaciones o procesos que usen el mismo proyecto. La estimación RPD del ledger cuenta éxitos y respuestas 400/5xx observadas; excluye 429 de cuota y separa timeouts/errores ambiguos como desconocidos. No es una factura ni una lectura exacta del contador de Google. La fuente externa para contrastar consumo total del proyecto es Google AI Studio/Cloud Monitoring; las métricas de Google pueden tener demora.

### Configuración de límites RPD

`GEMINI_RPD_LIMITS` es un JSON opcional que permite mostrar porcentajes cuando se conocen los límites efectivos de AI Studio:

```json
{
  "google-project-a": {
    "gemini-3.5-flash-lite": 500
  },
  "google-project-b": {
    "gemini-3.5-flash-lite": 500
  }
}
```

No inventar límites ni copiar valores de otro tier/modelo. Si no se configura, el reporte muestra solicitudes y tokens, pero porcentaje RPD como N/D.

---

## Logs y diagnósticos

Los artifacts de GitHub Actions se publican incluso si el supervisor termina con error o el usuario cancela el job, siempre que GitHub alcance los pasos `if: always()`.

Artifacts principales:

- `diagnostico-scrapers-<run>`: logs por tienda, pruebas, métricas, progreso, telemetría HTTP, snapshots y manifiesto de continuidad.
- `gemini-telemetria-<run>`: ledger diario, eventos JSONL, cooldowns y métricas por corrida.
- `urls-vtex-analisis-<run>`: URLs excluidas por clasificación VTEX.
- `observaciones-mercados-<run>`: observaciones de mercado para recuperación.

Los logs de scraper incluyen el comando real del subproceso y el contexto de ejecución, pero nunca el entorno completo que contiene secretos.

---

## Supabase y catálogo

El pipeline principal utiliza el proyecto Supabase nuevo configurado en GitHub Secrets. El proyecto antiguo no forma parte del flujo de escritura.

Tablas principales:

- `productos`: catálogo de productos, con EAN como identificador único.
- `observaciones_productos`: presencia/precio/estado del producto por tienda.
- `pipeline_estado`: progreso y estado del pipeline.
- `scrapers_codigo`: scrapers persistidos.
- `auditoria_semantica`: decisiones y resultados de auditoría.
- `memoria_semantica`: memoria evolutiva compartida.

La sincronización diferencia altas nuevas, actualizaciones, repetidos de una tienda y productos que ya existen en otras tiendas. Por eso las páginas procesadas o las filas sincronizadas no deben interpretarse automáticamente como EAN nuevos.

Las columnas normalizadas no se completan inventando marca/categorías. La auditoría semántica es una etapa separada y controlada.

Migraciones SQL versionadas en `sql/`:

- `migracion_motor_semantico.sql`
- `migracion_worker_auditoria_semantica.sql`
- `migracion_mercados.sql`

---

## SQLite, caché y continuidad

Cada tienda mantiene una base `scrapers_generados/datos_<slug>.db`. Se conservan los archivos auxiliares SQLite WAL/journal durante la persistencia de GitHub Actions.

La caché está separada en dos grupos:

- `scrapers-db-<run_id>`: bases SQLite de tiendas.
- `gemini-state-<run_id>`: cooldowns y ledger diario de Gemini.

Ambas se restauran usando prefijos de caché y se guardan con pasos `if: always()`. Los workflows que consumen Gemini comparten el grupo de concurrencia `gemini-cloud-shared-v1`, evitando que el pipeline y la auditoría semántica modifiquen a la vez el mismo ledger/cooldown.

La continuidad se determina con `pipeline_continuation.json`. El manifiesto solo habilita un nuevo dispatch si quedan tareas y venció `retry_after_epoch`; los manifiestos legacy con `retry_after_seconds` positivo y sin epoch quedan bloqueados de forma conservadora. Además, la continuación automática es opt-in mediante el input manual `auto_continue` (por defecto `false`), para que las pruebas manuales no encadenen corridas. Cuando se habilita, el siguiente dispatch propaga el mismo permiso. Una cancelación manual nunca debe disparar una continuación.

---

## Workflows

| Workflow | Activación | Uso |
|---|---|---|
| `pipeline_cloud.yml` | Manual (`workflow_dispatch`); continuación automática opt-in (`auto_continue=true`) | Scraping, generación, supervisión y sincronización. |
| `tests.yml` | Push a main y pull request | Compilación y suite unitaria; no llama a Gemini. |
| `auditoria_semantica.yml` | Manual | Auditar un lote controlado de productos con Gemini. |
| `auditoria_mercados.yml` | Manual | Auditoría de clasificación/mercados. |
| `test_pipeline.yml` | Manual | Prueba de integraciones; puede consumir servicios configurados. |

### Pipeline cloud actual

Configuración del workflow productivo:

- `timeout-minutes: 40` como límite externo del job, incluyendo instalación, cierre, sincronización y publicación de artifacts.
- `MAX_RUNTIME_MIN=26`: 20 minutos de trabajo y 6 minutos reservados para el cierre.
- `MARGEN_CIERRE_SEG=360` (6 minutos reservados para detener el worker de forma cooperativa y cerrar integraciones).
- `MAX_PROCESOS_SIMULTANEOS=8`.
- Logs internos de worker cada 30 segundos.
- Gemini con hasta 10 variables de clave inyectadas por el workflow.
- `GEMINI_MAX_INTENTOS_POR_CONSULTA=4`.
- `GEMINI_LOG_PROMPTS=1`.
- Scraping solo por dispatch manual; un push/merge de código no debe iniciar por sí solo una corrida productiva.
- `auto_continue=false` por defecto: cada prueba manual ejecuta una sola ventana. Activarlo únicamente cuando se quiera permitir la cadena automática, que siempre respeta `retry_after_epoch`.

No aumentar el tiempo ni la concurrencia para compensar problemas de persistencia, validación o extracción sin medir antes el cuello de botella.

### Cierre cooperativo de una prueba de 20 minutos

El workflow cloud dispone de 20 minutos efectivos de trabajo supervisado y suma 6 minutos de margen para iniciar el cierre ordenado. Cuando GitHub Actions solicita detener el worker (SIGTERM/SIGINT), este no interrumpe una escritura: marca la solicitud, termina la operación acotada que ya está en curso, guarda progreso/reporte/manifiesto y respalda scrapers/estado antes de salir. El supervisor espera hasta 180 segundos para que terminen operaciones acotadas en curso (el smoke-test tiene un límite propio de 95 segundos); solo fuerza el proceso si no confirma la salida. Luego reencola scrapers activos, los detiene, sincroniza SQLite a Supabase y respalda el estado. En esta fase final, con los escritores SQLite ya detenidos, se eleva el presupuesto a 80 lotes de 60 filas por base como máximo (hasta 4.800 filas por DB) (frente al límite normal de 4). La sincronización conserva confirmación remota antes de marcar filas como procesadas y ordena por `rowid` para evitar saltos no deterministas. El límite es acotado y el watchdog de cierre sigue siendo la protección final; si el backlog excede la capacidad temporal, las filas restantes permanecen pendientes para la siguiente ejecución.

El job tiene un límite externo de 40 minutos para absorber instalación de dependencias, la espera cooperativa, el cierre, sincronización y publicación de artifacts. La concurrencia de scrapers permanece en 8; no se aumentan cuotas ni llamadas Gemini. La auto-continuación sigue desactivada por defecto. Una integración crítica degradada se reporta como error y no se disfraza como corrida exitosa.

### Auditoría semántica

Se ejecuta separada del scraping. Parámetros manuales:

- `batch_size`: productos por lote (máximo 60; valor inicial 20).
- `max_batches`: cantidad máxima de lotes/llamadas.
- `dry_run`: simula sin escribir en Supabase.

No inicia automáticamente una auditoría masiva del catálogo.

---

## Configuración

### Secretos de GitHub Actions

En **Settings → Secrets and variables → Actions**:

**Gemini**
- `GEMINI_API_KEY`
- `GEMINI_API_KEY_2` … `GEMINI_API_KEY_10` (opcionales)
- `GEMINI_PROJECT_MAP` (JSON variable → project ID; recomendado)
- `GEMINI_RPD_LIMITS` (JSON proyecto → modelo → límite diario; opcional)

**Supabase**
- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY` (preferida para escrituras server-side)
- `SUPABASE_KEY` (compatibilidad heredada, si aplica)

**Telegram**
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_TEST_CHAT_ID` o `TELEGRAM_CHAT_ID`

Las claves API nunca se escriben en README, logs, prompts ni commits.

### Variables opcionales

| Variable | Función | Valor cloud actual |
|---|---|---|
| `GEMINI_MODEL` | Modelo preferido | `gemini-3.5-flash-lite` |
| `GEMINI_MAX_INTENTOS_POR_CONSULTA` | Presupuesto de intentos de red por consulta | `4` |
| `GEMINI_LOG_PROMPTS` | Incluir prompt redactado en JSONL | `1` |
| `GEMINI_MAX_PROMPT_LOG_CHARS` | Máximo de caracteres de prompt registrados | `100000` |
| `GEMINI_PROJECT_MAP` | Asociación variable → proyecto Google | JSON |
| `GEMINI_RPD_LIMITS` | Límites RPD declarados para el reporte | JSON |
| `GEMINI_USAGE_FILE` | Ruta del ledger diario | `scrapers_generados/gemini_usage_daily.json` |
| `GEMINI_REQUESTS_LOG` | Ruta de eventos JSONL | `scrapers_generados/gemini_requests.jsonl` |
| `TIMEOUT_GEMINI_SEG` | Timeout de llamada | `45` segundos |
| `MAX_PROCESOS_SIMULTANEOS` | Scrapers simultáneos | `8` |
| `INTERVALO_LOGS_CMD_SEG` | Frecuencia de logs del worker | `30` segundos en cloud |
| `SUPABASE_BATCH_SIZE` | Filas por lote de sincronización | `60` |

### Instalación local

Python 3.11:

```bash
git clone https://github.com/renderscraper3-sys/normalizador.git
cd normalizador
python -m venv .venv
```

Windows PowerShell:

```powershell
.venv\\Scripts\\Activate.ps1
```

Linux/macOS:

```bash
source .venv/bin/activate
```

Instalar dependencias:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Crear un `.env` local excluido de Git. Nunca subirlo al repositorio.

---

## Ejecución local

Generador automático:

```bash
python generar_scrapers_no_vtex.py --auto
```

Supervisor:

```bash
python supervisor_guardian.py
```

Auditoría de calidad (solo lectura, según las opciones del script):

```bash
python ops/auditoria_calidad_productos.py
```

Auditoría semántica controlada:

```bash
python ops/auditar_productos_semantica.py --batch-size 20 --max-batches 1 --dry-run
```

Los comandos de auditoría deben revisarse con `--help` antes de ejecutarlos si cambia su interfaz.

---

## Pruebas

CI:

```bash
python -m compileall -q config.py core generador supervisor tests supervisor_guardian.py generar_scrapers_no_vtex.py extractor_base.py
python -m unittest discover -s tests -v
```

Las pruebas de Gemini deben aislar sus archivos temporales de uso/cooldown y mockear las llamadas de red. No deben consumir cuotas ni contaminar el ledger real.

Cobertura relevante: cooldown y recuperación, parser RetryInfo, agrupación por proyecto, huellas de claves, presupuesto de intentos, concurrencia de SQLite, continuidad, calidad de productos, telemetría de scrapers y sincronización Supabase.

---

## Solución de problemas

### Gemini devuelve 429

1. Revisar `gemini_requests.jsonl` y filtrar por `status=http_429`.
2. Identificar `api_key_variable`, huella, proyecto, modelo y `quota_type`.
3. Ver `retry_after_seconds` y el cooldown persistido.
4. Si es RPD, comparar con la próxima medianoche PT.
5. Si el proyecto figura `sin_asignar`, completar `GEMINI_PROJECT_MAP`.
6. Contrastar el ledger propio con AI Studio/Cloud Monitoring para detectar consumo externo al worker.

Un 429 por minuto no debe quedar bloqueado hasta medianoche. Una cuota diaria no debe recibir una pausa fija de ocho horas si el reinicio llega antes.

### No aparecen tokens

Los tokens se suman cuando Gemini devuelve `usage_metadata`. Los intentos fallidos quedan registrados como intentos/errores, pero normalmente no tienen tokens de respuesta disponibles. No inferir tokens a partir de la cantidad de requests.

### No aumenta el total de productos

Comparar altas nuevas de EAN con actualizaciones, repetidos y observaciones por tienda. Una recaptura puede actualizar precios/observaciones sin incorporar EAN nuevos; no duplicar productos para inflar el total.

### El workflow termina en rojo

Separar el estado de extracción, SQLite, sincronización Supabase y Gemini. Un cooldown global no debe transformarse en cuarentena permanente de las tiendas. Revisar artifacts de diagnóstico y el manifiesto de continuidad.

### No se conserva el progreso

Verificar la restauración y el guardado de las cachés `scrapers-db-` y `gemini-state-`. El guardado debe ejecutarse con `if: always()`.

---

## Seguridad y límites conocidos

- No imprimir API keys, service-role keys, tokens de Telegram ni el entorno completo de los subprocesos.
- La huella de key permite distinguir credenciales sin guardar el secreto; no revela la cuenta de Google ni reemplaza el project ID.
- Los límites efectivos dependen del proyecto, modelo, tier, facturación y políticas de Google. El sistema no puede aumentar cuotas del proveedor.
- El ledger local representa el tráfico observado por este worker, no todo el tráfico del proyecto.
- Los prompts registrados pueden incluir HTML de tiendas; los artifacts deben tratarse como diagnósticos internos.
- No modificar masivamente el catálogo ni completar campos semánticos sin evidencia.
- No tocar el proyecto Supabase antiguo desde el pipeline nuevo.
- Mantener el mínimo de 10 productos válidos para promover un scraper.


---

## Evidencia HTML con Scrapling + Extruct

La radiografía incorpora una capa local y determinista que analiza las mismas respuestas HTML que ya descargó el pipeline:

- **Scrapling 0.5.4**: parser CSS/XPath para inspeccionar títulos, encabezados, meta tags, atributos `data-*`/`itemprop` y nodos candidatos del DOM. Se instala solo el motor de parsing; no se agregan navegadores, Playwright, fetchers ni requests paralelos.
- **Extruct 0.18.0**: extrae JSON-LD, Microdata, Open Graph y Microformats. Se resumen los objetos `Product` con nombre, SKU/MPN, GTIN, marca, categoría y ofertas cuando la página los declara.
- La evidencia queda en `radiografia.evidencia_estructurada`, asociada a cada URL de muestra. Es acotada para no inflar innecesariamente los prompts.
- Cuando aparece un EAN sin Product JSON-LD, la radiografía lo explicita como señal diagnóstica: el generador puede orientar el parser a atributos, metadatos, microdata o al DOM real en vez de asumir que existe un objeto JSON-LD.
- Los errores de una biblioteca quedan registrados en su sub-bloque y no interrumpen la radiografía existente. El análisis no inventa productos, GTIN, marcas ni categorías.

**Límites deliberados:** Scrapling se usa como parser del HTML ya obtenido; no reemplaza el cliente HTTP, el crawler ni los scrapers generados. Su modo adaptativo necesita selectores/elementos previamente guardados y no se activa automáticamente sin una base de selectores verificados por dominio. Extruct solo puede extraer formatos de datos estructurados que efectivamente estén presentes en la página. Ninguna señal de esta capa aprueba un scraper: siguen vigentes la compilación, el smoke-test y el mínimo de **10 productos válidos**.

Dependencias fijadas para reproducibilidad en `requirements.txt`. La instalación no requiere pasos manuales ni configuración de navegador.


### Análisis estático de scrapers generados

Antes de ejecutar un scraper generado, el validador revisa referencias a nombres no definidos mediante Pyflakes y compila los selectores CSS literales de `.select()`/`.select_one()` mediante SoupSieve. Esto detecta errores como llamar a `extreer_eans_texto()` cuando la función definida es `extraer_eans_texto()`, o usar percent-encoding UTF-8 dentro de un token de clase/ID CSS (por ejemplo, `.caf%C3%B3` en lugar del carácter Unicode literal observado en HTML), incluso si esa rama todavía no se ejecutó durante la prueba de muestra. Los valores URL-encoded dentro de atributos CSS entre comillas se conservan y se validan como tales. El diagnóstico vuelve al ciclo de corrección de Gemini con una instrucción específica; el scraper no avanza al crawling con un selector estáticamente inválido.

El control de Pyflakes se limita a nombres no definidos (no bloquea por imports sin uso ni advertencias de estilo). La validación CSS compila solo selectores literales estáticos; los construidos dinámicamente se evalúan durante el smoke-test. Si el analizador requerido no está disponible, la validación falla de forma segura. Se mantiene el umbral de 10 productos válidos.


### Contrato de generación y reparación conservadora de Gemini

Las correcciones de un scraper ya no deben tratarse como una generación desde cero. Dentro de un mismo ciclo de validación, el worker entrega a Gemini el código completo del intento anterior junto con el error y los logs. La instrucción exige una modificación mínima y localizada, preservando funciones, selectores, rutas de descubrimiento, paginación, manejo HTTP y persistencia que no estén relacionados con el fallo. La respuesta sigue siendo el archivo completo para poder validarlo y ejecutarlo de forma normal.

El contexto anterior se usa solo entre intentos de corrección del mismo ciclo; una generación inicial sigue partiendo de la radiografía, la memoria evolutiva y la evidencia actual. La preservación solicitada no reemplaza las pruebas: el código corregido debe volver a compilar, superar controles estructurales y extraer al menos **10 productos válidos**.

#### Contabilización correcta de productos

- Los intentos de escritura, filas procesadas, actualizaciones y duplicados no son productos nuevos.
- El límite `--max-productos` debe basarse en EAN únicos confirmados en SQLite (`COUNT(DISTINCT ean)`), después de commits exitosos.
- El scraper debe distinguir altas, actualizaciones y repetidos; `INSERT OR REPLACE` por sí solo no sirve para contar altas porque también puede reemplazar una fila existente.
- No se reduce el mínimo de 10 productos válidos para compensar duplicados o fallos de extracción.
- El validador estático exige que `contar_productos_unicos(conn)` ejecute `COUNT(DISTINCT ean)` y que esa función se use dentro del bucle de rastreo. Si el scraper usa un contador de intentos o no aplica el helper en el límite efectivo, se rechaza antes de ejecutarlo y Gemini recibe feedback específico.

#### Descubrimiento de sitemap

Los sitemaps pueden estar anidados. El contrato de generación exige recorrer recursivamente los `sitemapindex`, deduplicar archivos, resolver URLs relativas y limitar el recorrido al host del comercio. Se aplican límites de profundidad y cantidad de archivos para evitar bucles o rastreos descontrolados. Las URLs de un `urlset` se incorporan al crawler sin asumir que todas las fichas contienen literalmente `/producto/` en su ruta.

Estos controles son requisitos del código generado, no evidencia de que Gemini ya los haya implementado correctamente. La verificación debe observar el scraper generado, sus requests, los EAN únicos persistidos y el resultado del smoke-test.

 
### Laboratorio offline de cobertura de fichas

Durante la radiografía se conservan temporalmente, en memoria local, hasta seis respuestas HTML de fichas de la misma tienda junto con sus EAN de referencia. Después de comprobar el extractor principal, el validador ejecuta `extraer_producto(url, html)` sobre esas muestras ya descargadas y mide cuántas producen un producto válido y cuántas recuperan el EAN esperado.

- El laboratorio no realiza requests adicionales, no inicia otro crawler y no consume llamadas ni tokens de Gemini.
- El HTML crudo se mantiene en una clave interna de la radiografía que el compactador de prompts no admite. Tampoco se incluye en la medición de tamaño del prompt.
- El resultado es diagnóstico y se muestra en los logs y en el resultado de validación. Una variación entre fichas no provoca por sí sola el rechazo del scraper: el smoke-test principal, la validación GS1, la calidad semántica, la paginación y el mínimo de **10 productos válidos** siguen siendo los gates de aprobación.
- Las fichas no descargadas o sin EAN de referencia no se presentan como coincidencias de EAN; el porcentaje de coincidencia usa únicamente las muestras con un EAN GS1 de referencia válido.

### Diagnóstico de sitemaps y colas vacías

El runner también conserva hasta dos sitemaps XML ya descargados (incluidos `.xml.gz` cuando el contenido puede descomprimirse) como evidencia de diagnóstico. Registra si la respuesta es `sitemapindex` o `urlset`, cuántos elementos `loc` contiene y ejemplos de sus destinos. Esta evidencia se entrega al diagnóstico de reparación sin realizar requests adicionales. La generación exige recorrido recursivo, namespaces XML, comparación de host normalizada (con o sin `www.`) y límites de profundidad/cantidad.

La telemetría distingue una deque realmente vacía de una deque que contiene elementos que no son URLs. Antes ambas situaciones se contabilizaban como `deques_no_url`, lo que podía etiquetar incorrectamente como cola mal formada un scraper cuyas muestras ya estaban visitadas y cuyo sitemap no aportó URLs nuevas.

La cola de navegación aplica prioridad global **solo a rutas con gramática explícita de ficha**: `/producto/<slug>`, `/product/<slug>`, `/articulo/<slug>`, `/item/<slug>`, `/shop/product/<slug>`, `/tienda/producto/<slug>`, rutas `/p/<slug>/<UUID-o-ID-de-al-menos-5-dígitos>` y rutas `/p/item-<ID>` con al menos cinco dígitos. Si un scraper agrega una de esas URLs con `append()`, el ejecutor la promueve al frente; cuando la cola pendiente está llena, desplaza primero URLs de navegación de menor prioridad.

Las rutas `/p/<slug>` y `/p/<slug>-<número>` quedan clasificadas como **ambiguas** y siguen en orden FIFO, salvo indicadores explícitos como `/p/item-12345`, `/p/producto-<slug>-12345` o un ID numérico/UUID en el último segmento. También quedan ambiguas `/shop/<slug>`, `/tienda/<slug>`, `/productos/<slug>` y los slugs largos en raíz; no se adelantan ni se descartan. Las señales de navegación institucional (por ejemplo, sucursales u obras sociales) y de categoría/catálogo (por ejemplo, venta libre o productos para una categoría) se clasifican por separado. El objetivo es que una ruta dudosa nunca desplace fichas verificables ni agote primero la ventana de smoke-test. El presupuesto de URLs únicas vistas (20.000) sigue siendo independiente del límite de pendientes del smoke-test (3.000).

Esta clasificación solo ordena la navegación: no convierte una URL en producto válido ni relaja GS1, calidad semántica o el mínimo de 10 productos para aprobar. La captura de fichas excluye expresamente rutas institucionales, categorías y patrones ambiguos; además exige JSON-LD Product, microdata, metadatos de producto, GTIN itemprop, o una ruta explícita acompañada por H1 y EAN. Un EAN visible en una grilla no alcanza para etiquetar la página como ficha candidata.

La extracción generada debe contemplar que JSON-LD puede publicar `gtin` como una lista o como varios códigos separados por coma. Cada GTIN se divide y valida por separado; cuando corresponda, se devuelve un registro por EAN/variante. El campo `sku` nunca se usa como EAN ni como fallback, aunque sea numérico o supere el checksum: el EAN debe estar identificado explícitamente como GTIN/barcode en la ficha. El análisis estático del scraper también rechaza asignaciones directas o aliases que alimenten `ean/gtin` desde SKU, tanto en generación como en reparación.

Cuando una ficha expone el mismo EAN en varias fuentes, el extractor debe combinar la evidencia por EAN antes de deduplicar y dar prioridad a `Product.category`/`BreadcrumbList` estructurados sobre objetos JavaScript opacos. Las rutas de categoría se descomponen en niveles inmediatos (`A > B > C` produce `cat1=A`, `cat2=B`); no se copia la ruta completa en ambos campos ni se deja que un fallback incompleto bloquee una jerarquía más sólida. Para marca, el prompt y las reparaciones buscan fuentes explícitas del producto (`Product.brand/manufacturer`, microdata, meta y especificaciones rotuladas); nunca infieren la marca desde el título, el comercio o el SKU.

La validación semántica también excluye el breadcrumb terminal cuando coincide con `Product.name` o el H1. Si la tienda tiene una sola categoría real, esa categoría puede repetirse en cat1/cat2; el nombre del producto no puede rellenar artificialmente el segundo nivel.

Los errores HTTP temporales del comercio (429 y respuestas gateway 502/503/504) se difieren con espera incremental y no consumen los tres intentos que llevan a cuarentena. Si el crawl confirma acceso HTTP restringido o rutas no disponibles, se omite la segunda llamada de reparación Gemini del mismo ciclo: cambiar selectores no corrige una respuesta que el sitio no entrega. Si no hay fichas HTML pero sí un sitemap XML capturado, el Guardián puede proponer una reparación limitada al descubrimiento; antes de aplicarla ejecuta el helper del scraper contra el XML guardado con la red deshabilitada y exige URLs del mismo host. Esa reparación conserva `urls_visitadas` para no provocar un recrawl integral.

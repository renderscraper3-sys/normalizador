# Scraper y Normalizador Cloud (NO-VTEX)

Pipeline en Python para descubrir tiendas online, inspeccionar páginas de productos, generar scrapers específicos con Gemini, validarlos contra datos reales y ejecutarlos en paralelo. Los productos extraídos se guardan primero en SQLite y luego se sincronizan con Supabase. El sistema conserva progreso y patrones de aprendizaje entre ejecuciones y puede recuperarse de fallos mediante un supervisor.

> **Alcance:** el flujo principal de este repositorio está orientado a tiendas **NO-VTEX**. La entrada contiene tiendas y URLs de muestra con EAN previamente verificados. Las tiendas VTEX se excluyen durante el triaje.

---

## Índice

- [Características](#características)
- [Arquitectura](#arquitectura)
- [Flujo de ejecución](#flujo-de-ejecución)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Requisitos](#requisitos)
- [Instalación](#instalación)
- [Configuración y secretos](#configuración-y-secretos)
- [Ejecución local](#ejecución-local)
- [Ejecución en GitHub Actions](#ejecución-en-github-actions)
- [Datos y persistencia](#datos-y-persistencia)
- [Integraciones y autenticación](#integraciones-y-autenticación)
- [Validaciones y reglas de extracción](#validaciones-y-reglas-de-extracción)
- [Supervisión, recuperación y cierre cloud](#supervisión-recuperación-y-cierre-cloud)
- [Pruebas](#pruebas)
- [Solución de problemas](#solución-de-problemas)
- [Seguridad](#seguridad)
- [Limitaciones y consideraciones](#limitaciones-y-consideraciones)

---

## Características

1. **Triaje de tiendas:** agrupa URLs por dominio, excluye plataformas VTEX y dominios no deseados, y prioriza tiendas según muestras EAN, plataforma, rubro y experiencia previa.
2. **Radiografía de páginas:** descarga páginas de muestra y recopila JSON-LD, meta tags, breadcrumbs, encabezados, nodos HTML candidatos, contexto alrededor del EAN, enlaces internos y pistas de sitemap.
3. **Generación asistida por IA:** utiliza Google Gemini para producir código Python específico para cada tienda.
4. **Pool de claves Gemini:** detecta varias claves de API, ordena su uso, aplica cooldown ante límites y errores temporales, y mantiene caché temporal de respuestas.
5. **Validación previa:** comprueba sintaxis, función de extracción, EAN GS1, campos obligatorios, ausencia de marcas/categorías inválidas y soporte de paginación. Ejecuta una prueba real con un mínimo de 10 productos válidos.
6. **Scraping concurrente:** ejecuta scrapers independientes como subprocesos, con límite de concurrencia y cola de pendientes.
7. **Persistencia local:** cada tienda mantiene una base SQLite propia y archivos de progreso/reportes.
8. **Sincronización cloud:** sube productos, estados y código de scrapers a Supabase.
9. **Memoria evolutiva:** conserva patrones exitosos, anti-patrones y parámetros de URL que deben ignorarse.
10. **Supervisor y auditor:** detectan incidentes, reintentan, solicitan reparaciones a Gemini y pueden reiniciar el worker.
11. **Notificaciones:** envía eventos relevantes a Telegram.
12. **Cierre preventivo:** antes de alcanzar el límite de ejecución cloud, detiene procesos, reencola tiendas pendientes y sincroniza datos.

## Arquitectura

El proyecto se organiza en cinco capas:

| Capa | Módulos | Responsabilidad |
|---|---|---|
| Configuración | `config.py` | Variables de entorno, modelos, límites, nombres de tablas y rutas. |
| Descubrimiento y generación | `generador/` | Triaje, radiografía, generación de código y validación de scrapers. |
| Orquestación | `generar_scrapers_no_vtex.py`, `supervisor_guardian.py` | Coordinar generación, ejecución, supervisión y recuperación. |
| Servicios compartidos | `core/` | Gemini, Supabase, Telegram, procesos, progreso y reloj cloud. |
| Scrapers generados | `scrapers_generados/` (creado en ejecución) | Código ejecutable, bases SQLite y logs por tienda. |

### Diagrama general

```mermaid
flowchart TD
    A[Entrada: URLs con EAN verificado] --> B[Triaje de tiendas NO-VTEX]
    B --> C[Radiografía HTML / JSON-LD / sitemap]
    C --> D[Memoria evolutiva + prompt]
    D --> E[Pool de claves Gemini]
    E --> F[Generación de scraper Python]
    F --> G[Validación de código y extracción]
    G -->|No válido| H[Reintento con feedback]
    H --> E
    G -->|Incidente| I[Supervisor Guardián]
    I --> J[Gemini: diagnóstico y reparación]
    J --> F
    G -->|Válido: mínimo 10 productos| K[Promoción y ejecución]
    K --> L[Subprocesos concurrentes]
    L --> M[SQLite por tienda]
    M --> N[Sincronización Supabase]
    I --> O[Auditor vivo / watchdog]
    O --> I
    I --> P[Telegram: alertas y resumen]
```

## Flujo de ejecución

### 1. Preparación de la entrada

El generador busca `urls_con_ean_verificado.json` en el directorio de trabajo o en la ruta relativa configurada en el código. Como alternativa, intenta recuperar el objeto `urls_con_ean_verificado` desde la tabla de estado de Supabase.

La estructura esperada contiene principalmente:

- `tiendas_agrupadas`: tiendas agrupadas por dominio.
- `dominio`: dominio de la tienda.
- `plataforma`: plataforma detectada.
- `urls_muestra`: URLs de producto con EAN y datos de referencia.

También puede normalizar listas bajo las claves `urls`, `resultados` o `items`.

### 2. Triaje

`generador/triaje.py` consolida las entradas por dominio y elimina las tiendas identificadas como VTEX. El puntaje de conveniencia considera, entre otros factores:

- Dominio argentino (.ar).
- Cantidad de URLs de muestra con EAN.
- Historial de éxitos para la plataforma.
- Rubros de interés comercial.

Se excluyen dominios bloqueados, determinados TLD extranjeros y tiendas ya completadas, saltadas o descartadas. Las candidatas se procesan de mayor a menor puntaje.

### 3. Radiografía

`generador/radiografia.py` descarga una URL representativa y reúne señales para que Gemini entienda cómo está construida la tienda:

- JSON-LD / Schema.org.
- Meta tags relevantes.
- Breadcrumbs y navegación.
- H1 y nodos HTML candidatos.
- Fragmentos HTML alrededor del EAN conocido.
- Enlaces internos.
- Información disponible de sitemap.

Los sensores evolutivos permiten ajustar qué señales se buscan y qué parámetros de URL se consideran basura.

### 4. Síntesis del scraper

`generador/sintetizador.py` construye un prompt con las reglas de extracción, la radiografía, los patrones exitosos y los anti-patrones. La respuesta de Gemini debe incluir estrategia, análisis y código delimitados por marcadores.

El código se limpia y compila antes de guardarse. El contrato esperado incluye:

- Función `extraer_producto(url, html)`.
- Extracción de EAN real desde el contenido de la tienda.
- Nombre, marca, categoría principal y subcategoría.
- Soporte de una o varias variantes de producto.
- Persistencia SQLite y argumentos CLI compatibles.
- Paginación y exploración de sitemaps/enlaces.

### 5. Validación

`generador/validador.py` verifica que el scraper:

- Importe correctamente y exponga `extraer_producto`.
- Extraiga al menos un producto válido de la página de muestra.
- No fabrique EAN.
- Tenga soporte de paginación y separación de cola prioritaria/secundaria.
- Pueda ejecutar una prueba real y guardar al menos **10 productos válidos** en SQLite dentro del timeout configurado.

Un scraper que no supera la validación no se incorpora a la ejecución normal. El generador puede intentar producirlo nuevamente con el error y los logs anteriores como feedback.

### 6. Ejecución concurrente

Una vez validado, el scraper se promueve y se lanza como subproceso independiente. `core/procesos.py` administra:

- Máximo de procesos simultáneos.
- Cola de tiendas pendientes.
- PID de procesos activos.
- Logs por tienda.
- Detención de procesos y grupos de procesos.

Cada scraper recibe su propia ruta SQLite mediante `--db`.

### 7. Sincronización

`core/supabase_sync.py` lee productos pendientes de las bases locales, valida EAN y campos requeridos, y realiza upsert por EAN en Supabase. También sincroniza el estado del pipeline y respalda/restaura los scrapers generados.

### 8. Supervisión y reparación

`supervisor_guardian.py` ejecuta el worker, consume sus logs y vigila su actividad. Ante incidentes de scraping, prepara contexto (error, logs, radiografía y código) y solicita a Gemini un plan de reparación. Las soluciones aceptadas se aplican y se registra el aprendizaje asociado.

---

## Estructura del repositorio

```text
.
├── .github/
│   └── workflows/
│       ├── pipeline_cloud.yml
│       └── test_pipeline.yml
├── core/
│   ├── gemini_pool.py
│   ├── memoria_evolutiva.py
│   ├── procesos.py
│   ├── supabase_sync.py
│   ├── telegram_notifier.py
│   └── tiempo_cloud.py
├── generador/
│   ├── radiografia.py
│   ├── sintetizador.py
│   ├── triaje.py
│   └── validador.py
├── supervisor/
│   ├── auditor_vivo.py
│   ├── chat_ui.py
│   └── reparador.py
├── config.py
├── extractor_base.py
├── generar_scrapers_no_vtex.py
├── supervisor_guardian.py
├── test_cloud_pipeline.py
├── requirements.txt
├── urls_con_ean_verificado.json
└── urls_verificadas.txt
```

Los directorios `scrapers_generados/` y `.backups/`, así como varios archivos de progreso, se crean o utilizan durante la ejecución y no forman parte necesariamente del checkout inicial.

### Responsabilidad de los módulos

- **`config.py`:** carga `.env`, detecta modo cloud, define modelos Gemini, claves de integración, límites de tiempo/concurrencia y rutas.
- **`core/gemini_pool.py`:** descubrimiento y rotación de claves, cooldown, reintentos, caché y estadísticas de tokens.
- **`core/supabase_sync.py`:** cliente Supabase, sincronización de productos SQLite, persistencia de estado y respaldo/restauración de código.
- **`core/memoria_evolutiva.py`:** progreso, patrones y sensores locales/remotos; escritura JSON atómica y fusión de memoria.
- **`core/procesos.py`:** lanzamiento, seguimiento, cola y terminación de scrapers.
- **`core/telegram_notifier.py`:** notificaciones mediante Bot API.
- **`core/tiempo_cloud.py`:** cronómetro y umbral de cierre preventivo.
- **`generador/triaje.py`:** normalización, filtrado y ordenamiento de tiendas.
- **`generador/radiografia.py`:** inspección de páginas y señales de extracción.
- **`generador/sintetizador.py`:** prompt y generación del código de scraping.
- **`generador/validador.py`:** pruebas de extracción, EAN, campos, SQLite y paginación.
- **`supervisor_guardian.py`:** proceso supervisor principal y recuperación.
- **`supervisor/auditor_vivo.py`:** auditoría continua y detección de anomalías.
- **`supervisor/reparador.py`:** interpretación de incidentes y aplicación de reparaciones propuestas.
- **`supervisor/chat_ui.py`:** interfaz de supervisión interactiva cuando el entorno permite abrirla.
- **`generar_scrapers_no_vtex.py`:** worker de generación, validación y lanzamiento.
- **`extractor_base.py`:** extractor/descubridor base que produce la entrada de URLs con EAN verificado.
- **`test_cloud_pipeline.py`:** prueba controlada de red, Gemini, Supabase y Telegram.

---

## Requisitos

- Python **3.11** (es la versión configurada en GitHub Actions).
- Acceso de red a las tiendas que se desean inspeccionar.
- Proyecto de Google AI Studio / Gemini con una o más API keys.
- Proyecto Supabase y tablas compatibles con las operaciones del código.
- Bot de Telegram y chat de destino, si se desean notificaciones.
- GitHub Actions habilitado para ejecutar los workflows cloud.

Dependencias declaradas en `requirements.txt`:

- `google-genai`
- `supabase`
- `requests`
- `beautifulsoup4`
- `pydantic`
- `python-dotenv`

## Instalación

Clonar el repositorio:

```bash
git clone https://github.com/nehuenaguirre1997-blip/scraper-normalizador-cloud-test.git
cd scraper-normalizador-cloud-test
```

Crear y activar un entorno virtual:

```bash
python -m venv .venv
```

Linux/macOS:

```bash
source .venv/bin/activate
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
```

Instalar dependencias:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Crear un archivo `.env` en la raíz con las variables necesarias (ver la siguiente sección). El archivo está excluido por `.gitignore`.

## Configuración y secretos

El entorno de pruebas apunta por defecto al proyecto nuevo `grehiohdpbtjdfdffxhg`. La credencial nunca se guarda en el repositorio.

Variables requeridas:
- `SUPABASE_URL=https://grehiohdpbtjdfdffxhg.supabase.co`
- `SUPABASE_SERVICE_ROLE_KEY`: clave secreta del proyecto nuevo. No usar la clave de la base vieja ni publicarla en el frontend.
- `GEMINI_API_KEY`: clave de Google AI Studio.
- Opcionales: `GEMINI_API_KEY_2` ... `GEMINI_API_KEY_6`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_TEST_CHAT_ID`.

En GitHub, cargar `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` y `GEMINI_API_KEY` en Settings → Secrets and variables → Actions. El workflow ya referencia esos nombres. Para ejecución local, definirlos en un archivo `.env` no versionado.

La base nueva requiere la migración `sql/migracion_motor_semantico.sql`; la migración crea tablas de productos, observaciones, estado, scrapers, auditoría y memoria semántica de forma aditiva. Las tablas tienen RLS y el acceso de escritura queda reservado a `service_role`. La base vieja es solo referencia de lectura y no forma parte de la configuración del proyecto.



La configuración se centraliza en `config.py`, que ejecuta `load_dotenv()`. Las variables de entorno tienen prioridad sobre los valores por defecto.

### Variables principales

| Variable | Uso | Valor por defecto / requisito |
|---|---|---|
| `GEMINI_API_KEY` | Clave primaria de Gemini. | Necesaria para generación/reparación. |
| `GEMINI_API_KEY_2` … `GEMINI_API_KEY_6` | Claves adicionales para el pool cloud. | Opcionales. |
| `GEMINI_API_KEYS` | Claves adicionales separadas por coma, punto y coma o espacios. | Opcional; implementada en el pool. |
| `GEMINI_MODEL` | Modelo preferido. | `gemini-3.5-flash-lite`. |
| `TIMEOUT_GEMINI_SEG` | Timeout de consulta Gemini. | 45 segundos. |
| `SUPABASE_URL` | URL del proyecto Supabase. | Necesaria para sincronización. |
| `SUPABASE_KEY` | Clave API heredada; se usa solo si falta `SUPABASE_SERVICE_ROLE_KEY`. | Opcional; fallback de compatibilidad. |
| `SUPABASE_SERVICE_ROLE_KEY` | Credencial de servidor del proyecto nuevo, prioritaria sobre `SUPABASE_KEY`. | Requerida para sincronizar y escribir auditorías; tratar como secreto privilegiado. |
| `SUPABASE_TABLA_PRODUCTOS` | Tabla destino de productos. | `productos`. |
| `SUPABASE_TABLA_ESTADO` | Tabla de estado/progreso. | `pipeline_estado`. |
| `SUPABASE_BATCH_SIZE` | Filas procesadas por lote SQLite. | 60. |
| `TELEGRAM_BOT_TOKEN` | Token del bot de Telegram. | Opcional para notificaciones. |
| `TELEGRAM_CHAT_ID` | Chat de destino general. | Opcional. |
| `TELEGRAM_TEST_CHAT_ID` | Chat de pruebas; tiene prioridad sobre el general. | Opcional. |
| `MODO_CLOUD` | Fuerza el modo cloud si vale `1`. | `0`. |
| `MAX_RUNTIME_MIN` | Duración máxima antes del cierre preventivo. | 335 en cloud detectado; 0 en local. |
| `MARGEN_CIERRE_SEG` | Margen para iniciar cierre y sincronización. | 480 segundos. |
| `MAX_PROCESOS_SIMULTANEOS` | Máximo de scrapers paralelos. | 6 en cloud; 10 local. |
| `INTERVALO_AUDITORIA_VIVA_SEG` | Intervalo del auditor. | 90 segundos. |

`EN_CLOUD` se activa si `GITHUB_ACTIONS=true` o `MODO_CLOUD=1`.

### Ejemplo de archivo .env

```dotenv
GEMINI_API_KEY=tu_clave_gemini
GEMINI_API_KEY_2=
GEMINI_MODEL=gemini-3.5-flash-lite

SUPABASE_URL=https://TU_PROYECTO.supabase.co
SUPABASE_KEY=tu_clave_supabase

TELEGRAM_BOT_TOKEN=tu_token_de_bot
TELEGRAM_CHAT_ID=tu_chat_id
TELEGRAM_TEST_CHAT_ID=

# Ajustes locales opcionales
MAX_PROCESOS_SIMULTANEOS=10
MAX_RUNTIME_MIN=0
```

No copies literalmente valores de ejemplo. No subas el archivo `.env` al repositorio.

### GitHub Secrets

Para el workflow principal, crear en **Settings → Secrets and variables → Actions** los siguientes repository secrets:

- `GEMINI_API_KEY`
- `GEMINI_API_KEY_2` … `GEMINI_API_KEY_6` (si se utilizan)
- `SUPABASE_URL`
- `SUPABASE_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_TEST_CHAT_ID`

El workflow de prueba también lee `GEMINI_API_KEY`, `SUPABASE_URL`, `SUPABASE_KEY`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_TEST_CHAT_ID` como variables obligatorias del entorno.

---

## Ejecución local

### Ejecutar el worker de generación

```bash
python generar_scrapers_no_vtex.py
```

En modo interactivo pregunta cuántas tiendas pendientes procesar. Para procesar automáticamente todas las candidatas:

```bash
python generar_scrapers_no_vtex.py --auto
```

### Ejecutar el supervisor

```bash
python supervisor_guardian.py
```

El supervisor inicia el worker en modo automático, restaura scrapers respaldados en Supabase, gestiona subprocesos, lanza el auditor y atiende incidentes. En entornos compatibles también puede abrir la interfaz de chat de supervisión.

### Ejecutar un scraper generado

Los scrapers se guardan en `scrapers_generados/`. El contrato del generador contempla:

```bash
python scrapers_generados/scraper_DOMINIO.py --max-productos 10 --db scrapers_generados/test_DOMINIO.db
```

`--max-productos 0` representa ejecución sin límite explícito de productos para el scraper generado. Los argumentos concretos dependen del código generado y validado.

---

## Ejecución en GitHub Actions

### Pipeline principal

Workflow: `.github/workflows/pipeline_cloud.yml`

Se ejecuta manualmente desde **Actions → Pipeline Scraping y Normalizacion Cloud → Run workflow**. El job:

1. Clona el repositorio.
2. Restaura/cachea bases SQLite de scrapers cuando hay una clave compatible.
3. Configura Python 3.11.
4. Instala `requirements.txt`.
5. Inyecta secretos como variables de entorno.
6. Ejecuta `python supervisor_guardian.py`.

El workflow configura `MODO_CLOUD=1`, `MAX_RUNTIME_MIN=15` y `MARGEN_CIERRE_SEG=120`. Aunque el código de configuración tiene un valor predeterminado cloud de 335 minutos, el workflow lo sobrescribe explícitamente a 15 minutos. El job tiene `timeout-minutes: 20` y ejecuta primero las pruebas unitarias de protección del cierre (`python -m unittest discover -s tests -v`).

La concurrencia está agrupada como `pipeline-no-vtex-cloud-v2` y `cancel-in-progress: false`. El sufijo v2 separa las nuevas ejecuciones de una posible corrida antigua que haya quedado reteniendo el grupo anterior.

### Workflow de prueba

Workflow: `.github/workflows/test_pipeline.yml`

También es manual. Permite indicar:

- `url_objetivo`: URL de prueba de conectividad (por defecto `https://httpbin.org/get`).
- `max_items`: máximo de elementos de muestra (por defecto 5).

Ejecuta `test_cloud_pipeline.py` y comprueba el recorrido de prueba de red, validación EAN, Gemini, upsert en `productos_test` y notificación Telegram. La prueba utiliza un conjunto de productos de muestra incluido en el propio script; la URL objetivo se usa para comprobar conectividad, no para extraer esos productos.

---

## Watchdog de GitHub Actions desde Google Apps Script

El código actualizado del watchdog se encuentra en `ops/mantenerPipelineCloudActivo.gs`. Este archivo debe copiarse al proyecto de Google Apps Script que contiene el trigger; **subirlo al repositorio no actualiza automáticamente el proyecto de Apps Script**.

### Propiedades del proyecto Apps Script

Configurar en **Project Settings → Script Properties**:

| Propiedad | Obligatoria | Uso |
|---|---:|---|
| `GITHUB_PAT` | Sí | Token GitHub con permiso **Actions: Read and write** para este repositorio. |
| `GEMINI_API_KEY` | No | Habilita el diagnóstico explicativo de Gemini cuando una ejecución está estancada. |
| `GEMINI_MODEL` | No | Modelo Gemini; por defecto `gemini-3.5-flash-lite`. |
| `TELEGRAM_BOT_TOKEN` | No | Bot para alertas del watchdog. |
| `TELEGRAM_TEST_CHAT_ID` | No | Chat preferido para alertas; fallback: `TELEGRAM_CHAT_ID`. |

No escribir estos valores directamente en el código ni en el repositorio. Para un fine-grained PAT, habilitar Actions con acceso de lectura y escritura. Para un token clásico, verificar los scopes requeridos por la API de Actions y workflow dispatch.

### Activación

1. Copiar el contenido de `ops/mantenerPipelineCloudActivo.gs` al editor del proyecto Apps Script.
2. Configurar las Script Properties anteriores.
3. Ejecutar manualmente `mantenerPipelineCloudActivo` una vez y autorizar los permisos solicitados.
4. Ejecutar `activarVigilanciaCada5Min` una sola vez para crear el trigger periódico.

`activarVigilanciaCada15Min` se mantiene como alias compatible y también instala el trigger recomendado de 5 minutos. `pausarVigilancia` elimina solamente triggers asociados a `mantenerPipelineCloudActivo`, sin borrar otros triggers del proyecto.

### Política de recuperación

- Una corrida en `queued`, `requested` o `pending` durante 30 minutos se considera estancada.
- Una corrida `in_progress` que supere 25 minutos se considera estancada; el workflow tiene un límite de job de 20 minutos.
- Las corridas `waiting` se notifican luego de 90 minutos, pero no se cancelan automáticamente porque podrían requerir aprobación.
- El watchdog intenta primero la cancelación normal y recurre a `force-cancel` solo si la corrida no termina; verifica el estado terminal antes de disparar otra ejecución.
- Se permiten como máximo dos recuperaciones automáticas por ventana de seis horas. Si se supera el límite, el sistema se detiene y notifica para evitar un bucle de cancelaciones y reintentos.
- El disyuntor detiene nuevos dispatch cuando las últimas tres corridas fallan en menos de 120 segundos.
- Gemini recibe únicamente metadatos no secretos de la ejecución y aporta diagnóstico; no decide ni ejecuta operaciones destructivas.

### Diagnóstico y autorreparación en Python

El supervisor ya utiliza Gemini a través de `core/gemini_pool.py` y `supervisor/reparador.py` para analizar fallos de scraping, logs, radiografías y anomalías detectadas por `supervisor/auditor_vivo.py`. Las reparaciones de scrapers siguen sujetas a validación. El watchdog externo cubre un caso diferente: una corrida de GitHub que todavía no obtuvo runner y, por lo tanto, no puede ejecutar el diagnóstico Python.

## Datos y persistencia

### Archivos locales

| Archivo / ruta | Propósito |
|---|---|
| `urls_con_ean_verificado.json` | Entrada de tiendas y URLs de muestra. |
| `urls_verificadas.txt` | Lista de URLs verificadas generada por el extractor base. |
| `progreso_scrapers.json` | Tiendas completadas, saltadas, descartadas y cola. |
| `reporte_scrapers_no_vtex.json` | Reporte de scrapers generados y resultados. |
| `memoria_patrones.json` | Patrones exitosos, anti-patrones y reglas evolutivas. |
| `sensores_radiografia.json` | Señales y parámetros detectados para la radiografía. |
| `ultimo_incidente.json` | Contexto del último incidente escalado al Guardián. |
| `estado_auditoria_viva.json` | Estado de la auditoría continua. |
| `scrapers_generados/datos_*.db` | Base SQLite por tienda. |
| `scrapers_generados/scraper_*.py` | Código generado por tienda. |
| `scrapers_generados/log_*.txt` | Log individual del scraper. |

### Tablas Supabase utilizadas

El código espera que existan tablas y columnas compatibles con estas operaciones:

- **`productos`** (configurable): upsert de productos por `ean`. Campos escritos: `ean`, `nombre`, `marca`, `cat1`, `cat2`, `precio`, `url`, `tienda`, `scraped_at`, `auditado`.
- **`pipeline_estado`** (configurable): estado JSON almacenado por `clave`, con `payload` y `updated_at`. Claves usadas incluyen `progreso_scrapers`, `memoria_patrones`, `sensores_radiografia` y `urls_con_ean_verificado`.
- **`scrapers_codigo`**: respaldo de código generado, con `archivo`, `codigo` y `updated_at`.
- **`productos_test`**: tabla independiente usada por el workflow de prueba; requiere `ean` como clave primaria o restricción unique y columnas compatibles con los productos normalizados.

Este README describe las operaciones que hace el cliente; no reemplaza las migraciones o el esquema SQL de tu proyecto Supabase. Verifica que los tipos, restricciones únicas y políticas RLS sean compatibles antes de ejecutar.

### SQLite por tienda

El validador espera una tabla `productos` con columnas:

`ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT`.

El sincronizador agrega `sincronizado_supabase` si todavía no existe. Los productos se leen por lotes y se marcan sincronizados después del procesamiento local.

---

## Integraciones y autenticación

Este repositorio **no implementa un sistema de autenticación de usuarios de una aplicación web**. No se observan endpoints de login, registro, sesiones de usuario, JWT propios, cookies de sesión ni middleware de autorización para usuarios finales. La autenticación presente es la de servicios externos mediante credenciales de API.

### Gemini

- El pool lee `GEMINI_API_KEY`, `GEMINI_API_KEY_2`, etc., y también la lista `GEMINI_API_KEYS`.
- Ordena las claves por índice y elimina duplicados.
- Crea un cliente `genai.Client(api_key=...)` para la solicitud.
- Ante respuestas 429 / `RESOURCE_EXHAUSTED`, aplica un cooldown temporal a esa clave.
- Ante 503 / `UNAVAILABLE`, reintenta y puede poner la clave en cooldown.
- La respuesta se cachea en memoria por hash del prompt durante el TTL configurado.
- No se persisten las claves ni se generan tokens de usuario en el proyecto.

### Supabase

- Se crea un cliente con `create_client(SUPABASE_URL, SUPABASE_KEY)`.
- La configuración acepta `SUPABASE_KEY` o, como alternativa, `SUPABASE_SERVICE_ROLE_KEY`.
- El script de prueba documenta expresamente el uso de una service-role key.
- El código no implementa un flujo OAuth ni obtiene tokens de sesión de usuarios. La biblioteca Supabase gestiona las credenciales/tokens de acceso al servicio a partir de la clave configurada.

**Importante:** una service-role key es privilegiada y puede omitir controles RLS según la configuración de Supabase. Debe permanecer exclusivamente en secretos del servidor/CI y nunca exponerse en frontend, logs o repositorios públicos. Si se usa una clave anon/publishable, las políticas RLS deben permitir explícitamente las operaciones necesarias.

### Telegram

- Se usa `TELEGRAM_BOT_TOKEN` para llamar al endpoint Bot API `sendMessage`.
- El identificador de chat se toma de `TELEGRAM_TEST_CHAT_ID` si está definido; en caso contrario, de `TELEGRAM_CHAT_ID`.
- El token forma parte de la URL de la API de Telegram; por eso no deben registrarse URLs completas ni imprimirse el token.
- No hay login de usuarios de Telegram ni gestión de sesiones: el bot envía mensajes al chat configurado.

### GitHub Actions

- Los secretos se inyectan en el entorno del proceso durante el job.
- `actions/checkout@v4` usa el mecanismo de autenticación de GitHub Actions para descargar el repositorio. El workflow no configura un token propio de aplicación para los servicios de este pipeline.
- No se implementa autenticación de usuarios contra GitHub desde el código Python.

### Flujo resumido de credenciales

```mermaid
flowchart LR
    A[GitHub Actions Secrets o .env local] --> B[Variables de entorno]
    B --> C[config.py]
    C --> D[Pool Gemini]
    C --> E[Cliente Supabase]
    C --> F[Notificador Telegram]
    D --> G[API Gemini]
    E --> H[Proyecto Supabase]
    F --> I[Telegram Bot API]
```

---

## Validaciones y reglas de extracción

### EAN GS1

El validador acepta códigos numéricos de 8, 12, 13 o 14 dígitos y verifica el dígito de control mediante GS1 Módulo 10. Descarta códigos internos/de balanza dentro de los rangos configurados (por ejemplo, prefijos 20–29 para EAN-13 y ciertos EAN-8/12 que comienzan con 2).

**No se deben inventar EAN ni derivarlos de SKU, IDs internos o URLs.** El EAN debe estar presente en los datos reales de la tienda.

### Campos requeridos

Para que un producto sea válido se requieren:

- `ean`
- `nombre`
- `marca`
- `cat1`
- `cat2`

Se descartan valores vacíos y categorías de navegación como `Inicio`, `Home`, `Tienda`, `Productos`, `Catálogo`, `General` y equivalentes. Si hay categoría principal válida pero falta subcategoría, se utiliza la principal como segundo nivel.

### Paginación y cobertura

El generador exige señales de paginación en el código y una estrategia que priorice URLs de fichas conocidas frente a enlaces secundarios. Las reglas del prompt incluyen exploración de sitemaps, categorías, subcategorías y marcas, normalización de parámetros de tracking y límites de seguridad para evitar crawling infinito.

El prompt también exige un mecanismo de corte ante muchas páginas visitadas sin productos guardados.

---

## Supervisión, recuperación y cierre cloud

- **Watchdog del worker:** reinicia el worker si deja de emitir actividad durante el umbral configurado.
- **Auditor vivo:** ejecuta en un hilo separado y puede solicitar reinicios o acciones de supervisión.
- **Reparación con Gemini:** ante fallos, el Guardián envía el error, logs, radiografía y parte del código para generar una solución.
- **Límites de reintentos:** el supervisor evita insistir indefinidamente sobre una tienda que no mejora y puede marcarla como saltada.
- **Persistencia:** el progreso se escribe localmente de forma atómica y se sincroniza con Supabase.
- **Cierre limpio:** reencola scrapers activos, detiene procesos, sincroniza SQLite, respalda el código y los estados, genera un resumen y notifica a Telegram.

Los scrapers se pueden retomar en una ejecución posterior siempre que sus bases y estado estén disponibles localmente o se puedan restaurar desde Supabase.

---

## Pruebas

### Prueba cloud integrada

Desde GitHub:

1. Abrir **Actions**.
2. Seleccionar **Test Scraper y Normalizador Cloud**.
3. Pulsar **Run workflow**.
4. Opcionalmente indicar `url_objetivo` y `max_items`.
5. Revisar los logs del job y el mensaje de Telegram.

La prueba filtra EAN inválidos, normaliza la muestra con Gemini, guarda el resultado en `productos_test` y notifica el resumen.

### Pruebas locales

No se declara un framework de testing (como pytest) en `requirements.txt`. El archivo `test_cloud_pipeline.py` es un script de integración que requiere variables de entorno y servicios externos; no es una suite unitaria aislada.

---

## Solución de problemas

| Síntoma | Causa probable | Qué revisar |
|---|---|---|
| No se detectan claves Gemini | Variables ausentes o vacías. | `GEMINI_API_KEY*`, GitHub Secrets y nombres exactos. |
| Errores 429 de Gemini | Cuota/rate limit agotado. | Cuotas del proyecto; pool y cooldown; distribuir carga entre claves legítimas. |
| Errores 503 / UNAVAILABLE | Indisponibilidad temporal del servicio. | Reintentos, modelo configurado y estado de Gemini. |
| No conecta con Supabase | URL/clave incorrectas o secretos ausentes. | `SUPABASE_URL`, `SUPABASE_KEY`, permisos y conectividad. |
| Upsert rechazado | Tabla, columnas o restricciones incompatibles. | Esquema de `productos` / `productos_test` y unique de `ean`. |
| No aparecen productos válidos | EAN ausente/inválido, marca o categorías basura. | HTML, JSON-LD, radiografía y diagnóstico SQLite. |
| Scraper falla por paginación | El código generado no cumple el contrato. | `verificar_soporte_paginacion` y prompt del sintetizador. |
| Worker se reinicia | Falta de latido, incidente o reinicio solicitado. | Logs de Guardián, auditor y worker. |
| Scraper no inicia | Código inexistente, proceso activo o límite alcanzado. | `scrapers_generados/`, PID y cola. |
| No llegan mensajes Telegram | Token/chat ID ausente o inválido. | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_TEST_CHAT_ID` / `TELEGRAM_CHAT_ID`. |
| No se reanuda el progreso | Estado cloud no disponible o DB no restaurada. | Tablas `pipeline_estado` / `scrapers_codigo`, secrets y cache del workflow. |

---

## Seguridad

- Mantener `.env` fuera del control de versiones. El repositorio ya lo incluye en `.gitignore`.
- Guardar claves de Gemini, Supabase y Telegram en GitHub Actions Secrets o en un gestor de secretos local.
- Nunca incluir secretos en prompts, código generado, archivos JSON de progreso, logs o reportes.
- No usar una service-role key en aplicaciones cliente. Restringirla al entorno de ejecución confiable.
- Configurar RLS y permisos mínimos en Supabase; verificar también qué tablas necesitan acceso privilegiado.
- Rotar inmediatamente cualquier clave que haya sido publicada accidentalmente y eliminarla del historial cuando corresponda.
- Limitar quién puede ejecutar workflows manuales, ya que pueden consumir cuotas y escribir en Supabase.
- Revisar el código generado antes de ejecutarlo en entornos sensibles. El scraper generado se ejecuta como subproceso con el mismo entorno de variables que hereda del worker; por tanto, no debe tratarse como código aislado o sandboxed.
- Respetar términos de uso, controles de acceso, límites de frecuencia y normativa aplicable de los sitios consultados.

## Limitaciones y consideraciones

1. El README documenta el comportamiento observado en el código del repositorio; no presupone que existan endpoints o mecanismos no implementados.
2. No hay autenticación de usuarios finales, gestión de roles, sesiones web ni JWT propios.
3. El pipeline principal necesita una fuente de entrada válida (`urls_con_ean_verificado.json` local o estado cloud).
4. La sincronización depende de que las tablas y columnas de Supabase coincidan con las operaciones realizadas por el cliente.
5. El workflow principal sobrescribe el límite cloud a 15 minutos, aunque `config.py` tenga un default general de 335 minutos.
6. La prueba cloud usa productos de muestra definidos en el código; la URL de entrada es una comprobación de conectividad, no una fuente real de catálogo.
7. La generación con IA puede producir código incorrecto. La validación reduce el riesgo, pero no equivale a una auditoría de seguridad completa.

---


## Aprendizaje evolutivo, archivo VTEX y rendimiento

### Archivo VTEX separado

El triaje conserva las tiendas y registros cuya plataforma es VTEX en urls_vtex_analisis.json. El archivo se sobrescribe atómicamente en cada triaje y contiene el indicador usable_en_scraping: false. Es material de consulta para análisis manual; el worker no lo utiliza como entrada. La fuente original urls_con_ean_verificado.json no se modifica ni se borran sus URLs. Además, se guarda en Supabase bajo la clave urls_vtex_analisis y se publica como artefacto de la corrida de GitHub Actions durante 30 días. El paso de artefacto se ejecuta después del supervisor.

### Cómo se construye el prompt de extracción

El prompt final de cada tienda se compone en este orden:

1. Contrato global de extracción: campos, EAN GS1 real, CLI/SQLite, paginación, sitemaps, cola priorizada, límites y comportamiento AIMD.
2. Memoria evolutiva: patrones validados de la plataforma, patrones globales, reglas preventivas, antipatrones y categorías de fallos recurrentes.
3. Sensores de radiografía: ponderaciones de keywords de EAN/marca/categoría, breadcrumbs, meta tags, límites de captura y fuentes que funcionaron para la plataforma.
4. Radiografía de la tienda: HTML y JSON-LD observados, nodos relevantes, evidencias de EAN, breadcrumbs, enlaces internos, sitemap y parámetros sospechosos.
5. Feedback del intento anterior y logs recientes, cuando se está corrigiendo una generación.

La caché del prompt incluye una huella SHA-256 del contenido completo. Una modificación de memoria, sensores o radiografía produce una clave distinta y evita reutilizar una respuesta vieja para la misma tienda/EAN.

### Cómo aprende el sistema

- Cada rechazo de validación se clasifica (por ejemplo PRIORITY_QUEUE, PAGINATION, EAN_NOT_FOUND, MISSING_BRAND, BAD_CATEGORY, SYNTAX, SQLITE o TIMEOUT) y se guarda con plataforma, frecuencia, fecha, dominio y prevención propuesta.
- Los fallos actualizan los sensores de forma acotada. Por ejemplo, fallos de marca elevan el peso de brand/marca/manufacturer; fallos de EAN amplían las palabras clave y la ventana de contexto; fallos de paginación elevan el presupuesto de enlaces internos, siempre con topes.
- Los scrapers validados actualizan patrones de extracción y registran qué fuentes de datos dieron resultado.
- La memoria local y la remota se fusionan por claves y patrones, sin reemplazar una lista de patrones de plataforma por otra incompleta. Los contadores se fusionan usando el máximo para evitar sumar dos veces el mismo respaldo.
- El reparador del Guardián recibe la misma memoria que el sintetizador. La clave de caché del reparador también incorpora una huella de memoria.
- Los fallos de sincronización de la memoria dejan un log interno con límite de frecuencia para que no pasen inadvertidos ni generen spam.

La memoria es una ayuda basada en evidencia histórica, no una garantía de que dos sitios con la misma plataforma tengan el mismo HTML. La radiografía actual de cada dominio sigue teniendo prioridad sobre un patrón viejo.

### Validador reforzado

- La comprobación de paginación/cola usa AST de Python para comprobar llamadas ejecutables y señales de paginación; no acepta un comentario que solo mencione appendleft() o append().
- Se exige la función extraer_producto.
- Cuando hay EAN de referencia, el scraper debe devolver exactamente ese EAN en la ficha examinada.
- La auditoría consulta exclusivamente el archivo indicado con --db; no puede tomar por error otra DB reciente del directorio.
- La salida de la ejecución de prueba se escribe en un archivo de log mientras se supervisa SQLite, evitando el bloqueo por un stdout=PIPE no drenado.
- La prueba mantiene los controles de EAN GS1, marca y categorías válidas, y exige al menos 10 productos válidos.

### Deadline cloud y auto-reinicio del Guardián

El inicio de la ventana de ejecución se persiste en la variable de entorno PIPELINE_START_EPOCH. Los procesos worker y los autoreinicios mediante os.execv heredan el mismo valor, por lo que reiniciar el Guardián no renueva los 15 minutos disponibles. Al alcanzarse el margen de cierre, el deadline tiene prioridad sobre cualquier autoreinicio del Guardián o del worker. Un autoreinicio del supervisor conserva los scrapers de background y sus PIDs registrados; no los mata solo por recargar el proceso supervisor.

El pool de Gemini utiliza el timeout HTTP del SDK directamente. No se envuelve la llamada síncrona en ThreadPoolExecutor, cuyo context manager podía esperar a que finalizara un hilo incluso después de vencer el timeout del Future.

### Logs internos por Telegram

El Guardián conserva los últimos mensajes de CMD/worker y, cada 300 segundos, combina esa salida con las últimas líneas de los logs de scrapers activos. Envía a Telegram un máximo de 10 líneas, con secretos conocidos redactados. Se requiere que TELEGRAM_BOT_TOKEN y TELEGRAM_TEST_CHAT_ID o TELEGRAM_CHAT_ID estén configurados en GitHub Secrets.

### Paralelismo y velocidad

La concurrencia cloud configurada pasa a 8 scrapers simultáneos (antes 6), con MAX_PROCESOS_SIMULTANEOS como variable de ajuste. Esto es un aumento moderado para tareas HTTP mayormente I/O-bound. No equivale a crear más procesos de generación Gemini: la generación/validación de tiendas sigue siendo secuencial, mientras que los scrapers ya promovidos descargan en background.

No se aumenta sin límite la concurrencia porque puede empeorar 429/403/503, consumo de memoria, escrituras SQLite y carga de los sitios de destino. Medir al menos dos o tres ejecuciones con 8 procesos y comparar productos nuevos/minuto, errores HTTP, tiempo de validación y memoria antes de subir más. La cola ahora conserva una tienda pendiente cuando falla un lanzamiento por carrera o por falta de slot.

### Pruebas automáticas nuevas

tests/test_evolution_learning.py cubre fusión de memoria por plataforma, clasificación de errores, archivo VTEX no ejecutable, validación AST, EAN GS1 y aislamiento de la DB de prueba. Se ejecuta con:

python -m unittest discover -s tests -v



## Separación de mercados comerciales

El pipeline mantiene el EAN como identificador del producto, pero clasifica el **mercado de la tienda de origen**. El prefijo GS1 no se utiliza para decidir en qué país se vende un producto.

### Reglas de clasificación

- Un dominio terminado en `.ar` se clasifica como Argentina (`AR`).
- Los TLD geográficos reconocidos (`.cl`, `.mx`, `.br`, `.uy`, `.es`, entre otros) se conservan como tiendas internacionales y no se ejecutan en el pipeline argentino.
- Los dominios genéricos (`.com`, `.net`, etc.) requieren una clasificación guardada o al menos dos evidencias independientes en el HTML, como moneda identificada, CUIT/RFC/RUT, teléfono internacional o cobertura de envíos.
- Un dominio genérico sin evidencia suficiente queda en revisión (`UNKNOWN`). El símbolo `# Scraper y Normalizador Cloud (NO-VTEX)

Pipeline en Python para descubrir tiendas online, inspeccionar páginas de productos, generar scrapers específicos con Gemini, validarlos contra datos reales y ejecutarlos en paralelo. Los productos extraídos se guardan primero en SQLite y luego se sincronizan con Supabase. El sistema conserva progreso y patrones de aprendizaje entre ejecuciones y puede recuperarse de fallos mediante un supervisor.

> **Alcance:** el flujo principal de este repositorio está orientado a tiendas **NO-VTEX**. La entrada contiene tiendas y URLs de muestra con EAN previamente verificados. Las tiendas VTEX se excluyen durante el triaje.

---

## Índice

- [Características](#características)
- [Arquitectura](#arquitectura)
- [Flujo de ejecución](#flujo-de-ejecución)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Requisitos](#requisitos)
- [Instalación](#instalación)
- [Configuración y secretos](#configuración-y-secretos)
- [Ejecución local](#ejecución-local)
- [Ejecución en GitHub Actions](#ejecución-en-github-actions)
- [Datos y persistencia](#datos-y-persistencia)
- [Integraciones y autenticación](#integraciones-y-autenticación)
- [Validaciones y reglas de extracción](#validaciones-y-reglas-de-extracción)
- [Supervisión, recuperación y cierre cloud](#supervisión-recuperación-y-cierre-cloud)
- [Pruebas](#pruebas)
- [Solución de problemas](#solución-de-problemas)
- [Seguridad](#seguridad)
- [Limitaciones y consideraciones](#limitaciones-y-consideraciones)

---

## Características

1. **Triaje de tiendas:** agrupa URLs por dominio, excluye plataformas VTEX y dominios no deseados, y prioriza tiendas según muestras EAN, plataforma, rubro y experiencia previa.
2. **Radiografía de páginas:** descarga páginas de muestra y recopila JSON-LD, meta tags, breadcrumbs, encabezados, nodos HTML candidatos, contexto alrededor del EAN, enlaces internos y pistas de sitemap.
3. **Generación asistida por IA:** utiliza Google Gemini para producir código Python específico para cada tienda.
4. **Pool de claves Gemini:** detecta varias claves de API, ordena su uso, aplica cooldown ante límites y errores temporales, y mantiene caché temporal de respuestas.
5. **Validación previa:** comprueba sintaxis, función de extracción, EAN GS1, campos obligatorios, ausencia de marcas/categorías inválidas y soporte de paginación. Ejecuta una prueba real con un mínimo de 10 productos válidos.
6. **Scraping concurrente:** ejecuta scrapers independientes como subprocesos, con límite de concurrencia y cola de pendientes.
7. **Persistencia local:** cada tienda mantiene una base SQLite propia y archivos de progreso/reportes.
8. **Sincronización cloud:** sube productos, estados y código de scrapers a Supabase.
9. **Memoria evolutiva:** conserva patrones exitosos, anti-patrones y parámetros de URL que deben ignorarse.
10. **Supervisor y auditor:** detectan incidentes, reintentan, solicitan reparaciones a Gemini y pueden reiniciar el worker.
11. **Notificaciones:** envía eventos relevantes a Telegram.
12. **Cierre preventivo:** antes de alcanzar el límite de ejecución cloud, detiene procesos, reencola tiendas pendientes y sincroniza datos.

## Arquitectura

El proyecto se organiza en cinco capas:

| Capa | Módulos | Responsabilidad |
|---|---|---|
| Configuración | `config.py` | Variables de entorno, modelos, límites, nombres de tablas y rutas. |
| Descubrimiento y generación | `generador/` | Triaje, radiografía, generación de código y validación de scrapers. |
| Orquestación | `generar_scrapers_no_vtex.py`, `supervisor_guardian.py` | Coordinar generación, ejecución, supervisión y recuperación. |
| Servicios compartidos | `core/` | Gemini, Supabase, Telegram, procesos, progreso y reloj cloud. |
| Scrapers generados | `scrapers_generados/` (creado en ejecución) | Código ejecutable, bases SQLite y logs por tienda. |

### Diagrama general

```mermaid
flowchart TD
    A[Entrada: URLs con EAN verificado] --> B[Triaje de tiendas NO-VTEX]
    B --> C[Radiografía HTML / JSON-LD / sitemap]
    C --> D[Memoria evolutiva + prompt]
    D --> E[Pool de claves Gemini]
    E --> F[Generación de scraper Python]
    F --> G[Validación de código y extracción]
    G -->|No válido| H[Reintento con feedback]
    H --> E
    G -->|Incidente| I[Supervisor Guardián]
    I --> J[Gemini: diagnóstico y reparación]
    J --> F
    G -->|Válido: mínimo 10 productos| K[Promoción y ejecución]
    K --> L[Subprocesos concurrentes]
    L --> M[SQLite por tienda]
    M --> N[Sincronización Supabase]
    I --> O[Auditor vivo / watchdog]
    O --> I
    I --> P[Telegram: alertas y resumen]
```

## Flujo de ejecución

### 1. Preparación de la entrada

El generador busca `urls_con_ean_verificado.json` en el directorio de trabajo o en la ruta relativa configurada en el código. Como alternativa, intenta recuperar el objeto `urls_con_ean_verificado` desde la tabla de estado de Supabase.

La estructura esperada contiene principalmente:

- `tiendas_agrupadas`: tiendas agrupadas por dominio.
- `dominio`: dominio de la tienda.
- `plataforma`: plataforma detectada.
- `urls_muestra`: URLs de producto con EAN y datos de referencia.

También puede normalizar listas bajo las claves `urls`, `resultados` o `items`.

### 2. Triaje

`generador/triaje.py` consolida las entradas por dominio y elimina las tiendas identificadas como VTEX. El puntaje de conveniencia considera, entre otros factores:

- Dominio argentino (.ar).
- Cantidad de URLs de muestra con EAN.
- Historial de éxitos para la plataforma.
- Rubros de interés comercial.

Se excluyen dominios bloqueados, determinados TLD extranjeros y tiendas ya completadas, saltadas o descartadas. Las candidatas se procesan de mayor a menor puntaje.

### 3. Radiografía

`generador/radiografia.py` descarga una URL representativa y reúne señales para que Gemini entienda cómo está construida la tienda:

- JSON-LD / Schema.org.
- Meta tags relevantes.
- Breadcrumbs y navegación.
- H1 y nodos HTML candidatos.
- Fragmentos HTML alrededor del EAN conocido.
- Enlaces internos.
- Información disponible de sitemap.

Los sensores evolutivos permiten ajustar qué señales se buscan y qué parámetros de URL se consideran basura.

### 4. Síntesis del scraper

`generador/sintetizador.py` construye un prompt con las reglas de extracción, la radiografía, los patrones exitosos y los anti-patrones. La respuesta de Gemini debe incluir estrategia, análisis y código delimitados por marcadores.

El código se limpia y compila antes de guardarse. El contrato esperado incluye:

- Función `extraer_producto(url, html)`.
- Extracción de EAN real desde el contenido de la tienda.
- Nombre, marca, categoría principal y subcategoría.
- Soporte de una o varias variantes de producto.
- Persistencia SQLite y argumentos CLI compatibles.
- Paginación y exploración de sitemaps/enlaces.

### 5. Validación

`generador/validador.py` verifica que el scraper:

- Importe correctamente y exponga `extraer_producto`.
- Extraiga al menos un producto válido de la página de muestra.
- No fabrique EAN.
- Tenga soporte de paginación y separación de cola prioritaria/secundaria.
- Pueda ejecutar una prueba real y guardar al menos **10 productos válidos** en SQLite dentro del timeout configurado.

Un scraper que no supera la validación no se incorpora a la ejecución normal. El generador puede intentar producirlo nuevamente con el error y los logs anteriores como feedback.

### 6. Ejecución concurrente

Una vez validado, el scraper se promueve y se lanza como subproceso independiente. `core/procesos.py` administra:

- Máximo de procesos simultáneos.
- Cola de tiendas pendientes.
- PID de procesos activos.
- Logs por tienda.
- Detención de procesos y grupos de procesos.

Cada scraper recibe su propia ruta SQLite mediante `--db`.

### 7. Sincronización

`core/supabase_sync.py` lee productos pendientes de las bases locales, valida EAN y campos requeridos, y realiza upsert por EAN en Supabase. También sincroniza el estado del pipeline y respalda/restaura los scrapers generados.

### 8. Supervisión y reparación

`supervisor_guardian.py` ejecuta el worker, consume sus logs y vigila su actividad. Ante incidentes de scraping, prepara contexto (error, logs, radiografía y código) y solicita a Gemini un plan de reparación. Las soluciones aceptadas se aplican y se registra el aprendizaje asociado.

---

## Estructura del repositorio

```text
.
├── .github/
│   └── workflows/
│       ├── pipeline_cloud.yml
│       └── test_pipeline.yml
├── core/
│   ├── gemini_pool.py
│   ├── memoria_evolutiva.py
│   ├── procesos.py
│   ├── supabase_sync.py
│   ├── telegram_notifier.py
│   └── tiempo_cloud.py
├── generador/
│   ├── radiografia.py
│   ├── sintetizador.py
│   ├── triaje.py
│   └── validador.py
├── supervisor/
│   ├── auditor_vivo.py
│   ├── chat_ui.py
│   └── reparador.py
├── config.py
├── extractor_base.py
├── generar_scrapers_no_vtex.py
├── supervisor_guardian.py
├── test_cloud_pipeline.py
├── requirements.txt
├── urls_con_ean_verificado.json
└── urls_verificadas.txt
```

Los directorios `scrapers_generados/` y `.backups/`, así como varios archivos de progreso, se crean o utilizan durante la ejecución y no forman parte necesariamente del checkout inicial.

### Responsabilidad de los módulos

- **`config.py`:** carga `.env`, detecta modo cloud, define modelos Gemini, claves de integración, límites de tiempo/concurrencia y rutas.
- **`core/gemini_pool.py`:** descubrimiento y rotación de claves, cooldown, reintentos, caché y estadísticas de tokens.
- **`core/supabase_sync.py`:** cliente Supabase, sincronización de productos SQLite, persistencia de estado y respaldo/restauración de código.
- **`core/memoria_evolutiva.py`:** progreso, patrones y sensores locales/remotos; escritura JSON atómica y fusión de memoria.
- **`core/procesos.py`:** lanzamiento, seguimiento, cola y terminación de scrapers.
- **`core/telegram_notifier.py`:** notificaciones mediante Bot API.
- **`core/tiempo_cloud.py`:** cronómetro y umbral de cierre preventivo.
- **`generador/triaje.py`:** normalización, filtrado y ordenamiento de tiendas.
- **`generador/radiografia.py`:** inspección de páginas y señales de extracción.
- **`generador/sintetizador.py`:** prompt y generación del código de scraping.
- **`generador/validador.py`:** pruebas de extracción, EAN, campos, SQLite y paginación.
- **`supervisor_guardian.py`:** proceso supervisor principal y recuperación.
- **`supervisor/auditor_vivo.py`:** auditoría continua y detección de anomalías.
- **`supervisor/reparador.py`:** interpretación de incidentes y aplicación de reparaciones propuestas.
- **`supervisor/chat_ui.py`:** interfaz de supervisión interactiva cuando el entorno permite abrirla.
- **`generar_scrapers_no_vtex.py`:** worker de generación, validación y lanzamiento.
- **`extractor_base.py`:** extractor/descubridor base que produce la entrada de URLs con EAN verificado.
- **`test_cloud_pipeline.py`:** prueba controlada de red, Gemini, Supabase y Telegram.

---

## Requisitos

- Python **3.11** (es la versión configurada en GitHub Actions).
- Acceso de red a las tiendas que se desean inspeccionar.
- Proyecto de Google AI Studio / Gemini con una o más API keys.
- Proyecto Supabase y tablas compatibles con las operaciones del código.
- Bot de Telegram y chat de destino, si se desean notificaciones.
- GitHub Actions habilitado para ejecutar los workflows cloud.

Dependencias declaradas en `requirements.txt`:

- `google-genai`
- `supabase`
- `requests`
- `beautifulsoup4`
- `pydantic`
- `python-dotenv`

## Instalación

Clonar el repositorio:

```bash
git clone https://github.com/nehuenaguirre1997-blip/scraper-normalizador-cloud-test.git
cd scraper-normalizador-cloud-test
```

Crear y activar un entorno virtual:

```bash
python -m venv .venv
```

Linux/macOS:

```bash
source .venv/bin/activate
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
```

Instalar dependencias:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Crear un archivo `.env` en la raíz con las variables necesarias (ver la siguiente sección). El archivo está excluido por `.gitignore`.

## Configuración y secretos

La configuración se centraliza en `config.py`, que ejecuta `load_dotenv()`. Las variables de entorno tienen prioridad sobre los valores por defecto.

### Variables principales

| Variable | Uso | Valor por defecto / requisito |
|---|---|---|
| `GEMINI_API_KEY` | Clave primaria de Gemini. | Necesaria para generación/reparación. |
| `GEMINI_API_KEY_2` … `GEMINI_API_KEY_6` | Claves adicionales para el pool cloud. | Opcionales. |
| `GEMINI_API_KEYS` | Claves adicionales separadas por coma, punto y coma o espacios. | Opcional; implementada en el pool. |
| `GEMINI_MODEL` | Modelo preferido. | `gemini-3.5-flash-lite`. |
| `TIMEOUT_GEMINI_SEG` | Timeout de consulta Gemini. | 45 segundos. |
| `SUPABASE_URL` | URL del proyecto Supabase. | Necesaria para sincronización. |
| `SUPABASE_KEY` | Clave API usada por el cliente Supabase. | Necesaria para sincronización. |
| `SUPABASE_SERVICE_ROLE_KEY` | Alternativa a `SUPABASE_KEY` en la configuración principal. | Opcional; tratar como secreto privilegiado. |
| `SUPABASE_TABLA_PRODUCTOS` | Tabla destino de productos. | `productos`. |
| `SUPABASE_TABLA_ESTADO` | Tabla de estado/progreso. | `pipeline_estado`. |
| `SUPABASE_BATCH_SIZE` | Filas procesadas por lote SQLite. | 60. |
| `TELEGRAM_BOT_TOKEN` | Token del bot de Telegram. | Opcional para notificaciones. |
| `TELEGRAM_CHAT_ID` | Chat de destino general. | Opcional. |
| `TELEGRAM_TEST_CHAT_ID` | Chat de pruebas; tiene prioridad sobre el general. | Opcional. |
| `MODO_CLOUD` | Fuerza el modo cloud si vale `1`. | `0`. |
| `MAX_RUNTIME_MIN` | Duración máxima antes del cierre preventivo. | 335 en cloud detectado; 0 en local. |
| `MARGEN_CIERRE_SEG` | Margen para iniciar cierre y sincronización. | 480 segundos. |
| `MAX_PROCESOS_SIMULTANEOS` | Máximo de scrapers paralelos. | 6 en cloud; 10 local. |
| `INTERVALO_AUDITORIA_VIVA_SEG` | Intervalo del auditor. | 90 segundos. |

`EN_CLOUD` se activa si `GITHUB_ACTIONS=true` o `MODO_CLOUD=1`.

### Ejemplo de archivo .env

```dotenv
GEMINI_API_KEY=tu_clave_gemini
GEMINI_API_KEY_2=
GEMINI_MODEL=gemini-3.5-flash-lite

SUPABASE_URL=https://TU_PROYECTO.supabase.co
SUPABASE_KEY=tu_clave_supabase

TELEGRAM_BOT_TOKEN=tu_token_de_bot
TELEGRAM_CHAT_ID=tu_chat_id
TELEGRAM_TEST_CHAT_ID=

# Ajustes locales opcionales
MAX_PROCESOS_SIMULTANEOS=10
MAX_RUNTIME_MIN=0
```

No copies literalmente valores de ejemplo. No subas el archivo `.env` al repositorio.

### GitHub Secrets

Para el workflow principal, crear en **Settings → Secrets and variables → Actions** los siguientes repository secrets:

- `GEMINI_API_KEY`
- `GEMINI_API_KEY_2` … `GEMINI_API_KEY_6` (si se utilizan)
- `SUPABASE_URL`
- `SUPABASE_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_TEST_CHAT_ID`

El workflow de prueba también lee `GEMINI_API_KEY`, `SUPABASE_URL`, `SUPABASE_KEY`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_TEST_CHAT_ID` como variables obligatorias del entorno.

---

## Ejecución local

### Ejecutar el worker de generación

```bash
python generar_scrapers_no_vtex.py
```

En modo interactivo pregunta cuántas tiendas pendientes procesar. Para procesar automáticamente todas las candidatas:

```bash
python generar_scrapers_no_vtex.py --auto
```

### Ejecutar el supervisor

```bash
python supervisor_guardian.py
```

El supervisor inicia el worker en modo automático, restaura scrapers respaldados en Supabase, gestiona subprocesos, lanza el auditor y atiende incidentes. En entornos compatibles también puede abrir la interfaz de chat de supervisión.

### Ejecutar un scraper generado

Los scrapers se guardan en `scrapers_generados/`. El contrato del generador contempla:

```bash
python scrapers_generados/scraper_DOMINIO.py --max-productos 10 --db scrapers_generados/test_DOMINIO.db
```

`--max-productos 0` representa ejecución sin límite explícito de productos para el scraper generado. Los argumentos concretos dependen del código generado y validado.

---

## Ejecución en GitHub Actions

### Pipeline principal

Workflow: `.github/workflows/pipeline_cloud.yml`

Se ejecuta manualmente desde **Actions → Pipeline Scraping y Normalizacion Cloud → Run workflow**. El job:

1. Clona el repositorio.
2. Restaura/cachea bases SQLite de scrapers cuando hay una clave compatible.
3. Configura Python 3.11.
4. Instala `requirements.txt`.
5. Inyecta secretos como variables de entorno.
6. Ejecuta `python supervisor_guardian.py`.

El workflow configura `MODO_CLOUD=1`, `MAX_RUNTIME_MIN=15` y `MARGEN_CIERRE_SEG=120`. Aunque el código de configuración tiene un valor predeterminado cloud de 335 minutos, el workflow lo sobrescribe explícitamente a 15 minutos. El job tiene `timeout-minutes: 20` y ejecuta primero las pruebas unitarias de protección del cierre (`python -m unittest discover -s tests -v`).

La concurrencia está agrupada como `pipeline-no-vtex-cloud-v2` y `cancel-in-progress: false`. El sufijo v2 separa las nuevas ejecuciones de una posible corrida antigua que haya quedado reteniendo el grupo anterior.

### Workflow de prueba

Workflow: `.github/workflows/test_pipeline.yml`

También es manual. Permite indicar:

- `url_objetivo`: URL de prueba de conectividad (por defecto `https://httpbin.org/get`).
- `max_items`: máximo de elementos de muestra (por defecto 5).

Ejecuta `test_cloud_pipeline.py` y comprueba el recorrido de prueba de red, validación EAN, Gemini, upsert en `productos_test` y notificación Telegram. La prueba utiliza un conjunto de productos de muestra incluido en el propio script; la URL objetivo se usa para comprobar conectividad, no para extraer esos productos.

---

## Watchdog de GitHub Actions desde Google Apps Script

El código actualizado del watchdog se encuentra en `ops/mantenerPipelineCloudActivo.gs`. Este archivo debe copiarse al proyecto de Google Apps Script que contiene el trigger; **subirlo al repositorio no actualiza automáticamente el proyecto de Apps Script**.

### Propiedades del proyecto Apps Script

Configurar en **Project Settings → Script Properties**:

| Propiedad | Obligatoria | Uso |
|---|---:|---|
| `GITHUB_PAT` | Sí | Token GitHub con permiso **Actions: Read and write** para este repositorio. |
| `GEMINI_API_KEY` | No | Habilita el diagnóstico explicativo de Gemini cuando una ejecución está estancada. |
| `GEMINI_MODEL` | No | Modelo Gemini; por defecto `gemini-3.5-flash-lite`. |
| `TELEGRAM_BOT_TOKEN` | No | Bot para alertas del watchdog. |
| `TELEGRAM_TEST_CHAT_ID` | No | Chat preferido para alertas; fallback: `TELEGRAM_CHAT_ID`. |

No escribir estos valores directamente en el código ni en el repositorio. Para un fine-grained PAT, habilitar Actions con acceso de lectura y escritura. Para un token clásico, verificar los scopes requeridos por la API de Actions y workflow dispatch.

### Activación

1. Copiar el contenido de `ops/mantenerPipelineCloudActivo.gs` al editor del proyecto Apps Script.
2. Configurar las Script Properties anteriores.
3. Ejecutar manualmente `mantenerPipelineCloudActivo` una vez y autorizar los permisos solicitados.
4. Ejecutar `activarVigilanciaCada5Min` una sola vez para crear el trigger periódico.

`activarVigilanciaCada15Min` se mantiene como alias compatible y también instala el trigger recomendado de 5 minutos. `pausarVigilancia` elimina solamente triggers asociados a `mantenerPipelineCloudActivo`, sin borrar otros triggers del proyecto.

### Política de recuperación

- Una corrida en `queued`, `requested` o `pending` durante 30 minutos se considera estancada.
- Una corrida `in_progress` que supere 25 minutos se considera estancada; el workflow tiene un límite de job de 20 minutos.
- Las corridas `waiting` se notifican luego de 90 minutos, pero no se cancelan automáticamente porque podrían requerir aprobación.
- El watchdog intenta primero la cancelación normal y recurre a `force-cancel` solo si la corrida no termina; verifica el estado terminal antes de disparar otra ejecución.
- Se permiten como máximo dos recuperaciones automáticas por ventana de seis horas. Si se supera el límite, el sistema se detiene y notifica para evitar un bucle de cancelaciones y reintentos.
- El disyuntor detiene nuevos dispatch cuando las últimas tres corridas fallan en menos de 120 segundos.
- Gemini recibe únicamente metadatos no secretos de la ejecución y aporta diagnóstico; no decide ni ejecuta operaciones destructivas.

### Diagnóstico y autorreparación en Python

El supervisor ya utiliza Gemini a través de `core/gemini_pool.py` y `supervisor/reparador.py` para analizar fallos de scraping, logs, radiografías y anomalías detectadas por `supervisor/auditor_vivo.py`. Las reparaciones de scrapers siguen sujetas a validación. El watchdog externo cubre un caso diferente: una corrida de GitHub que todavía no obtuvo runner y, por lo tanto, no puede ejecutar el diagnóstico Python.

## Datos y persistencia

### Archivos locales

| Archivo / ruta | Propósito |
|---|---|
| `urls_con_ean_verificado.json` | Entrada de tiendas y URLs de muestra. |
| `urls_verificadas.txt` | Lista de URLs verificadas generada por el extractor base. |
| `progreso_scrapers.json` | Tiendas completadas, saltadas, descartadas y cola. |
| `reporte_scrapers_no_vtex.json` | Reporte de scrapers generados y resultados. |
| `memoria_patrones.json` | Patrones exitosos, anti-patrones y reglas evolutivas. |
| `sensores_radiografia.json` | Señales y parámetros detectados para la radiografía. |
| `ultimo_incidente.json` | Contexto del último incidente escalado al Guardián. |
| `estado_auditoria_viva.json` | Estado de la auditoría continua. |
| `scrapers_generados/datos_*.db` | Base SQLite por tienda. |
| `scrapers_generados/scraper_*.py` | Código generado por tienda. |
| `scrapers_generados/log_*.txt` | Log individual del scraper. |

### Tablas Supabase utilizadas

El código espera que existan tablas y columnas compatibles con estas operaciones:

- **`productos`** (configurable): upsert de productos por `ean`. Campos escritos: `ean`, `nombre`, `marca`, `cat1`, `cat2`, `precio`, `url`, `tienda`, `scraped_at`, `auditado`.
- **`pipeline_estado`** (configurable): estado JSON almacenado por `clave`, con `payload` y `updated_at`. Claves usadas incluyen `progreso_scrapers`, `memoria_patrones`, `sensores_radiografia` y `urls_con_ean_verificado`.
- **`scrapers_codigo`**: respaldo de código generado, con `archivo`, `codigo` y `updated_at`.
- **`productos_test`**: tabla independiente usada por el workflow de prueba; requiere `ean` como clave primaria o restricción unique y columnas compatibles con los productos normalizados.

Este README describe las operaciones que hace el cliente; no reemplaza las migraciones o el esquema SQL de tu proyecto Supabase. Verifica que los tipos, restricciones únicas y políticas RLS sean compatibles antes de ejecutar.

### SQLite por tienda

El validador espera una tabla `productos` con columnas:

`ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT`.

El sincronizador agrega `sincronizado_supabase` si todavía no existe. Los productos se leen por lotes y se marcan sincronizados después del procesamiento local.

---

## Integraciones y autenticación

Este repositorio **no implementa un sistema de autenticación de usuarios de una aplicación web**. No se observan endpoints de login, registro, sesiones de usuario, JWT propios, cookies de sesión ni middleware de autorización para usuarios finales. La autenticación presente es la de servicios externos mediante credenciales de API.

### Gemini

- El pool lee `GEMINI_API_KEY`, `GEMINI_API_KEY_2`, etc., y también la lista `GEMINI_API_KEYS`.
- Ordena las claves por índice y elimina duplicados.
- Crea un cliente `genai.Client(api_key=...)` para la solicitud.
- Ante respuestas 429 / `RESOURCE_EXHAUSTED`, aplica un cooldown temporal a esa clave.
- Ante 503 / `UNAVAILABLE`, reintenta y puede poner la clave en cooldown.
- La respuesta se cachea en memoria por hash del prompt durante el TTL configurado.
- No se persisten las claves ni se generan tokens de usuario en el proyecto.

### Supabase

- Se crea un cliente con `create_client(SUPABASE_URL, SUPABASE_KEY)`.
- La configuración acepta `SUPABASE_KEY` o, como alternativa, `SUPABASE_SERVICE_ROLE_KEY`.
- El script de prueba documenta expresamente el uso de una service-role key.
- El código no implementa un flujo OAuth ni obtiene tokens de sesión de usuarios. La biblioteca Supabase gestiona las credenciales/tokens de acceso al servicio a partir de la clave configurada.

**Importante:** una service-role key es privilegiada y puede omitir controles RLS según la configuración de Supabase. Debe permanecer exclusivamente en secretos del servidor/CI y nunca exponerse en frontend, logs o repositorios públicos. Si se usa una clave anon/publishable, las políticas RLS deben permitir explícitamente las operaciones necesarias.

### Telegram

- Se usa `TELEGRAM_BOT_TOKEN` para llamar al endpoint Bot API `sendMessage`.
- El identificador de chat se toma de `TELEGRAM_TEST_CHAT_ID` si está definido; en caso contrario, de `TELEGRAM_CHAT_ID`.
- El token forma parte de la URL de la API de Telegram; por eso no deben registrarse URLs completas ni imprimirse el token.
- No hay login de usuarios de Telegram ni gestión de sesiones: el bot envía mensajes al chat configurado.

### GitHub Actions

- Los secretos se inyectan en el entorno del proceso durante el job.
- `actions/checkout@v4` usa el mecanismo de autenticación de GitHub Actions para descargar el repositorio. El workflow no configura un token propio de aplicación para los servicios de este pipeline.
- No se implementa autenticación de usuarios contra GitHub desde el código Python.

### Flujo resumido de credenciales

```mermaid
flowchart LR
    A[GitHub Actions Secrets o .env local] --> B[Variables de entorno]
    B --> C[config.py]
    C --> D[Pool Gemini]
    C --> E[Cliente Supabase]
    C --> F[Notificador Telegram]
    D --> G[API Gemini]
    E --> H[Proyecto Supabase]
    F --> I[Telegram Bot API]
```

---

## Validaciones y reglas de extracción

### EAN GS1

El validador acepta códigos numéricos de 8, 12, 13 o 14 dígitos y verifica el dígito de control mediante GS1 Módulo 10. Descarta códigos internos/de balanza dentro de los rangos configurados (por ejemplo, prefijos 20–29 para EAN-13 y ciertos EAN-8/12 que comienzan con 2).

**No se deben inventar EAN ni derivarlos de SKU, IDs internos o URLs.** El EAN debe estar presente en los datos reales de la tienda.

### Campos requeridos

Para que un producto sea válido se requieren:

- `ean`
- `nombre`
- `marca`
- `cat1`
- `cat2`

Se descartan valores vacíos y categorías de navegación como `Inicio`, `Home`, `Tienda`, `Productos`, `Catálogo`, `General` y equivalentes. Si hay categoría principal válida pero falta subcategoría, se utiliza la principal como segundo nivel.

### Paginación y cobertura

El generador exige señales de paginación en el código y una estrategia que priorice URLs de fichas conocidas frente a enlaces secundarios. Las reglas del prompt incluyen exploración de sitemaps, categorías, subcategorías y marcas, normalización de parámetros de tracking y límites de seguridad para evitar crawling infinito.

El prompt también exige un mecanismo de corte ante muchas páginas visitadas sin productos guardados.

---

## Supervisión, recuperación y cierre cloud

- **Watchdog del worker:** reinicia el worker si deja de emitir actividad durante el umbral configurado.
- **Auditor vivo:** ejecuta en un hilo separado y puede solicitar reinicios o acciones de supervisión.
- **Reparación con Gemini:** ante fallos, el Guardián envía el error, logs, radiografía y parte del código para generar una solución.
- **Límites de reintentos:** el supervisor evita insistir indefinidamente sobre una tienda que no mejora y puede marcarla como saltada.
- **Persistencia:** el progreso se escribe localmente de forma atómica y se sincroniza con Supabase.
- **Cierre limpio:** reencola scrapers activos, detiene procesos, sincroniza SQLite, respalda el código y los estados, genera un resumen y notifica a Telegram.

Los scrapers se pueden retomar en una ejecución posterior siempre que sus bases y estado estén disponibles localmente o se puedan restaurar desde Supabase.

---

## Pruebas

### Prueba cloud integrada

Desde GitHub:

1. Abrir **Actions**.
2. Seleccionar **Test Scraper y Normalizador Cloud**.
3. Pulsar **Run workflow**.
4. Opcionalmente indicar `url_objetivo` y `max_items`.
5. Revisar los logs del job y el mensaje de Telegram.

La prueba filtra EAN inválidos, normaliza la muestra con Gemini, guarda el resultado en `productos_test` y notifica el resumen.

### Pruebas locales

No se declara un framework de testing (como pytest) en `requirements.txt`. El archivo `test_cloud_pipeline.py` es un script de integración que requiere variables de entorno y servicios externos; no es una suite unitaria aislada.

---

## Solución de problemas

| Síntoma | Causa probable | Qué revisar |
|---|---|---|
| No se detectan claves Gemini | Variables ausentes o vacías. | `GEMINI_API_KEY*`, GitHub Secrets y nombres exactos. |
| Errores 429 de Gemini | Cuota/rate limit agotado. | Cuotas del proyecto; pool y cooldown; distribuir carga entre claves legítimas. |
| Errores 503 / UNAVAILABLE | Indisponibilidad temporal del servicio. | Reintentos, modelo configurado y estado de Gemini. |
| No conecta con Supabase | URL/clave incorrectas o secretos ausentes. | `SUPABASE_URL`, `SUPABASE_KEY`, permisos y conectividad. |
| Upsert rechazado | Tabla, columnas o restricciones incompatibles. | Esquema de `productos` / `productos_test` y unique de `ean`. |
| No aparecen productos válidos | EAN ausente/inválido, marca o categorías basura. | HTML, JSON-LD, radiografía y diagnóstico SQLite. |
| Scraper falla por paginación | El código generado no cumple el contrato. | `verificar_soporte_paginacion` y prompt del sintetizador. |
| Worker se reinicia | Falta de latido, incidente o reinicio solicitado. | Logs de Guardián, auditor y worker. |
| Scraper no inicia | Código inexistente, proceso activo o límite alcanzado. | `scrapers_generados/`, PID y cola. |
| No llegan mensajes Telegram | Token/chat ID ausente o inválido. | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_TEST_CHAT_ID` / `TELEGRAM_CHAT_ID`. |
| No se reanuda el progreso | Estado cloud no disponible o DB no restaurada. | Tablas `pipeline_estado` / `scrapers_codigo`, secrets y cache del workflow. |

---

## Seguridad

- Mantener `.env` fuera del control de versiones. El repositorio ya lo incluye en `.gitignore`.
- Guardar claves de Gemini, Supabase y Telegram en GitHub Actions Secrets o en un gestor de secretos local.
- Nunca incluir secretos en prompts, código generado, archivos JSON de progreso, logs o reportes.
- No usar una service-role key en aplicaciones cliente. Restringirla al entorno de ejecución confiable.
- Configurar RLS y permisos mínimos en Supabase; verificar también qué tablas necesitan acceso privilegiado.
- Rotar inmediatamente cualquier clave que haya sido publicada accidentalmente y eliminarla del historial cuando corresponda.
- Limitar quién puede ejecutar workflows manuales, ya que pueden consumir cuotas y escribir en Supabase.
- Revisar el código generado antes de ejecutarlo en entornos sensibles. El scraper generado se ejecuta como subproceso con el mismo entorno de variables que hereda del worker; por tanto, no debe tratarse como código aislado o sandboxed.
- Respetar términos de uso, controles de acceso, límites de frecuencia y normativa aplicable de los sitios consultados.

## Limitaciones y consideraciones

1. El README documenta el comportamiento observado en el código del repositorio; no presupone que existan endpoints o mecanismos no implementados.
2. No hay autenticación de usuarios finales, gestión de roles, sesiones web ni JWT propios.
3. El pipeline principal necesita una fuente de entrada válida (`urls_con_ean_verificado.json` local o estado cloud).
4. La sincronización depende de que las tablas y columnas de Supabase coincidan con las operaciones realizadas por el cliente.
5. El workflow principal sobrescribe el límite cloud a 15 minutos, aunque `config.py` tenga un default general de 335 minutos.
6. La prueba cloud usa productos de muestra definidos en el código; la URL de entrada es una comprobación de conectividad, no una fuente real de catálogo.
7. La generación con IA puede producir código incorrecto. La validación reduce el riesgo, pero no equivale a una auditoría de seguridad completa.

---


## Aprendizaje evolutivo, archivo VTEX y rendimiento

### Archivo VTEX separado

El triaje conserva las tiendas y registros cuya plataforma es VTEX en urls_vtex_analisis.json. El archivo se sobrescribe atómicamente en cada triaje y contiene el indicador usable_en_scraping: false. Es material de consulta para análisis manual; el worker no lo utiliza como entrada. La fuente original urls_con_ean_verificado.json no se modifica ni se borran sus URLs. Además, se guarda en Supabase bajo la clave urls_vtex_analisis y se publica como artefacto de la corrida de GitHub Actions durante 30 días. El paso de artefacto se ejecuta después del supervisor.

### Cómo se construye el prompt de extracción

El prompt final de cada tienda se compone en este orden:

1. Contrato global de extracción: campos, EAN GS1 real, CLI/SQLite, paginación, sitemaps, cola priorizada, límites y comportamiento AIMD.
2. Memoria evolutiva: patrones validados de la plataforma, patrones globales, reglas preventivas, antipatrones y categorías de fallos recurrentes.
3. Sensores de radiografía: ponderaciones de keywords de EAN/marca/categoría, breadcrumbs, meta tags, límites de captura y fuentes que funcionaron para la plataforma.
4. Radiografía de la tienda: HTML y JSON-LD observados, nodos relevantes, evidencias de EAN, breadcrumbs, enlaces internos, sitemap y parámetros sospechosos.
5. Feedback del intento anterior y logs recientes, cuando se está corrigiendo una generación.

La caché del prompt incluye una huella SHA-256 del contenido completo. Una modificación de memoria, sensores o radiografía produce una clave distinta y evita reutilizar una respuesta vieja para la misma tienda/EAN.

### Cómo aprende el sistema

- Cada rechazo de validación se clasifica (por ejemplo PRIORITY_QUEUE, PAGINATION, EAN_NOT_FOUND, MISSING_BRAND, BAD_CATEGORY, SYNTAX, SQLITE o TIMEOUT) y se guarda con plataforma, frecuencia, fecha, dominio y prevención propuesta.
- Los fallos actualizan los sensores de forma acotada. Por ejemplo, fallos de marca elevan el peso de brand/marca/manufacturer; fallos de EAN amplían las palabras clave y la ventana de contexto; fallos de paginación elevan el presupuesto de enlaces internos, siempre con topes.
- Los scrapers validados actualizan patrones de extracción y registran qué fuentes de datos dieron resultado.
- La memoria local y la remota se fusionan por claves y patrones, sin reemplazar una lista de patrones de plataforma por otra incompleta. Los contadores se fusionan usando el máximo para evitar sumar dos veces el mismo respaldo.
- El reparador del Guardián recibe la misma memoria que el sintetizador. La clave de caché del reparador también incorpora una huella de memoria.
- Los fallos de sincronización de la memoria dejan un log interno con límite de frecuencia para que no pasen inadvertidos ni generen spam.

La memoria es una ayuda basada en evidencia histórica, no una garantía de que dos sitios con la misma plataforma tengan el mismo HTML. La radiografía actual de cada dominio sigue teniendo prioridad sobre un patrón viejo.

### Validador reforzado

- La comprobación de paginación/cola usa AST de Python para comprobar llamadas ejecutables y señales de paginación; no acepta un comentario que solo mencione appendleft() o append().
- Se exige la función extraer_producto.
- Cuando hay EAN de referencia, el scraper debe devolver exactamente ese EAN en la ficha examinada.
- La auditoría consulta exclusivamente el archivo indicado con --db; no puede tomar por error otra DB reciente del directorio.
- La salida de la ejecución de prueba se escribe en un archivo de log mientras se supervisa SQLite, evitando el bloqueo por un stdout=PIPE no drenado.
- La prueba mantiene los controles de EAN GS1, marca y categorías válidas, y exige al menos 10 productos válidos.

### Deadline cloud y auto-reinicio del Guardián

El inicio de la ventana de ejecución se persiste en la variable de entorno PIPELINE_START_EPOCH. Los procesos worker y los autoreinicios mediante os.execv heredan el mismo valor, por lo que reiniciar el Guardián no renueva los 15 minutos disponibles. Al alcanzarse el margen de cierre, el deadline tiene prioridad sobre cualquier autoreinicio del Guardián o del worker. Un autoreinicio del supervisor conserva los scrapers de background y sus PIDs registrados; no los mata solo por recargar el proceso supervisor.

El pool de Gemini utiliza el timeout HTTP del SDK directamente. No se envuelve la llamada síncrona en ThreadPoolExecutor, cuyo context manager podía esperar a que finalizara un hilo incluso después de vencer el timeout del Future.

### Logs internos por Telegram

El Guardián conserva los últimos mensajes de CMD/worker y, cada 300 segundos, combina esa salida con las últimas líneas de los logs de scrapers activos. Envía a Telegram un máximo de 10 líneas, con secretos conocidos redactados. Se requiere que TELEGRAM_BOT_TOKEN y TELEGRAM_TEST_CHAT_ID o TELEGRAM_CHAT_ID estén configurados en GitHub Secrets.

### Paralelismo y velocidad

La concurrencia cloud configurada pasa a 8 scrapers simultáneos (antes 6), con MAX_PROCESOS_SIMULTANEOS como variable de ajuste. Esto es un aumento moderado para tareas HTTP mayormente I/O-bound. No equivale a crear más procesos de generación Gemini: la generación/validación de tiendas sigue siendo secuencial, mientras que los scrapers ya promovidos descargan en background.

No se aumenta sin límite la concurrencia porque puede empeorar 429/403/503, consumo de memoria, escrituras SQLite y carga de los sitios de destino. Medir al menos dos o tres ejecuciones con 8 procesos y comparar productos nuevos/minuto, errores HTTP, tiempo de validación y memoria antes de subir más. La cola ahora conserva una tienda pendiente cuando falla un lanzamiento por carrera o por falta de slot.

### Pruebas automáticas nuevas

tests/test_evolution_learning.py cubre fusión de memoria por plataforma, clasificación de errores, archivo VTEX no ejecutable, validación AST, EAN GS1 y aislamiento de la DB de prueba. Se ejecuta con:

python -m unittest discover -s tests -v

 por sí solo no permite inferir país.
- El TLD geográfico prevalece sobre un dato histórico contradictorio. Las reglas manuales del mapa prevalecen sobre inferencias automáticas para dominios genéricos.

El mapa se conserva en `mapa_mercados_tiendas.json` y en Supabase bajo `pipeline_estado.clave = mapa_mercados_tiendas`. Para clasificar manualmente un dominio genérico, agregá un registro bajo `dominios` con `mercado`, `fuente: "manual"`, `confianza: 1.0` y evidencias. También se puede utilizar `agregar_override_manual()` desde `core.mercados`.

### Colas y ejecución

`generador/triaje.py` conserva las tiendas de todos los mercados y separa las no argentinas en:

- `cola_internacional`: mercados extranjeros identificados.
- `cola_revision_mercado`: dominios genéricos que todavía no tienen evidencia suficiente.

Solo las tiendas clasificadas como `AR` reciben puntaje operativo. `core.procesos` vuelve a comprobar el mercado antes de lanzar un scraper y detiene procesos activos que no sean argentinos. Los scrapers y sus SQLite no se eliminan ni se mueven; se conservan para una futura activación internacional.

### Catálogo y observaciones

La tabla existente `productos` sigue siendo el catálogo argentino por EAN. La sincronización solo inserta o actualiza esa tabla con observaciones clasificadas como `AR`. Las observaciones extranjeras y las de mercado desconocido se guardan en una tabla sidecar local dentro de cada SQLite (`observaciones_mercado_pendientes`).

Para sincronizarlas de forma centralizada, ejecutá una vez el SQL de `sql/migracion_mercados.sql` desde Supabase SQL Editor. Crea la tabla aditiva `observaciones_productos`, con clave compuesta por EAN, mercado y dominio de origen; no modifica ni borra `productos`.

Hasta que esa migración exista, la sincronización remota de observaciones puede fallar sin detener el pipeline: los datos quedan en las SQLite y se publica el archivo `observaciones_mercado_pendientes.jsonl` junto con el mapa de mercados como artefacto de GitHub Actions durante 90 días. Una vez creada la tabla, las observaciones pendientes se reintentan en la siguiente sincronización.

El scraper actual guarda el precio como número, pero no identifica la moneda de forma estructurada; por eso `moneda` se conserva como NULL hasta implementar extracción confiable de moneda. No se debe inferir moneda a partir del símbolo `# Scraper y Normalizador Cloud (NO-VTEX)

Pipeline en Python para descubrir tiendas online, inspeccionar páginas de productos, generar scrapers específicos con Gemini, validarlos contra datos reales y ejecutarlos en paralelo. Los productos extraídos se guardan primero en SQLite y luego se sincronizan con Supabase. El sistema conserva progreso y patrones de aprendizaje entre ejecuciones y puede recuperarse de fallos mediante un supervisor.

> **Alcance:** el flujo principal de este repositorio está orientado a tiendas **NO-VTEX**. La entrada contiene tiendas y URLs de muestra con EAN previamente verificados. Las tiendas VTEX se excluyen durante el triaje.

---

## Índice

- [Características](#características)
- [Arquitectura](#arquitectura)
- [Flujo de ejecución](#flujo-de-ejecución)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Requisitos](#requisitos)
- [Instalación](#instalación)
- [Configuración y secretos](#configuración-y-secretos)
- [Ejecución local](#ejecución-local)
- [Ejecución en GitHub Actions](#ejecución-en-github-actions)
- [Datos y persistencia](#datos-y-persistencia)
- [Integraciones y autenticación](#integraciones-y-autenticación)
- [Validaciones y reglas de extracción](#validaciones-y-reglas-de-extracción)
- [Supervisión, recuperación y cierre cloud](#supervisión-recuperación-y-cierre-cloud)
- [Pruebas](#pruebas)
- [Solución de problemas](#solución-de-problemas)
- [Seguridad](#seguridad)
- [Limitaciones y consideraciones](#limitaciones-y-consideraciones)

---

## Características

1. **Triaje de tiendas:** agrupa URLs por dominio, excluye plataformas VTEX y dominios no deseados, y prioriza tiendas según muestras EAN, plataforma, rubro y experiencia previa.
2. **Radiografía de páginas:** descarga páginas de muestra y recopila JSON-LD, meta tags, breadcrumbs, encabezados, nodos HTML candidatos, contexto alrededor del EAN, enlaces internos y pistas de sitemap.
3. **Generación asistida por IA:** utiliza Google Gemini para producir código Python específico para cada tienda.
4. **Pool de claves Gemini:** detecta varias claves de API, ordena su uso, aplica cooldown ante límites y errores temporales, y mantiene caché temporal de respuestas.
5. **Validación previa:** comprueba sintaxis, función de extracción, EAN GS1, campos obligatorios, ausencia de marcas/categorías inválidas y soporte de paginación. Ejecuta una prueba real con un mínimo de 10 productos válidos.
6. **Scraping concurrente:** ejecuta scrapers independientes como subprocesos, con límite de concurrencia y cola de pendientes.
7. **Persistencia local:** cada tienda mantiene una base SQLite propia y archivos de progreso/reportes.
8. **Sincronización cloud:** sube productos, estados y código de scrapers a Supabase.
9. **Memoria evolutiva:** conserva patrones exitosos, anti-patrones y parámetros de URL que deben ignorarse.
10. **Supervisor y auditor:** detectan incidentes, reintentan, solicitan reparaciones a Gemini y pueden reiniciar el worker.
11. **Notificaciones:** envía eventos relevantes a Telegram.
12. **Cierre preventivo:** antes de alcanzar el límite de ejecución cloud, detiene procesos, reencola tiendas pendientes y sincroniza datos.

## Arquitectura

El proyecto se organiza en cinco capas:

| Capa | Módulos | Responsabilidad |
|---|---|---|
| Configuración | `config.py` | Variables de entorno, modelos, límites, nombres de tablas y rutas. |
| Descubrimiento y generación | `generador/` | Triaje, radiografía, generación de código y validación de scrapers. |
| Orquestación | `generar_scrapers_no_vtex.py`, `supervisor_guardian.py` | Coordinar generación, ejecución, supervisión y recuperación. |
| Servicios compartidos | `core/` | Gemini, Supabase, Telegram, procesos, progreso y reloj cloud. |
| Scrapers generados | `scrapers_generados/` (creado en ejecución) | Código ejecutable, bases SQLite y logs por tienda. |

### Diagrama general

```mermaid
flowchart TD
    A[Entrada: URLs con EAN verificado] --> B[Triaje de tiendas NO-VTEX]
    B --> C[Radiografía HTML / JSON-LD / sitemap]
    C --> D[Memoria evolutiva + prompt]
    D --> E[Pool de claves Gemini]
    E --> F[Generación de scraper Python]
    F --> G[Validación de código y extracción]
    G -->|No válido| H[Reintento con feedback]
    H --> E
    G -->|Incidente| I[Supervisor Guardián]
    I --> J[Gemini: diagnóstico y reparación]
    J --> F
    G -->|Válido: mínimo 10 productos| K[Promoción y ejecución]
    K --> L[Subprocesos concurrentes]
    L --> M[SQLite por tienda]
    M --> N[Sincronización Supabase]
    I --> O[Auditor vivo / watchdog]
    O --> I
    I --> P[Telegram: alertas y resumen]
```

## Flujo de ejecución

### 1. Preparación de la entrada

El generador busca `urls_con_ean_verificado.json` en el directorio de trabajo o en la ruta relativa configurada en el código. Como alternativa, intenta recuperar el objeto `urls_con_ean_verificado` desde la tabla de estado de Supabase.

La estructura esperada contiene principalmente:

- `tiendas_agrupadas`: tiendas agrupadas por dominio.
- `dominio`: dominio de la tienda.
- `plataforma`: plataforma detectada.
- `urls_muestra`: URLs de producto con EAN y datos de referencia.

También puede normalizar listas bajo las claves `urls`, `resultados` o `items`.

### 2. Triaje

`generador/triaje.py` consolida las entradas por dominio y elimina las tiendas identificadas como VTEX. El puntaje de conveniencia considera, entre otros factores:

- Dominio argentino (.ar).
- Cantidad de URLs de muestra con EAN.
- Historial de éxitos para la plataforma.
- Rubros de interés comercial.

Se excluyen dominios bloqueados, determinados TLD extranjeros y tiendas ya completadas, saltadas o descartadas. Las candidatas se procesan de mayor a menor puntaje.

### 3. Radiografía

`generador/radiografia.py` descarga una URL representativa y reúne señales para que Gemini entienda cómo está construida la tienda:

- JSON-LD / Schema.org.
- Meta tags relevantes.
- Breadcrumbs y navegación.
- H1 y nodos HTML candidatos.
- Fragmentos HTML alrededor del EAN conocido.
- Enlaces internos.
- Información disponible de sitemap.

Los sensores evolutivos permiten ajustar qué señales se buscan y qué parámetros de URL se consideran basura.

### 4. Síntesis del scraper

`generador/sintetizador.py` construye un prompt con las reglas de extracción, la radiografía, los patrones exitosos y los anti-patrones. La respuesta de Gemini debe incluir estrategia, análisis y código delimitados por marcadores.

El código se limpia y compila antes de guardarse. El contrato esperado incluye:

- Función `extraer_producto(url, html)`.
- Extracción de EAN real desde el contenido de la tienda.
- Nombre, marca, categoría principal y subcategoría.
- Soporte de una o varias variantes de producto.
- Persistencia SQLite y argumentos CLI compatibles.
- Paginación y exploración de sitemaps/enlaces.

### 5. Validación

`generador/validador.py` verifica que el scraper:

- Importe correctamente y exponga `extraer_producto`.
- Extraiga al menos un producto válido de la página de muestra.
- No fabrique EAN.
- Tenga soporte de paginación y separación de cola prioritaria/secundaria.
- Pueda ejecutar una prueba real y guardar al menos **10 productos válidos** en SQLite dentro del timeout configurado.

Un scraper que no supera la validación no se incorpora a la ejecución normal. El generador puede intentar producirlo nuevamente con el error y los logs anteriores como feedback.

### 6. Ejecución concurrente

Una vez validado, el scraper se promueve y se lanza como subproceso independiente. `core/procesos.py` administra:

- Máximo de procesos simultáneos.
- Cola de tiendas pendientes.
- PID de procesos activos.
- Logs por tienda.
- Detención de procesos y grupos de procesos.

Cada scraper recibe su propia ruta SQLite mediante `--db`.

### 7. Sincronización

`core/supabase_sync.py` lee productos pendientes de las bases locales, valida EAN y campos requeridos, y realiza upsert por EAN en Supabase. También sincroniza el estado del pipeline y respalda/restaura los scrapers generados.

### 8. Supervisión y reparación

`supervisor_guardian.py` ejecuta el worker, consume sus logs y vigila su actividad. Ante incidentes de scraping, prepara contexto (error, logs, radiografía y código) y solicita a Gemini un plan de reparación. Las soluciones aceptadas se aplican y se registra el aprendizaje asociado.

---

## Estructura del repositorio

```text
.
├── .github/
│   └── workflows/
│       ├── pipeline_cloud.yml
│       └── test_pipeline.yml
├── core/
│   ├── gemini_pool.py
│   ├── memoria_evolutiva.py
│   ├── procesos.py
│   ├── supabase_sync.py
│   ├── telegram_notifier.py
│   └── tiempo_cloud.py
├── generador/
│   ├── radiografia.py
│   ├── sintetizador.py
│   ├── triaje.py
│   └── validador.py
├── supervisor/
│   ├── auditor_vivo.py
│   ├── chat_ui.py
│   └── reparador.py
├── config.py
├── extractor_base.py
├── generar_scrapers_no_vtex.py
├── supervisor_guardian.py
├── test_cloud_pipeline.py
├── requirements.txt
├── urls_con_ean_verificado.json
└── urls_verificadas.txt
```

Los directorios `scrapers_generados/` y `.backups/`, así como varios archivos de progreso, se crean o utilizan durante la ejecución y no forman parte necesariamente del checkout inicial.

### Responsabilidad de los módulos

- **`config.py`:** carga `.env`, detecta modo cloud, define modelos Gemini, claves de integración, límites de tiempo/concurrencia y rutas.
- **`core/gemini_pool.py`:** descubrimiento y rotación de claves, cooldown, reintentos, caché y estadísticas de tokens.
- **`core/supabase_sync.py`:** cliente Supabase, sincronización de productos SQLite, persistencia de estado y respaldo/restauración de código.
- **`core/memoria_evolutiva.py`:** progreso, patrones y sensores locales/remotos; escritura JSON atómica y fusión de memoria.
- **`core/procesos.py`:** lanzamiento, seguimiento, cola y terminación de scrapers.
- **`core/telegram_notifier.py`:** notificaciones mediante Bot API.
- **`core/tiempo_cloud.py`:** cronómetro y umbral de cierre preventivo.
- **`generador/triaje.py`:** normalización, filtrado y ordenamiento de tiendas.
- **`generador/radiografia.py`:** inspección de páginas y señales de extracción.
- **`generador/sintetizador.py`:** prompt y generación del código de scraping.
- **`generador/validador.py`:** pruebas de extracción, EAN, campos, SQLite y paginación.
- **`supervisor_guardian.py`:** proceso supervisor principal y recuperación.
- **`supervisor/auditor_vivo.py`:** auditoría continua y detección de anomalías.
- **`supervisor/reparador.py`:** interpretación de incidentes y aplicación de reparaciones propuestas.
- **`supervisor/chat_ui.py`:** interfaz de supervisión interactiva cuando el entorno permite abrirla.
- **`generar_scrapers_no_vtex.py`:** worker de generación, validación y lanzamiento.
- **`extractor_base.py`:** extractor/descubridor base que produce la entrada de URLs con EAN verificado.
- **`test_cloud_pipeline.py`:** prueba controlada de red, Gemini, Supabase y Telegram.

---

## Requisitos

- Python **3.11** (es la versión configurada en GitHub Actions).
- Acceso de red a las tiendas que se desean inspeccionar.
- Proyecto de Google AI Studio / Gemini con una o más API keys.
- Proyecto Supabase y tablas compatibles con las operaciones del código.
- Bot de Telegram y chat de destino, si se desean notificaciones.
- GitHub Actions habilitado para ejecutar los workflows cloud.

Dependencias declaradas en `requirements.txt`:

- `google-genai`
- `supabase`
- `requests`
- `beautifulsoup4`
- `pydantic`
- `python-dotenv`

## Instalación

Clonar el repositorio:

```bash
git clone https://github.com/nehuenaguirre1997-blip/scraper-normalizador-cloud-test.git
cd scraper-normalizador-cloud-test
```

Crear y activar un entorno virtual:

```bash
python -m venv .venv
```

Linux/macOS:

```bash
source .venv/bin/activate
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
```

Instalar dependencias:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Crear un archivo `.env` en la raíz con las variables necesarias (ver la siguiente sección). El archivo está excluido por `.gitignore`.

## Configuración y secretos

La configuración se centraliza en `config.py`, que ejecuta `load_dotenv()`. Las variables de entorno tienen prioridad sobre los valores por defecto.

### Variables principales

| Variable | Uso | Valor por defecto / requisito |
|---|---|---|
| `GEMINI_API_KEY` | Clave primaria de Gemini. | Necesaria para generación/reparación. |
| `GEMINI_API_KEY_2` … `GEMINI_API_KEY_6` | Claves adicionales para el pool cloud. | Opcionales. |
| `GEMINI_API_KEYS` | Claves adicionales separadas por coma, punto y coma o espacios. | Opcional; implementada en el pool. |
| `GEMINI_MODEL` | Modelo preferido. | `gemini-3.5-flash-lite`. |
| `TIMEOUT_GEMINI_SEG` | Timeout de consulta Gemini. | 45 segundos. |
| `SUPABASE_URL` | URL del proyecto Supabase. | Necesaria para sincronización. |
| `SUPABASE_KEY` | Clave API usada por el cliente Supabase. | Necesaria para sincronización. |
| `SUPABASE_SERVICE_ROLE_KEY` | Alternativa a `SUPABASE_KEY` en la configuración principal. | Opcional; tratar como secreto privilegiado. |
| `SUPABASE_TABLA_PRODUCTOS` | Tabla destino de productos. | `productos`. |
| `SUPABASE_TABLA_ESTADO` | Tabla de estado/progreso. | `pipeline_estado`. |
| `SUPABASE_BATCH_SIZE` | Filas procesadas por lote SQLite. | 60. |
| `TELEGRAM_BOT_TOKEN` | Token del bot de Telegram. | Opcional para notificaciones. |
| `TELEGRAM_CHAT_ID` | Chat de destino general. | Opcional. |
| `TELEGRAM_TEST_CHAT_ID` | Chat de pruebas; tiene prioridad sobre el general. | Opcional. |
| `MODO_CLOUD` | Fuerza el modo cloud si vale `1`. | `0`. |
| `MAX_RUNTIME_MIN` | Duración máxima antes del cierre preventivo. | 335 en cloud detectado; 0 en local. |
| `MARGEN_CIERRE_SEG` | Margen para iniciar cierre y sincronización. | 480 segundos. |
| `MAX_PROCESOS_SIMULTANEOS` | Máximo de scrapers paralelos. | 6 en cloud; 10 local. |
| `INTERVALO_AUDITORIA_VIVA_SEG` | Intervalo del auditor. | 90 segundos. |

`EN_CLOUD` se activa si `GITHUB_ACTIONS=true` o `MODO_CLOUD=1`.

### Ejemplo de archivo .env

```dotenv
GEMINI_API_KEY=tu_clave_gemini
GEMINI_API_KEY_2=
GEMINI_MODEL=gemini-3.5-flash-lite

SUPABASE_URL=https://TU_PROYECTO.supabase.co
SUPABASE_KEY=tu_clave_supabase

TELEGRAM_BOT_TOKEN=tu_token_de_bot
TELEGRAM_CHAT_ID=tu_chat_id
TELEGRAM_TEST_CHAT_ID=

# Ajustes locales opcionales
MAX_PROCESOS_SIMULTANEOS=10
MAX_RUNTIME_MIN=0
```

No copies literalmente valores de ejemplo. No subas el archivo `.env` al repositorio.

### GitHub Secrets

Para el workflow principal, crear en **Settings → Secrets and variables → Actions** los siguientes repository secrets:

- `GEMINI_API_KEY`
- `GEMINI_API_KEY_2` … `GEMINI_API_KEY_6` (si se utilizan)
- `SUPABASE_URL`
- `SUPABASE_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_TEST_CHAT_ID`

El workflow de prueba también lee `GEMINI_API_KEY`, `SUPABASE_URL`, `SUPABASE_KEY`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_TEST_CHAT_ID` como variables obligatorias del entorno.

---

## Ejecución local

### Ejecutar el worker de generación

```bash
python generar_scrapers_no_vtex.py
```

En modo interactivo pregunta cuántas tiendas pendientes procesar. Para procesar automáticamente todas las candidatas:

```bash
python generar_scrapers_no_vtex.py --auto
```

### Ejecutar el supervisor

```bash
python supervisor_guardian.py
```

El supervisor inicia el worker en modo automático, restaura scrapers respaldados en Supabase, gestiona subprocesos, lanza el auditor y atiende incidentes. En entornos compatibles también puede abrir la interfaz de chat de supervisión.

### Ejecutar un scraper generado

Los scrapers se guardan en `scrapers_generados/`. El contrato del generador contempla:

```bash
python scrapers_generados/scraper_DOMINIO.py --max-productos 10 --db scrapers_generados/test_DOMINIO.db
```

`--max-productos 0` representa ejecución sin límite explícito de productos para el scraper generado. Los argumentos concretos dependen del código generado y validado.

---

## Ejecución en GitHub Actions

### Pipeline principal

Workflow: `.github/workflows/pipeline_cloud.yml`

Se ejecuta manualmente desde **Actions → Pipeline Scraping y Normalizacion Cloud → Run workflow**. El job:

1. Clona el repositorio.
2. Restaura/cachea bases SQLite de scrapers cuando hay una clave compatible.
3. Configura Python 3.11.
4. Instala `requirements.txt`.
5. Inyecta secretos como variables de entorno.
6. Ejecuta `python supervisor_guardian.py`.

El workflow configura `MODO_CLOUD=1`, `MAX_RUNTIME_MIN=15` y `MARGEN_CIERRE_SEG=120`. Aunque el código de configuración tiene un valor predeterminado cloud de 335 minutos, el workflow lo sobrescribe explícitamente a 15 minutos. El job tiene `timeout-minutes: 20` y ejecuta primero las pruebas unitarias de protección del cierre (`python -m unittest discover -s tests -v`).

La concurrencia está agrupada como `pipeline-no-vtex-cloud-v2` y `cancel-in-progress: false`. El sufijo v2 separa las nuevas ejecuciones de una posible corrida antigua que haya quedado reteniendo el grupo anterior.

### Workflow de prueba

Workflow: `.github/workflows/test_pipeline.yml`

También es manual. Permite indicar:

- `url_objetivo`: URL de prueba de conectividad (por defecto `https://httpbin.org/get`).
- `max_items`: máximo de elementos de muestra (por defecto 5).

Ejecuta `test_cloud_pipeline.py` y comprueba el recorrido de prueba de red, validación EAN, Gemini, upsert en `productos_test` y notificación Telegram. La prueba utiliza un conjunto de productos de muestra incluido en el propio script; la URL objetivo se usa para comprobar conectividad, no para extraer esos productos.

---

## Watchdog de GitHub Actions desde Google Apps Script

El código actualizado del watchdog se encuentra en `ops/mantenerPipelineCloudActivo.gs`. Este archivo debe copiarse al proyecto de Google Apps Script que contiene el trigger; **subirlo al repositorio no actualiza automáticamente el proyecto de Apps Script**.

### Propiedades del proyecto Apps Script

Configurar en **Project Settings → Script Properties**:

| Propiedad | Obligatoria | Uso |
|---|---:|---|
| `GITHUB_PAT` | Sí | Token GitHub con permiso **Actions: Read and write** para este repositorio. |
| `GEMINI_API_KEY` | No | Habilita el diagnóstico explicativo de Gemini cuando una ejecución está estancada. |
| `GEMINI_MODEL` | No | Modelo Gemini; por defecto `gemini-3.5-flash-lite`. |
| `TELEGRAM_BOT_TOKEN` | No | Bot para alertas del watchdog. |
| `TELEGRAM_TEST_CHAT_ID` | No | Chat preferido para alertas; fallback: `TELEGRAM_CHAT_ID`. |

No escribir estos valores directamente en el código ni en el repositorio. Para un fine-grained PAT, habilitar Actions con acceso de lectura y escritura. Para un token clásico, verificar los scopes requeridos por la API de Actions y workflow dispatch.

### Activación

1. Copiar el contenido de `ops/mantenerPipelineCloudActivo.gs` al editor del proyecto Apps Script.
2. Configurar las Script Properties anteriores.
3. Ejecutar manualmente `mantenerPipelineCloudActivo` una vez y autorizar los permisos solicitados.
4. Ejecutar `activarVigilanciaCada5Min` una sola vez para crear el trigger periódico.

`activarVigilanciaCada15Min` se mantiene como alias compatible y también instala el trigger recomendado de 5 minutos. `pausarVigilancia` elimina solamente triggers asociados a `mantenerPipelineCloudActivo`, sin borrar otros triggers del proyecto.

### Política de recuperación

- Una corrida en `queued`, `requested` o `pending` durante 30 minutos se considera estancada.
- Una corrida `in_progress` que supere 25 minutos se considera estancada; el workflow tiene un límite de job de 20 minutos.
- Las corridas `waiting` se notifican luego de 90 minutos, pero no se cancelan automáticamente porque podrían requerir aprobación.
- El watchdog intenta primero la cancelación normal y recurre a `force-cancel` solo si la corrida no termina; verifica el estado terminal antes de disparar otra ejecución.
- Se permiten como máximo dos recuperaciones automáticas por ventana de seis horas. Si se supera el límite, el sistema se detiene y notifica para evitar un bucle de cancelaciones y reintentos.
- El disyuntor detiene nuevos dispatch cuando las últimas tres corridas fallan en menos de 120 segundos.
- Gemini recibe únicamente metadatos no secretos de la ejecución y aporta diagnóstico; no decide ni ejecuta operaciones destructivas.

### Diagnóstico y autorreparación en Python

El supervisor ya utiliza Gemini a través de `core/gemini_pool.py` y `supervisor/reparador.py` para analizar fallos de scraping, logs, radiografías y anomalías detectadas por `supervisor/auditor_vivo.py`. Las reparaciones de scrapers siguen sujetas a validación. El watchdog externo cubre un caso diferente: una corrida de GitHub que todavía no obtuvo runner y, por lo tanto, no puede ejecutar el diagnóstico Python.

## Datos y persistencia

### Archivos locales

| Archivo / ruta | Propósito |
|---|---|
| `urls_con_ean_verificado.json` | Entrada de tiendas y URLs de muestra. |
| `urls_verificadas.txt` | Lista de URLs verificadas generada por el extractor base. |
| `progreso_scrapers.json` | Tiendas completadas, saltadas, descartadas y cola. |
| `reporte_scrapers_no_vtex.json` | Reporte de scrapers generados y resultados. |
| `memoria_patrones.json` | Patrones exitosos, anti-patrones y reglas evolutivas. |
| `sensores_radiografia.json` | Señales y parámetros detectados para la radiografía. |
| `ultimo_incidente.json` | Contexto del último incidente escalado al Guardián. |
| `estado_auditoria_viva.json` | Estado de la auditoría continua. |
| `scrapers_generados/datos_*.db` | Base SQLite por tienda. |
| `scrapers_generados/scraper_*.py` | Código generado por tienda. |
| `scrapers_generados/log_*.txt` | Log individual del scraper. |

### Tablas Supabase utilizadas

El código espera que existan tablas y columnas compatibles con estas operaciones:

- **`productos`** (configurable): upsert de productos por `ean`. Campos escritos: `ean`, `nombre`, `marca`, `cat1`, `cat2`, `precio`, `url`, `tienda`, `scraped_at`, `auditado`.
- **`pipeline_estado`** (configurable): estado JSON almacenado por `clave`, con `payload` y `updated_at`. Claves usadas incluyen `progreso_scrapers`, `memoria_patrones`, `sensores_radiografia` y `urls_con_ean_verificado`.
- **`scrapers_codigo`**: respaldo de código generado, con `archivo`, `codigo` y `updated_at`.
- **`productos_test`**: tabla independiente usada por el workflow de prueba; requiere `ean` como clave primaria o restricción unique y columnas compatibles con los productos normalizados.

Este README describe las operaciones que hace el cliente; no reemplaza las migraciones o el esquema SQL de tu proyecto Supabase. Verifica que los tipos, restricciones únicas y políticas RLS sean compatibles antes de ejecutar.

### SQLite por tienda

El validador espera una tabla `productos` con columnas:

`ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT`.

El sincronizador agrega `sincronizado_supabase` si todavía no existe. Los productos se leen por lotes y se marcan sincronizados después del procesamiento local.

---

## Integraciones y autenticación

Este repositorio **no implementa un sistema de autenticación de usuarios de una aplicación web**. No se observan endpoints de login, registro, sesiones de usuario, JWT propios, cookies de sesión ni middleware de autorización para usuarios finales. La autenticación presente es la de servicios externos mediante credenciales de API.

### Gemini

- El pool lee `GEMINI_API_KEY`, `GEMINI_API_KEY_2`, etc., y también la lista `GEMINI_API_KEYS`.
- Ordena las claves por índice y elimina duplicados.
- Crea un cliente `genai.Client(api_key=...)` para la solicitud.
- Ante respuestas 429 / `RESOURCE_EXHAUSTED`, aplica un cooldown temporal a esa clave.
- Ante 503 / `UNAVAILABLE`, reintenta y puede poner la clave en cooldown.
- La respuesta se cachea en memoria por hash del prompt durante el TTL configurado.
- No se persisten las claves ni se generan tokens de usuario en el proyecto.

### Supabase

- Se crea un cliente con `create_client(SUPABASE_URL, SUPABASE_KEY)`.
- La configuración acepta `SUPABASE_KEY` o, como alternativa, `SUPABASE_SERVICE_ROLE_KEY`.
- El script de prueba documenta expresamente el uso de una service-role key.
- El código no implementa un flujo OAuth ni obtiene tokens de sesión de usuarios. La biblioteca Supabase gestiona las credenciales/tokens de acceso al servicio a partir de la clave configurada.

**Importante:** una service-role key es privilegiada y puede omitir controles RLS según la configuración de Supabase. Debe permanecer exclusivamente en secretos del servidor/CI y nunca exponerse en frontend, logs o repositorios públicos. Si se usa una clave anon/publishable, las políticas RLS deben permitir explícitamente las operaciones necesarias.

### Telegram

- Se usa `TELEGRAM_BOT_TOKEN` para llamar al endpoint Bot API `sendMessage`.
- El identificador de chat se toma de `TELEGRAM_TEST_CHAT_ID` si está definido; en caso contrario, de `TELEGRAM_CHAT_ID`.
- El token forma parte de la URL de la API de Telegram; por eso no deben registrarse URLs completas ni imprimirse el token.
- No hay login de usuarios de Telegram ni gestión de sesiones: el bot envía mensajes al chat configurado.

### GitHub Actions

- Los secretos se inyectan en el entorno del proceso durante el job.
- `actions/checkout@v4` usa el mecanismo de autenticación de GitHub Actions para descargar el repositorio. El workflow no configura un token propio de aplicación para los servicios de este pipeline.
- No se implementa autenticación de usuarios contra GitHub desde el código Python.

### Flujo resumido de credenciales

```mermaid
flowchart LR
    A[GitHub Actions Secrets o .env local] --> B[Variables de entorno]
    B --> C[config.py]
    C --> D[Pool Gemini]
    C --> E[Cliente Supabase]
    C --> F[Notificador Telegram]
    D --> G[API Gemini]
    E --> H[Proyecto Supabase]
    F --> I[Telegram Bot API]
```

---

## Validaciones y reglas de extracción

### EAN GS1

El validador acepta códigos numéricos de 8, 12, 13 o 14 dígitos y verifica el dígito de control mediante GS1 Módulo 10. Descarta códigos internos/de balanza dentro de los rangos configurados (por ejemplo, prefijos 20–29 para EAN-13 y ciertos EAN-8/12 que comienzan con 2).

**No se deben inventar EAN ni derivarlos de SKU, IDs internos o URLs.** El EAN debe estar presente en los datos reales de la tienda.

### Campos requeridos

Para que un producto sea válido se requieren:

- `ean`
- `nombre`
- `marca`
- `cat1`
- `cat2`

Se descartan valores vacíos y categorías de navegación como `Inicio`, `Home`, `Tienda`, `Productos`, `Catálogo`, `General` y equivalentes. Si hay categoría principal válida pero falta subcategoría, se utiliza la principal como segundo nivel.

### Paginación y cobertura

El generador exige señales de paginación en el código y una estrategia que priorice URLs de fichas conocidas frente a enlaces secundarios. Las reglas del prompt incluyen exploración de sitemaps, categorías, subcategorías y marcas, normalización de parámetros de tracking y límites de seguridad para evitar crawling infinito.

El prompt también exige un mecanismo de corte ante muchas páginas visitadas sin productos guardados.

---

## Supervisión, recuperación y cierre cloud

- **Watchdog del worker:** reinicia el worker si deja de emitir actividad durante el umbral configurado.
- **Auditor vivo:** ejecuta en un hilo separado y puede solicitar reinicios o acciones de supervisión.
- **Reparación con Gemini:** ante fallos, el Guardián envía el error, logs, radiografía y parte del código para generar una solución.
- **Límites de reintentos:** el supervisor evita insistir indefinidamente sobre una tienda que no mejora y puede marcarla como saltada.
- **Persistencia:** el progreso se escribe localmente de forma atómica y se sincroniza con Supabase.
- **Cierre limpio:** reencola scrapers activos, detiene procesos, sincroniza SQLite, respalda el código y los estados, genera un resumen y notifica a Telegram.

Los scrapers se pueden retomar en una ejecución posterior siempre que sus bases y estado estén disponibles localmente o se puedan restaurar desde Supabase.

---

## Pruebas

### Prueba cloud integrada

Desde GitHub:

1. Abrir **Actions**.
2. Seleccionar **Test Scraper y Normalizador Cloud**.
3. Pulsar **Run workflow**.
4. Opcionalmente indicar `url_objetivo` y `max_items`.
5. Revisar los logs del job y el mensaje de Telegram.

La prueba filtra EAN inválidos, normaliza la muestra con Gemini, guarda el resultado en `productos_test` y notifica el resumen.

### Pruebas locales

No se declara un framework de testing (como pytest) en `requirements.txt`. El archivo `test_cloud_pipeline.py` es un script de integración que requiere variables de entorno y servicios externos; no es una suite unitaria aislada.

---

## Solución de problemas

| Síntoma | Causa probable | Qué revisar |
|---|---|---|
| No se detectan claves Gemini | Variables ausentes o vacías. | `GEMINI_API_KEY*`, GitHub Secrets y nombres exactos. |
| Errores 429 de Gemini | Cuota/rate limit agotado. | Cuotas del proyecto; pool y cooldown; distribuir carga entre claves legítimas. |
| Errores 503 / UNAVAILABLE | Indisponibilidad temporal del servicio. | Reintentos, modelo configurado y estado de Gemini. |
| No conecta con Supabase | URL/clave incorrectas o secretos ausentes. | `SUPABASE_URL`, `SUPABASE_KEY`, permisos y conectividad. |
| Upsert rechazado | Tabla, columnas o restricciones incompatibles. | Esquema de `productos` / `productos_test` y unique de `ean`. |
| No aparecen productos válidos | EAN ausente/inválido, marca o categorías basura. | HTML, JSON-LD, radiografía y diagnóstico SQLite. |
| Scraper falla por paginación | El código generado no cumple el contrato. | `verificar_soporte_paginacion` y prompt del sintetizador. |
| Worker se reinicia | Falta de latido, incidente o reinicio solicitado. | Logs de Guardián, auditor y worker. |
| Scraper no inicia | Código inexistente, proceso activo o límite alcanzado. | `scrapers_generados/`, PID y cola. |
| No llegan mensajes Telegram | Token/chat ID ausente o inválido. | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_TEST_CHAT_ID` / `TELEGRAM_CHAT_ID`. |
| No se reanuda el progreso | Estado cloud no disponible o DB no restaurada. | Tablas `pipeline_estado` / `scrapers_codigo`, secrets y cache del workflow. |

---

## Seguridad

- Mantener `.env` fuera del control de versiones. El repositorio ya lo incluye en `.gitignore`.
- Guardar claves de Gemini, Supabase y Telegram en GitHub Actions Secrets o en un gestor de secretos local.
- Nunca incluir secretos en prompts, código generado, archivos JSON de progreso, logs o reportes.
- No usar una service-role key en aplicaciones cliente. Restringirla al entorno de ejecución confiable.
- Configurar RLS y permisos mínimos en Supabase; verificar también qué tablas necesitan acceso privilegiado.
- Rotar inmediatamente cualquier clave que haya sido publicada accidentalmente y eliminarla del historial cuando corresponda.
- Limitar quién puede ejecutar workflows manuales, ya que pueden consumir cuotas y escribir en Supabase.
- Revisar el código generado antes de ejecutarlo en entornos sensibles. El scraper generado se ejecuta como subproceso con el mismo entorno de variables que hereda del worker; por tanto, no debe tratarse como código aislado o sandboxed.
- Respetar términos de uso, controles de acceso, límites de frecuencia y normativa aplicable de los sitios consultados.

## Limitaciones y consideraciones

1. El README documenta el comportamiento observado en el código del repositorio; no presupone que existan endpoints o mecanismos no implementados.
2. No hay autenticación de usuarios finales, gestión de roles, sesiones web ni JWT propios.
3. El pipeline principal necesita una fuente de entrada válida (`urls_con_ean_verificado.json` local o estado cloud).
4. La sincronización depende de que las tablas y columnas de Supabase coincidan con las operaciones realizadas por el cliente.
5. El workflow principal sobrescribe el límite cloud a 15 minutos, aunque `config.py` tenga un default general de 335 minutos.
6. La prueba cloud usa productos de muestra definidos en el código; la URL de entrada es una comprobación de conectividad, no una fuente real de catálogo.
7. La generación con IA puede producir código incorrecto. La validación reduce el riesgo, pero no equivale a una auditoría de seguridad completa.

---


## Aprendizaje evolutivo, archivo VTEX y rendimiento

### Archivo VTEX separado

El triaje conserva las tiendas y registros cuya plataforma es VTEX en urls_vtex_analisis.json. El archivo se sobrescribe atómicamente en cada triaje y contiene el indicador usable_en_scraping: false. Es material de consulta para análisis manual; el worker no lo utiliza como entrada. La fuente original urls_con_ean_verificado.json no se modifica ni se borran sus URLs. Además, se guarda en Supabase bajo la clave urls_vtex_analisis y se publica como artefacto de la corrida de GitHub Actions durante 30 días. El paso de artefacto se ejecuta después del supervisor.

### Cómo se construye el prompt de extracción

El prompt final de cada tienda se compone en este orden:

1. Contrato global de extracción: campos, EAN GS1 real, CLI/SQLite, paginación, sitemaps, cola priorizada, límites y comportamiento AIMD.
2. Memoria evolutiva: patrones validados de la plataforma, patrones globales, reglas preventivas, antipatrones y categorías de fallos recurrentes.
3. Sensores de radiografía: ponderaciones de keywords de EAN/marca/categoría, breadcrumbs, meta tags, límites de captura y fuentes que funcionaron para la plataforma.
4. Radiografía de la tienda: HTML y JSON-LD observados, nodos relevantes, evidencias de EAN, breadcrumbs, enlaces internos, sitemap y parámetros sospechosos.
5. Feedback del intento anterior y logs recientes, cuando se está corrigiendo una generación.

La caché del prompt incluye una huella SHA-256 del contenido completo. Una modificación de memoria, sensores o radiografía produce una clave distinta y evita reutilizar una respuesta vieja para la misma tienda/EAN.

### Cómo aprende el sistema

- Cada rechazo de validación se clasifica (por ejemplo PRIORITY_QUEUE, PAGINATION, EAN_NOT_FOUND, MISSING_BRAND, BAD_CATEGORY, SYNTAX, SQLITE o TIMEOUT) y se guarda con plataforma, frecuencia, fecha, dominio y prevención propuesta.
- Los fallos actualizan los sensores de forma acotada. Por ejemplo, fallos de marca elevan el peso de brand/marca/manufacturer; fallos de EAN amplían las palabras clave y la ventana de contexto; fallos de paginación elevan el presupuesto de enlaces internos, siempre con topes.
- Los scrapers validados actualizan patrones de extracción y registran qué fuentes de datos dieron resultado.
- La memoria local y la remota se fusionan por claves y patrones, sin reemplazar una lista de patrones de plataforma por otra incompleta. Los contadores se fusionan usando el máximo para evitar sumar dos veces el mismo respaldo.
- El reparador del Guardián recibe la misma memoria que el sintetizador. La clave de caché del reparador también incorpora una huella de memoria.
- Los fallos de sincronización de la memoria dejan un log interno con límite de frecuencia para que no pasen inadvertidos ni generen spam.

La memoria es una ayuda basada en evidencia histórica, no una garantía de que dos sitios con la misma plataforma tengan el mismo HTML. La radiografía actual de cada dominio sigue teniendo prioridad sobre un patrón viejo.

### Validador reforzado

- La comprobación de paginación/cola usa AST de Python para comprobar llamadas ejecutables y señales de paginación; no acepta un comentario que solo mencione appendleft() o append().
- Se exige la función extraer_producto.
- Cuando hay EAN de referencia, el scraper debe devolver exactamente ese EAN en la ficha examinada.
- La auditoría consulta exclusivamente el archivo indicado con --db; no puede tomar por error otra DB reciente del directorio.
- La salida de la ejecución de prueba se escribe en un archivo de log mientras se supervisa SQLite, evitando el bloqueo por un stdout=PIPE no drenado.
- La prueba mantiene los controles de EAN GS1, marca y categorías válidas, y exige al menos 10 productos válidos.

### Deadline cloud y auto-reinicio del Guardián

El inicio de la ventana de ejecución se persiste en la variable de entorno PIPELINE_START_EPOCH. Los procesos worker y los autoreinicios mediante os.execv heredan el mismo valor, por lo que reiniciar el Guardián no renueva los 15 minutos disponibles. Al alcanzarse el margen de cierre, el deadline tiene prioridad sobre cualquier autoreinicio del Guardián o del worker. Un autoreinicio del supervisor conserva los scrapers de background y sus PIDs registrados; no los mata solo por recargar el proceso supervisor.

El pool de Gemini utiliza el timeout HTTP del SDK directamente. No se envuelve la llamada síncrona en ThreadPoolExecutor, cuyo context manager podía esperar a que finalizara un hilo incluso después de vencer el timeout del Future.

### Logs internos por Telegram

El Guardián conserva los últimos mensajes de CMD/worker y, cada 300 segundos, combina esa salida con las últimas líneas de los logs de scrapers activos. Envía a Telegram un máximo de 10 líneas, con secretos conocidos redactados. Se requiere que TELEGRAM_BOT_TOKEN y TELEGRAM_TEST_CHAT_ID o TELEGRAM_CHAT_ID estén configurados en GitHub Secrets.

### Paralelismo y velocidad

La concurrencia cloud configurada pasa a 8 scrapers simultáneos (antes 6), con MAX_PROCESOS_SIMULTANEOS como variable de ajuste. Esto es un aumento moderado para tareas HTTP mayormente I/O-bound. No equivale a crear más procesos de generación Gemini: la generación/validación de tiendas sigue siendo secuencial, mientras que los scrapers ya promovidos descargan en background.

No se aumenta sin límite la concurrencia porque puede empeorar 429/403/503, consumo de memoria, escrituras SQLite y carga de los sitios de destino. Medir al menos dos o tres ejecuciones con 8 procesos y comparar productos nuevos/minuto, errores HTTP, tiempo de validación y memoria antes de subir más. La cola ahora conserva una tienda pendiente cuando falla un lanzamiento por carrera o por falta de slot.

### Pruebas automáticas nuevas

tests/test_evolution_learning.py cubre fusión de memoria por plataforma, clasificación de errores, archivo VTEX no ejecutable, validación AST, EAN GS1 y aislamiento de la DB de prueba. Se ejecuta con:

python -m unittest discover -s tests -v

 solamente.

### Límite de la migración histórica

La nueva lógica evita futuras escrituras extranjeras en el catálogo principal. No puede reconstruir automáticamente los metadatos que una observación extranjera pudiera haber sobrescrito antes de esta versión. Para recuperar esos datos hay que contrastar las SQLite por tienda, los respaldos y los registros históricos disponibles.

## Licencia

No se identifica un archivo de licencia en el repositorio. Hasta que se agregue uno, no debe asumirse una licencia open source específica.

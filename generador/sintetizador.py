import ast
import hashlib
import json
import re
from typing import Any, Dict, List, Tuple

from config import MEMORIA_PATRONES_FILE
from core.gemini_pool import consultar_gemini_con_pool
from core.memoria_evolutiva import LOCK_ESTADO, _leer_o_hidratar_json
from generador.radiografia import cargar_sensores_evolutivos

DEFAULT_MEMORIA: Dict[str, Any] = {
    "version": 3,
    "total_exitos": 0,
    "plataformas": {},
    "infraestructuras": {},
    "patrones_globales": [],
    "anti_patrones": {},
    "reglas_evolutivas_globales": [],
    "errores_recurrentes": [],
}



def normalizar_imports_urllib_locales(codigo: str) -> str:
    """Mueve imports de urllib.parse dentro de funciones al módulo para evitar sombreado local."""
    try:
        arbol = ast.parse(codigo)
    except SyntaxError:
        return codigo

    padres = {}
    for padre in ast.walk(arbol):
        for hijo in ast.iter_child_nodes(padre):
            padres[hijo] = padre

    nombres_modulo = set()
    nombres_locales = []
    lineas_a_eliminar = []
    lineas = codigo.splitlines(keepends=True)

    for nodo in ast.walk(arbol):
        if not isinstance(nodo, ast.ImportFrom) or nodo.module != "urllib.parse":
            continue
        ancestro = padres.get(nodo)
        dentro_funcion = False
        while ancestro is not None:
            if isinstance(ancestro, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                dentro_funcion = True
                break
            ancestro = padres.get(ancestro)

        nombres = [f"{item.name} as {item.asname}" if item.asname else item.name for item in nodo.names]
        if not dentro_funcion:
            nombres_modulo.update(item.asname or item.name for item in nodo.names)
            continue

        # Solo mover imports que ocupan una línea independiente; otras formas se
        # dejan intactas para no alterar expresiones o bloques de control.
        linea = lineas[nodo.lineno - 1]
        inicio_col = len(linea.encode("utf-8")[:nodo.col_offset].decode("utf-8"))
        prefijo = linea[:inicio_col]
        fin_col = len(linea.encode("utf-8")[:nodo.end_col_offset].decode("utf-8")) if nodo.end_lineno == nodo.lineno else None
        if prefijo.strip() or (fin_col is not None and linea[fin_col:].strip() not in ("", "\n", "\r\n")):
            continue
        nombres_locales.extend(nombres)
        lineas_a_eliminar.append((nodo.lineno, nodo.end_lineno))

    if not nombres_locales:
        return codigo

    lineas_unicas = []
    vistos = set(nombres_modulo)
    for nombre in nombres_locales:
        nombre_vinculado = nombre.split(" as ", 1)[-1].strip()
        if nombre_vinculado not in vistos:
            vistos.add(nombre_vinculado)
            lineas_unicas.append(nombre)

    for inicio, fin in sorted(lineas_a_eliminar, reverse=True):
        del lineas[inicio - 1:fin]

    try:
        arbol_limpio = ast.parse("".join(lineas))
    except SyntaxError:
        return codigo

    cuerpo = arbol_limpio.body
    insercion_despues = 0
    if cuerpo and isinstance(cuerpo[0], ast.Expr) and isinstance(
        getattr(cuerpo[0], "value", None), ast.Constant
    ) and isinstance(cuerpo[0].value.value, str):
        insercion_despues = cuerpo[0].end_lineno

    for nodo in cuerpo:
        if isinstance(nodo, ast.ImportFrom) and nodo.module == "__future__":
            insercion_despues = max(insercion_despues, nodo.end_lineno)

    # No insertar antes de comentarios iniciales, shebang o coding cookie.
    if cuerpo and insercion_despues == 0:
        insercion_despues = min(nodo.lineno for nodo in cuerpo) - 1

    if lineas_unicas:
        sentencia = "from urllib.parse import " + ", ".join(lineas_unicas) + "\n"
        lineas.insert(insercion_despues, sentencia)
    return "".join(lineas)


def validar_identificadores_python_ascii(codigo: str) -> None:
    """Rechaza nombres de variables/funciones no ASCII para evitar Unicode look-alikes."""
    try:
        arbol = ast.parse(codigo)
    except SyntaxError:
        return

    # Gemini ha emitido "andstr" como anotación por error tipográfico.
    # compile() no lo detecta porque las anotaciones no se evalúan al compilar;
    # el scraper recién fallaba al invocar la función.
    anotaciones = []
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            anotaciones.extend(arg.annotation for arg in nodo.args.args if arg.annotation is not None)
            anotaciones.extend(arg.annotation for arg in nodo.args.kwonlyargs if arg.annotation is not None)
            if nodo.args.vararg and nodo.args.vararg.annotation is not None:
                anotaciones.append(nodo.args.vararg.annotation)
            if nodo.args.kwarg and nodo.args.kwarg.annotation is not None:
                anotaciones.append(nodo.args.kwarg.annotation)
            if nodo.returns is not None:
                anotaciones.append(nodo.returns)
        elif isinstance(nodo, ast.AnnAssign):
            anotaciones.append(nodo.annotation)
    if any(isinstance(x, ast.Name) and x.id == "andstr" for a in anotaciones for x in ast.walk(a)):
        raise ValueError("Anotación Python inválida 'andstr'; probablemente debía ser 'str'.")

    invalidos = set()
    for nodo in ast.walk(arbol):
        nombre = None
        if isinstance(nodo, ast.Name):
            nombre = nodo.id
        elif isinstance(nodo, ast.arg):
            nombre = nodo.arg
        elif isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nombre = nodo.name
        elif isinstance(nodo, ast.alias) and nodo.asname:
            nombre = nodo.asname
        if nombre and not nombre.isascii():
            invalidos.add(nombre)

    if invalidos:
        muestra = ", ".join(sorted(invalidos)[:8])
        raise ValueError(
            "Identificadores Python no ASCII; se rechaza para evitar nombres Unicode ambiguos: "
            + muestra
        )

def normalizar_pragmas_sqlite_multisentencia(codigo: str) -> str:
    """Convierte conn.execute('PRAGMA A; PRAGMA B') en llamadas independientes."""
    try:
        arbol = ast.parse(codigo)
    except SyntaxError:
        return codigo

    lineas = codigo.splitlines(keepends=True)
    inicios = []
    acumulado = 0
    for linea in lineas:
        inicios.append(acumulado)
        acumulado += len(linea)

    def offset(lineno: int, columna_bytes: int) -> int:
        linea = lineas[lineno - 1]
        columna = len(linea.encode("utf-8")[:columna_bytes].decode("utf-8"))
        return inicios[lineno - 1] + columna

    reemplazos = []
    for nodo in ast.walk(arbol):
        if not isinstance(nodo, ast.Expr) or not isinstance(nodo.value, ast.Call):
            continue
        llamada = nodo.value
        if (
            not isinstance(llamada.func, ast.Attribute)
            or llamada.func.attr != "execute"
            or len(llamada.args) != 1
            or llamada.keywords
        ):
            continue
        try:
            sql = ast.literal_eval(llamada.args[0])
        except (ValueError, TypeError):
            continue
        if not isinstance(sql, str):
            continue
        sentencias = [parte.strip().rstrip(";").strip() for parte in sql.split(";") if parte.strip()]
        if len(sentencias) < 2 or not all(re.match(r"^PRAGMA\b", parte, re.I) for parte in sentencias):
            continue

        linea = lineas[nodo.lineno - 1]
        inicio_col = len(linea.encode("utf-8")[:nodo.col_offset].decode("utf-8"))
        prefijo = linea[:inicio_col]
        if prefijo.strip():
            continue
        indentacion = re.match(r"[ \t]*", linea).group(0)
        funcion_execute = ast.get_source_segment(codigo, llamada.func)
        if not funcion_execute:
            continue
        reemplazo = ("\n" + indentacion).join(
            f"{funcion_execute}({sentencia!r})" for sentencia in sentencias
        )
        inicio = offset(nodo.lineno, nodo.col_offset)
        fin = offset(nodo.end_lineno, nodo.end_col_offset)
        reemplazos.append((inicio, fin, reemplazo))

    for inicio, fin, reemplazo in sorted(reemplazos, reverse=True):
        codigo = codigo[:inicio] + reemplazo + codigo[fin:]
    return codigo

REGLAS_SCRAPER_PROMPT = """
Eres un ingeniero senior de Web Scraping en Python. Genera un scraper completo, rápido, profundo y anti-trampas para esta tienda NO-VTEX.

REGLAS OBLIGATORIAS:
1. Librerías permitidas: `requests`, `bs4` (BeautifulSoup), `sqlite3`, `re`, `json`, `time`, `datetime` (`datetime.now(timezone.utc).isoformat()`), `urllib.parse`, `argparse`, `collections`, `xml.etree.ElementTree`, `gzip`.
2. Implementar `def extraer_producto(url: str, html: str) -> list[dict] | dict | None:` devolviendo un dict o una LISTA de dicts (si la ficha tiene múltiples variantes/tonos/presentaciones con distintos EAN en JSON-LD `hasVariant`/`offers`, `__NEXT_DATA__` o estado JS). Cada variante debe tener:
   - `ean`: string numérico REAL extraído del HTML/JSON-LD/meta de la tienda y válido por GS1 Módulo 10 (8, 12, 13 o 14 dígitos). Excluir balanza/internos (EAN-13 que empiece con 20..29, o EAN-8/12 que empiece con 2). Conservar ISBN (`978`/`979`). Si `gtin`, `gtin8`, `gtin12`, `gtin13` o `gtin14` llega como lista o como texto con varios códigos separados por coma, punto y coma o espacios, separar los candidatos y validar cada código individualmente; nunca validar el texto combinado como si fuera un solo EAN. Si hay varios GTIN reales, devolver un registro por EAN/variante con los datos de producto respaldados. PROHIBIDO usar `sku` como EAN o como fallback, calcular o fabricar EANs sintéticos a partir de IDs/SKUs; si el producto no trae EAN real en la página, devolver `None`.
   - `nombre`: nombre limpio del producto (incluyendo variante/tono/gramaje si hay varias).
   - `marca`: marca/fabricante real y explícito del producto. Buscar en `Product.brand`/`manufacturer` (string u objeto con `name`), microdata `itemprop=brand/manufacturer`, meta `product:brand`/`brand`, atributos de producto con marca explícita, selectores `.brand`/`[itemprop=brand]` y filas de especificaciones cuyo rótulo sea Marca/Brand/Fabricante/Manufacturer. Normalizar entidades HTML y espacios, pero no inferir la marca a partir del nombre del producto, del comercio, de una categoría ni de un SKU. PROHIBIDO inventar `'Genérica'` o `'Sin Marca'`; si se revisaron esas fuentes y no hay marca explícita, devolver `None` y excluir la fila.
   - `cat1`: categoría principal real. PROHIBIDO usar `'Inicio'`, `'Home'`, `'Tienda'`, `'Productos'`, `'Catálogo'`, `'Otros'`, `'General'`; si no hay categoría real, devolver `None`.
   - `cat2`: subcategoría real. Repetir `cat1` en `cat2` únicamente cuando la ficha o taxonomía de producto demuestre que la tienda tiene un solo nivel; si no hay evidencia, devolver None y no guardar la fila.
   - Si `Product.category` o un breadcrumb trae una ruta jerárquica como `Nivel 1 > Nivel 2 > Nivel 3`, normalizar entidades HTML/escapes JSON, separar los niveles y conservar el par inmediato `cat1=Nivel 1`, `cat2=Nivel 2`; no copiar la ruta completa en ambos campos ni saltar niveles para usar la hoja como cat2.
   - Si el mismo EAN aparece en JSON-LD, microdata, metadatos y JavaScript embebido, combinar la evidencia por EAN antes de deduplicar. No aceptar el primer registro y descartar después una fuente más sólida: priorizar `Product.name/category/brand/gtin` y BreadcrumbList estructurados sobre objetos JS opacos. Nunca dejar que un fallback con categoría incompleta sobrescriba o bloquee la jerarquía estructurada.
   - Opcionales: `precio` (float), `url` (str).
   - Al guardar en SQLite, soportar tanto `dict` como `list[dict]`: si devuelve lista, iterar cada variante e insertar cada EAN válido.
   - Los contadores de progreso deben distinguir intentos, inserciones nuevas, actualizaciones y repetidos. Un INSERT OR REPLACE no demuestra una fila nueva.
   - El límite `--max-productos` se mide SIEMPRE por cantidad de EAN únicos confirmados en SQLite (`SELECT COUNT(DISTINCT ean) FROM productos`), nunca por cantidad de intentos, filas procesadas ni variable `guardadas` incrementada a ciegas. Comprobar el total confirmado después de cada commit y detenerse solo al alcanzar el límite de EAN únicos válidos.
   - Implementar obligatoriamente `def contar_productos_unicos(conn):` que ejecute exactamente `SELECT COUNT(DISTINCT ean) FROM productos` y devuelva el entero. Usar esa función en la condición real de corte del crawler cuando `--max-productos > 0`; no alcanza con definirla sin utilizarla.
   - Preferir INSERT ... ON CONFLICT DO UPDATE (o INSERT OR IGNORE cuando corresponda) y usar cursor.rowcount/consulta posterior para diferenciar alta, actualización y repetido. No incrementar el contador de productos únicos por un UPDATE o un duplicado.
3. COBERTURA COMPLETA Y DISYUNTOR ANTI-BUCLE:
   - No te limites a `url_muestra_1`: sembrar todas las URLs de muestra conocidas al frente (`appendleft`). Las fichas de producto descubiertas en sitemap o enlaces internos también deben entrar al frente (`appendleft`) para que una cola grande de categorías no las oculte. Agregar al final (`append`) categorías y paginación de navegación.
   - Patrón estructural obligatorio (adaptar los nombres a las variables reales y usar esta misma cola durante el rastreo):
     ```python
     cola_urls = deque()
     for url_muestra in urls_muestra:
         cola_urls.appendleft(url_muestra)
     for url_producto in urls_producto_descubiertas:
         cola_urls.appendleft(url_producto)
     for url_navegacion in urls_categorias_y_paginacion:
         cola_urls.append(url_navegacion)
     while cola_urls:
         url_actual = cola_urls.popleft()
     ```
     No declarar una deque que solo contenga URLs de muestra: debe recibir descubrimientos reales de sitemap/categorías. No colocar todas las URLs del sitemap en una cola FIFO sin distinguir fichas de navegación.
   - Clasificar por estructura observada, no solo por literal `/producto/`: admitir rutas `/shop/product/...`, `/p/<slug>/<uuid-o-id>`, `/tienda/<slug-de-ficha>` y slugs de ficha en raíz cuando la evidencia del sitemap/radiografía los identifique como productos. No convertir una categoría en producto por el solo hecho de tener un slug.
   - Solo admitir URLs del mismo host. No recorrer filtros, búsquedas internas, login, carrito, cuenta, políticas, archivos, imágenes ni enlaces externos.
   - Limitar a 80 enlaces internos nuevos por página y evitar volver a encolar URLs ya visitadas o ya presentes en la cola.
   - Si `visitadas >= 150` y `guardadas == 0`, imprimir `[ANOMALIA_CERO_GUARDADAS]` y hacer `break`.
4. SITEMAPS Y PAGINACIÓN:
   - Implementar recorrido RECURSIVO de sitemapindex: parsear cada `<loc>`; si apunta a otro sitemap XML, agregarlo a una cola de sitemaps y procesarlo hasta agotar la cola, con set de visitados, mismo host normalizado (comparar hosts quitando `www.`), profundidad máxima 4 y máximo 40 archivos sitemap por dominio. En urlset, identificar fichas y agregarlas con prioridad al frente de la cola principal; agregar categorías y navegación al final. No filtrar únicamente URLs que contengan literalmente `/producto/` porque las tiendas usan rutas distintas.
   - Distinguir sitemapindex de urlset por sus elementos XML, no por el nombre del archivo. Resolver URLs relativas con `urljoin`, validar host antes de encolar y admitir sitemaps comprimidos `.xml.gz` con `gzip`.
   - Parsear XML con `xml.etree.ElementTree` usando el nombre local de cada tag (`tag.rsplit('}', 1)[-1]`) para soportar namespaces. Como fallback, usar una regex que admita prefijos XML opcionales en `loc`; nunca procesar sitemaps con `html.parser`.
   - Si todas las URLs de muestra ya figuran en `urls_visitadas` y la cola queda vacía, no finalizar sin trabajo: renovar el descubrimiento desde el sitemap raíz, recorrer sitemapindex anidados y sembrar URLs de producto nuevas. Registrar por separado sitemapindex sin hijos, urlset sin URLs y sitemap sin coincidencias del host.
   - `normalizar_url(u)` eliminando `#` y params basura (`utm_*`, `fbclid`, `gclid`, `orderby`, `order`, `dir`, `sort`, `limit`, `view`, `mode`, `filter*`, `filtro*`, `color`, `talle`, `size`, `min_price`, `max_price`), conservando solo estructurales (`p`, `page`, `pagina`, `offset`, `start`, `id`, `Pr`, `sku`, `categoria`).
   - Limitar paginación <= 200, total de URLs visitadas <= 20.000 y cola pendiente <= 3.000. Nunca acumular miles de enlaces de una sola página. Mantener muestras y fichas de producto delante de categorías/paginación; el ejecutor también prioriza automáticamente rutas de producto reconocibles aunque el scraper las agregue con `append`. Si la cola llega al límite, desplazar primero URLs de navegación de menor prioridad y conservar las fichas.
5. VELOCIDAD AIMD:
   - Con `--max-productos > 0`: `delay = 0.20` y cortar al llegar a `max_productos`.
   - Con `--max-productos == 0`: iniciar `delay = 0.45`, acelerar `max(0.06, round(delay * 0.85, 3))` cada 35 HTTP 200 seguidos; ante 429/403/503/timeout frenar `min(3.5, round(delay * 2.2, 3))` y esperar 10s.
6. SQLITE Y CLI:
   - Soportar `--max-productos` (int, default `0`) y `--db` (str, default `"datos_{slug}.db"`).
   - Conectar con `sqlite3.connect(db_path, timeout=30.0)` y configurar `PRAGMA busy_timeout=30000`, `PRAGMA journal_mode=WAL` y `PRAGMA synchronous=NORMAL` antes de iniciar el rastreo. Cada PRAGMA debe ejecutarse en una llamada independiente a `conn.execute()`; está prohibido concatenar varias sentencias con punto y coma dentro de `execute()`. Manejar errores SQLite sin perder el scraper.
   - Tablas: `productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)` y `urls_visitadas (url TEXT PRIMARY KEY)`.
   - CONFIRMACIÓN INCREMENTAL: hacer `commit()` como máximo cada 10 productos insertados/actualizados y también al registrar URLs visitadas. Nunca acumular todos los INSERT hasta el final. El contador `Guardadas` solo aumenta después de un commit exitoso; emitir el log de progreso después del commit para que el sincronizador externo pueda leer filas ya confirmadas.
   - Imprimir `[PROGRESO] Visitadas: X | Guardadas: Y | Cola: Z | Delay: {delay}s` con `flush=True`.
   - PROHIBIDO usar el operador walrus (`:=`) o asignaciones encadenadas como `x += t = 1`. Usa siempre incrementos simples en una línea (`visitadas += 1`).


REGLAS REFORZADAS CONTRA ERRORES HISTÓRICOS:
8. La cola debe implementar prioridad REAL: sembrar URLs de muestra y fichas de producto descubiertas con appendleft(); agregar categorías y paginación con append(). Deben ser llamadas ejecutables, no comentarios. El ejecutor aplica además prioridad automática a rutas de ficha reconocibles, pero no dependas de ese fallback para clasificar rutas particulares del comercio.
9. Justificar selectores con evidencias de radiografía. Priorizar Product/Offer/brand/gtin en JSON-LD, meta itemprop, data-* y nodos cercanos al EAN. No asumir estructuras por plataforma.
10. Si el EAN de referencia aparece en el HTML de la ficha, extraer ese producto; no devolver un producto genérico de una grilla. En JSON-LD, los campos `gtin*` pueden contener varios códigos separados por coma o venir como arrays: dividirlos y validar cada EAN individualmente, devolviendo uno por variante cuando corresponda. Nunca sustituir un GTIN ausente por `sku`, aunque el SKU sea numérico o pase el checksum.
11. Buscar marca en JSON-LD, meta/itemprop, nodo explícito o especificaciones. No inferirla del nombre sin evidencia.
12. Obtener categorías de Product.category o breadcrumbs específicos de la ficha, no del menú global. Para una ruta `A > B > C`, usar los niveles inmediatos `cat1=A`, `cat2=B`; no copiar la ruta completa en ambos campos ni saltar B para usar C. Si la misma ficha/EAN aparece en varias fuentes, combinar campos antes de deduplicar y dar prioridad a JSON-LD Product/BreadcrumbList sobre objetos JS opacos.
13. Respetar --db literalmente, crear las tablas necesarias y comprobar que el EAN esperado queda guardado.
14. Reutilizar requests.Session(), timeouts, reintentos con backoff para 429/5xx y cierre ordenado. No paralelizar sin límite dentro de una tienda.
15. Si la memoria registra una causa recurrente, explicar en ===ANALISIS=== qué decisión concreta la previene; no repetir una solución fallida sin hipótesis nueva.
16. VALIDACIÓN SEMÁNTICA DE CADA FILA: nunca mapear el nombre del comercio, su ciudad, dominio, encabezado, footer o plataforma (PrestaShop, Shopify, WooCommerce, Tienda Nube, Magento, VTEX, etc.) a `marca`. La marca solo se extrae de evidencia de producto (Product.brand, fabricante, meta/itemprop o bloque de especificaciones). Si no existe evidencia explícita, devolver None.
17. `cat1` y `cat2` deben ser categorías del producto y formar una jerarquía real. PROHIBIDO extraer `Marcas`, menús, filtros, breadcrumbs globales, títulos del sitio, EAN/GTIN o el nombre del producto como categoría. No emparejar categorías hermanas (ej. Aceites > Sal). Si no se puede demostrar la relación padre-hijo, devolver None y no guardar esa fila.
18. Antes de insertar en SQLite, validar cada dict/list item de forma independiente: EAN GS1, nombre comercial, marca real, cat1 y cat2 coherentes. Rechazar la fila completa ante cualquier campo desplazado o dudoso; nunca completar campos con valores de otra columna ni inventarlos.\n19. PROHIBIDO usar temporada, verano, invierno, primavera, otoño, liquidación, sale, ofertas, novedades, colecciones, campañas o landing pages como cat1/cat2. Son páginas de navegación/promoción, no taxonomía del producto.\n20. No usar categorías por defecto como Almacén, General, Otros o la primera categoría del menú para rellenar campos faltantes. La ausencia de evidencia debe producir None y rechazo de esa fila.\n21. La evidencia de marca debe proceder de Product.brand/manufacturer, meta de producto o especificación explícita. La evidencia de categoría debe proceder de Product.category o breadcrumbs específicos de la ficha; nunca del menú global, header, footer ni de la ruta del CMS.
22. Usar únicamente identificadores Python ASCII (`a-z`, `A-Z`, `0-9`, `_`). No introducir nombres Unicode ni caracteres invisibles en variables o funciones. Importar funciones de `urllib.parse` al nivel del módulo; no volver a importar localmente nombres como `urlencode` dentro de una función que ya los utiliza.
23. No usar contadores de intentos de escritura como límite de productos. El máximo se basa en EAN únicos confirmados en SQLite.
24. La corrección debe ser conservadora: partir del código anterior proporcionado, preservar funciones y capacidades que ya funcionan y modificar solo la causa demostrada. Si el cambio exige reestructurar, justificarlo en ===ANALISIS=== y mantener pruebas equivalentes.
25. Recorrer sitemapindex anidados con límites de host, profundidad, cantidad y deduplicación; no asumir que el sitemap raíz contiene directamente las fichas.
26. En BreadcrumbList, el último elemento suele ser el nombre de la ficha. Comparar cada breadcrumb con Product.name y H1; si coincide, excluirlo de cat1/cat2. Si queda un único nivel de categoría real, repetir ese nivel en cat1/cat2. Nunca usar el nombre del producto como categoría aunque aparezca en BreadcrumbList.

FORMATO DE RESPUESTA OBLIGATORIO:
===ESTRATEGIA===
(1 línea)
===ANALISIS===
(2-3 líneas)
===CODIGO===
(Código Python completo y válido, sin bloques ```)
"""


def cargar_memoria_patrones() -> Dict[str, Any]:
    with LOCK_ESTADO:
        return _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)


def construir_contexto_memoria_compacto(plataforma: str, radiografia: Dict[str, Any] | None = None) -> str:
    memoria = cargar_memoria_patrones()
    sensores = cargar_sensores_evolutivos()
    plat_key = (plataforma or "Desconocida").strip()
    bloques: List[str] = []

    huella = (radiografia or {}).get("huella_infraestructura") or {}
    infra_id = str(huella.get("id") or "")
    patrones_infra = []
    infra_memoria = memoria.get("infraestructuras", {}) or {}
    if infra_id and infra_id in infra_memoria:
        for patron in infra_memoria[infra_id].get("patrones", [])[:3]:
            copia = dict(patron)
            copia["compatibilidad_infraestructura"] = 1.0
            patrones_infra.append(copia)

    # Si la huella exacta no existe, recuperar referencias cercanas por Jaccard.
    # Son pistas de infraestructura, nunca selectores para copiar a ciegas.
    senales_actuales = set(huella.get("senales") or [])
    similares = []
    if len(senales_actuales) >= 2:
        for otra_id, bucket in infra_memoria.items():
            if otra_id == infra_id or not isinstance(bucket, dict):
                continue
            senales_otras = set(bucket.get("senales") or [])
            union = senales_actuales | senales_otras
            if not union:
                continue
            similitud = len(senales_actuales & senales_otras) / len(union)
            if similitud >= 0.60:
                similares.append((similitud, otra_id, bucket))
    similares.sort(key=lambda x: (x[0], int(x[2].get("exitos", 0))), reverse=True)
    dominios_patron = {str(p.get("dominio_origen") or "") for p in patrones_infra}
    for similitud, _otra_id, bucket in similares[:2]:
        for patron in bucket.get("patrones", [])[:2]:
            dominio_patron = str(patron.get("dominio_origen") or "")
            if dominio_patron in dominios_patron:
                continue
            copia = dict(patron)
            copia["compatibilidad_infraestructura"] = round(similitud, 2)
            patrones_infra.append(copia)
            dominios_patron.add(dominio_patron)
            if len(patrones_infra) >= 5:
                break
        if len(patrones_infra) >= 5:
            break

    patrones_plat = memoria.get("plataformas", {}).get(plat_key, {}).get("patrones", []) or []
    patrones_globales = memoria.get("patrones_globales", []) or []
    patrones = (patrones_infra[:5] + patrones_plat[:2] + patrones_globales[:1])[:8]
    if patrones:
        resumen = []
        for i, patron in enumerate(patrones, 1):
            if not isinstance(patron, dict):
                resumen.append(f"#{i} regla global={str(patron)[:500]}")
                continue
            selectores = patron.get("selectores_css") or []
            resumen.append(
                f"#{i} dominio={patron.get('dominio_origen', '?')} score={patron.get('score', '?')} "
                f"compatibilidad_infraestructura={patron.get('compatibilidad_infraestructura', '?')} "
                f"fuentes={patron.get('fuentes_datos', [])} selectores={selectores[:8]}\n"
                f"{str(patron.get('snippet_extractor', ''))[:650]}"
            )
        bloques.append("PATRONES VALIDADOS (primero infraestructura compatible; referencias, no copiar a ciegas):\n" + "\n---\n".join(resumen))
    if infra_id:
        bloques.append("HUELLA DE INFRAESTRUCTURA ACTUAL: " + json.dumps(huella, ensure_ascii=False, separators=(",", ":")))

    evitar = (
        (memoria.get("anti_patrones", {}).get(plat_key, []) or [])[-6:]
        + (memoria.get("anti_patrones", {}).get("GENERAL", []) or [])[-5:]
        + (memoria.get("reglas_evolutivas_globales", []) or [])[-6:]
    )
    if evitar:
        bloques.append("REGLAS APRENDIDAS QUE DEBEN APLICARSE:\n" + "\n".join(f"- {r}" for r in dict.fromkeys(evitar)))

    errores = [
        e for e in (memoria.get("errores_recurrentes") or [])
        if isinstance(e, dict) and e.get("plataforma") in (plat_key, "GENERAL")
    ]
    errores.sort(key=lambda e: (int(e.get("veces", 0)), str(e.get("ultima_vez", ""))), reverse=True)
    if errores:
        lineas = [
            f"- {e.get('error_key')} x{e.get('veces', 1)}; detalle={str(e.get('detalle', ''))[:180]}; "
            f"prevención={str(e.get('prevencion', ''))[:220]}"
            for e in errores[:6]
        ]
        bloques.append("ERRORES RECURRENTES: prevení estos fallos y no repitas reparaciones fallidas:\n" + "\n".join(lineas))

    basura = sensores.get("params_basura_globales", []) or []
    if basura:
        bloques.append("PARAMS TRAMPA APRENDIDOS: " + ", ".join(basura[:35]))

    presupuesto = sensores.get("presupuesto_caracteres", {}) or {}
    pesos = sensores.get("keywords_nodos", {}) or {}
    meta = sensores.get("keywords_meta", {}) or {}
    bread = sensores.get("keywords_breadcrumbs", {}) or {}
    bloques.append("SENSORES EVOLUTIVOS: " + json.dumps({
        "presupuesto": presupuesto,
        "keywords_nodos_top": sorted(pesos.items(), key=lambda x: x[1], reverse=True)[:12],
        "keywords_meta_top": sorted(meta.items(), key=lambda x: x[1], reverse=True)[:8],
        "keywords_breadcrumbs_top": sorted(bread.items(), key=lambda x: x[1], reverse=True)[:8],
        "fuentes_exitosas": sensores.get("fuentes_exitosas_por_plataforma", {}).get(plat_key, {}),
    }, ensure_ascii=False, separators=(",", ":")))
    return "\n\n".join(bloques)[:9000]

def compactar_radiografia_para_prompt(radiografia: Dict[str, Any]) -> Dict[str, Any]:
    """Reduce redundancia sin eliminar señales críticas para extracción y diagnóstico."""
    rad = radiografia if isinstance(radiografia, dict) else {}

    def lista(valor: Any, limite: int) -> list:
        return valor[:limite] if isinstance(valor, list) else []

    def mapa(valor: Any, limite: int) -> dict:
        return dict(list(valor.items())[:limite]) if isinstance(valor, dict) else {}

    def texto(valor: Any, limite: int) -> str:
        return re.sub(r"\s+", " ", str(valor or "")).strip()[:limite]

    muestras = []
    for muestra in lista(rad.get("muestras_evidencia"), 3):
        if not isinstance(muestra, dict):
            continue
        muestras.append({
            "url": texto(muestra.get("url"), 240),
            "h1": [texto(x, 140) for x in lista(muestra.get("h1"), 2)],
            "json_ld": [texto(x, 1000) for x in lista(muestra.get("json_ld"), 2)],
            "meta_producto": mapa(muestra.get("meta_producto"), 16),
            "itemprop": lista(muestra.get("itemprop"), 24),
            "data_atributos": lista(muestra.get("data_atributos"), 24),
            "clases_producto": lista(muestra.get("clases_producto"), 24),
            "assets_cms": lista(muestra.get("assets_cms"), 8),
            "breadcrumbs": [texto(x, 280) for x in lista(muestra.get("breadcrumbs"), 2)],
        })

    estructurada = {}
    bloque = rad.get("evidencia_estructurada")
    if isinstance(bloque, dict):
        for url, evidencia in list(bloque.items())[:3]:
            if not isinstance(evidencia, dict):
                continue
            extruct = evidencia.get("extruct") or {}
            scrapling = evidencia.get("scrapling") or {}
            estructurada[texto(url, 240)] = {
                "interpretacion": texto(evidencia.get("interpretacion"), 80),
                "ean_like_values": lista(evidencia.get("ean_like_values"), 12),
                "extruct": {
                    "formatos_detectados": lista(extruct.get("formatos_detectados"), 8),
                    "productos": lista(extruct.get("productos"), 3),
                    "error": texto(extruct.get("error"), 140),
                },
                "scrapling": {
                    "title": texto(scrapling.get("title"), 180),
                    "headings": [texto(x, 140) for x in lista(scrapling.get("headings"), 5)],
                    "meta_producto": mapa(scrapling.get("meta_producto"), 14),
                    "atributos_producto": lista(scrapling.get("atributos_producto"), 20),
                    "nodos_candidatos": [texto(x, 300) for x in lista(scrapling.get("nodos_candidatos"), 4)],
                    "error": texto(scrapling.get("error"), 140),
                },
            }

    sitemap = rad.get("sitemap_info") or {}
    huella = rad.get("huella_infraestructura") or {}
    return {
        "dominio": texto(rad.get("dominio"), 180),
        "base_url": texto(rad.get("base_url"), 240),
        "plataforma_detectada": texto(rad.get("plataforma_detectada"), 100),
        "url_muestra_1": texto(rad.get("url_muestra_1"), 300),
        "todas_urls_muestra_conocidas": lista(rad.get("todas_urls_muestra_conocidas"), 8),
        "ean_esperado_muestra_1": texto(rad.get("ean_esperado_muestra_1"), 32),
        "producto_referencia": texto(rad.get("producto_referencia"), 180),
        "http_status": rad.get("http_status"),
        "content_type": texto(rad.get("content_type"), 100),
        "url_final": texto(rad.get("url_final"), 300),
        "html_chars": rad.get("html_chars"),
        "ean_ref_presente_html": bool(rad.get("ean_ref_presente_html")),
        "muestras_probadas": lista(rad.get("muestras_probadas"), 6),
        "muestras_evidencia": muestras,
        "evidencia_estructurada": estructurada,
        "huella_infraestructura": {
            "id": texto(huella.get("id"), 40),
            "senales": lista(huella.get("senales"), 32),
            "muestras": huella.get("muestras"),
            "confianza": texto(huella.get("confianza"), 24),
        },
        "h1": [texto(x, 160) for x in lista(rad.get("h1"), 3)],
        "meta_tags": mapa(rad.get("meta_tags"), 20),
        "json_ld_blocks": [texto(x, 1400) for x in lista(rad.get("json_ld_blocks"), 2)],
        "breadcrumbs_html": [texto(x, 900) for x in lista(rad.get("breadcrumbs_html"), 2)],
        "nodos_marca_ean_html": [texto(x, 340) for x in lista(rad.get("nodos_marca_ean_html"), 8)],
        "contexto_codigo_alrededor_ean": [texto(x, 800) for x in lista(rad.get("contexto_codigo_alrededor_ean"), 2)],
        "links_internos_muestra": [texto(x, 300) for x in lista(rad.get("links_internos_muestra"), 12)],
        "sitemap_info": {
            "sitemaps_detectados": lista(sitemap.get("sitemaps_detectados"), 6),
            "urls_ejemplo_sitemap": lista(sitemap.get("urls_ejemplo_sitemap"), 8),
            "total_urls_estimadas_sitemap": sitemap.get("total_urls_estimadas_sitemap"),
        },
    }


def parsear_respuesta_delimitada(texto_raw: str) -> Tuple[str, str, str]:
    m_est = re.search(r"===ESTRATEGIA===\s*(.*?)\s*===ANALISIS===", texto_raw, flags=re.DOTALL)
    m_ana = re.search(r"===ANALISIS===\s*(.*?)\s*===CODIGO===", texto_raw, flags=re.DOTALL)
    m_cod = re.search(r"===CODIGO===\s*(.*?)(?:\n===FIN===|\Z)", texto_raw, flags=re.DOTALL)

    estrategia = m_est.group(1).strip() if m_est else "Crawling AIMD + Anti-Facetas + JSON-LD/HTML"
    analisis = m_ana.group(1).strip() if m_ana else "Extracción de 5 campos con validación GS1"
    codigo_raw = m_cod.group(1).strip() if m_cod else texto_raw.strip()

    if "```" in codigo_raw:
        bloques = re.findall(r"```(?:python)?\n(.*?)```", codigo_raw, flags=re.DOTALL | re.IGNORECASE)
        if bloques:
            codigo_raw = bloques[0].strip()
        else:
            codigo_raw = re.sub(r"^```[a-zA-Z]*\n", "", codigo_raw)
            codigo_raw = re.sub(r"\n```$", "", codigo_raw).strip()

    lineas = codigo_raw.replace("\t", "    ").splitlines()
    while lineas and not re.match(
        r"^\s*(?:from\s+\S+\s+import|import\s+|def\s+|class\s+|#)", lineas[0]
    ):
        lineas.pop(0)

    codigo_limpio = "\n".join(lineas).strip()
    codigo_limpio = normalizar_imports_urllib_locales(codigo_limpio)
    validar_identificadores_python_ascii(codigo_limpio)
    codigo_limpio = normalizar_pragmas_sqlite_multisentencia(codigo_limpio)
    return estrategia, analisis, (codigo_limpio + "\n" if codigo_limpio else "")


def generar_codigo_scraper(
    radiografia: Dict[str, Any],
    feedback_error: str = "",
    motivo: str = "generacion_inicial",
    codigo_anterior: str = "",
) -> Tuple[str, str, str, str]:
    ctx_mem = construir_contexto_memoria_compacto(str(radiografia.get("plataforma_detectada", "")), radiografia)
    partes = [REGLAS_SCRAPER_PROMPT]
    if ctx_mem:
        partes.append(ctx_mem)
    if codigo_anterior.strip():
        partes.append(
            "BASE DE REPARACIÓN (código anterior completo; es la fuente de verdad para preservar lo que ya funciona):\n"
            "Realizá una reparación mínima y localizada. No regeneres el scraper desde cero. "
            "Conservá sin cambios las funciones, selectores, rutas de descubrimiento, paginación, "
            "manejo HTTP, persistencia y contadores que no estén relacionados con el fallo reportado. "
            "Si una función funciona, mantenela y modificá solo el punto defectuoso. "
            "La respuesta sigue siendo el archivo Python completo, no un diff. "
            "No elimines capacidades existentes salvo que demuestres que son incorrectas.\n"
            "CODIGO_ANTERIOR:\n" + codigo_anterior
        )
    radiografia_prompt = compactar_radiografia_para_prompt(radiografia)
    radiografia_json = json.dumps(radiografia_prompt, ensure_ascii=False, separators=(",", ":"))
    partes.append(f"RADIOGRAFIA (evidencia compactada, señales críticas preservadas):\n{radiografia_json}")
    if feedback_error:
        partes.append(
            "CORRECCIÓN SOBRE FALLO ANTERIOR (debe lograr >=10 productos válidos y únicos con --max-productos 10):\n"
            "El feedback describe el fallo a corregir, no autoriza a reemplazar el scraper entero. "
            "La salida debe preservar las capacidades comprobadas de la BASE DE REPARACIÓN.\n"
            f"{feedback_error}"
        )

    prompt = "\n\n".join(partes)
    # Las muestras HTML crudas son solo para el laboratorio local y no cuentan
    # como contexto ni se serializan en métricas del prompt.
    radiografia_medible = {
        k: v for k, v in radiografia.items() if k != "_muestras_html_offline"
    }
    radiografia_original_chars = len(json.dumps(radiografia_medible, ensure_ascii=False, separators=(",", ":")))
    print(
        f"     -> [PROMPT] caracteres={len(prompt)} "
        f"radiografia_original={radiografia_original_chars} "
        f"radiografia_compactada={len(radiografia_json)} "
        f"reduccion_radiografia={max(0, 100 - int(len(radiografia_json) * 100 / max(1, radiografia_original_chars)))}%",
        flush=True,
    )
    # La caché depende del prompt completo: los cambios de memoria/radiografía la invalidan.
    huella_prompt = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    clave_cache = "" if feedback_error else (
        f"gen:{radiografia.get('dominio')}:{radiografia.get('ean_esperado_muestra_1')}:{huella_prompt}"
    )

    texto_resp, modelo_usado = consultar_gemini_con_pool(
        prompt=prompt,
        clave_cache=clave_cache,
        ttl_cache_seg=900,
        log_fn=lambda m: print(f"     -> {m}", flush=True),
        motivo=motivo,
    )
    estrategia, analisis, codigo = parsear_respuesta_delimitada(texto_resp)
    try:
        compile(codigo, "<scraper_generado>", "exec")
    except SyntaxError as se:
        raise ValueError(f"SyntaxError en código generado (línea {se.lineno}): {se.msg}") from se
    return estrategia, analisis, codigo, modelo_usado

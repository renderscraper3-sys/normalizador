# Configuración de integraciones cloud

Esta guía documenta las credenciales externas que necesita el pipeline y cómo verificar que están siendo tomadas. Nunca pegar claves ni tokens en issues, logs, commits o conversaciones.

## 1. GitHub Actions secrets

Abrir **Settings → Secrets and variables → Actions → Repository secrets** del repositorio.

Configurar:

| Secret | Obligatorio | Uso |
|---|---:|---|
| `GEMINI_API_KEY` | Sí, si se usa Gemini | Clave principal |
| `GEMINI_API_KEY_2` | Recomendado | Segunda clave distinta |
| `GEMINI_API_KEY_3` … `GEMINI_API_KEY_6` | Opcional | Claves adicionales |
| `SUPABASE_URL` | Sí | URL del proyecto Supabase |
| `SUPABASE_SERVICE_ROLE_KEY` | Sí para escrituras del pipeline | Credencial privada de servidor |
| `TELEGRAM_BOT_TOKEN` | Opcional | Notificaciones |
| `TELEGRAM_TEST_CHAT_ID` | Opcional | Destino de notificaciones |

Las claves deben ser **Repository secrets** para que estén disponibles en el workflow actual. Si se guardan como Environment secrets, el job debe declarar y utilizar ese Environment; de lo contrario no llegan a sus variables de entorno.

El pipeline registra los nombres de las variables detectadas, la cantidad de claves únicas y cuántas están duplicadas. No registra sus valores.

### Importante: cuota Gemini

Una segunda API key no duplica la cuota si ambas pertenecen al mismo proyecto de Google AI Studio / Google Cloud. El error registrado en este repositorio es de cuota **por proyecto y modelo**, no un límite local de una clave individual.

Para disponer de cuota independiente, crear la clave desde otro proyecto de Google con Gemini API habilitada, o elevar la cuota mediante el plan/facturación aplicable al proyecto. No generar varias claves dentro del mismo proyecto esperando multiplicar el límite diario.

El pool prueba las combinaciones clave/modelo disponibles, respeta el `retryDelay` de Google y persiste el enfriamiento entre ejecuciones. Si todas las combinaciones están limitadas, deja los productos en revisión y evita nuevas solicitudes hasta el plazo informado.

## 2. Supabase: permisos de observaciones

1. Abrir el **SQL Editor** del mismo proyecto cuya URL está guardada en `SUPABASE_URL`.
2. Ejecutar el contenido completo de `sql/migracion_mercados.sql`.
3. En GitHub Actions Repository secrets, guardar la clave privada de servidor de ese mismo proyecto en `SUPABASE_SERVICE_ROLE_KEY`.
4. No colocar una clave `anon` / publishable en `SUPABASE_SERVICE_ROLE_KEY`. No exponer `service_role` en una aplicación de navegador, frontend, HTML, JavaScript público ni repositorio.
5. Ejecutar una nueva corrida manual y revisar el registro `[SUPABASE CONFIG]`: debe mostrar `credencial seleccionada: SUPABASE_SERVICE_ROLE_KEY`.

El código prioriza `SUPABASE_SERVICE_ROLE_KEY`; `SUPABASE_KEY` queda como compatibilidad/fallback. La migración crea la tabla aditiva `public.observaciones_productos`, concede los permisos requeridos a `service_role` y solicita recargar el esquema de PostgREST. No borra ni altera el catálogo principal `public.productos`.

## 3. Google Apps Script: watchdog

El archivo del repositorio `ops/mantenerPipelineCloudActivo.gs` no se despliega automáticamente a Google Apps Script.

1. Abrir el proyecto de Apps Script que contiene el watchdog.
2. Reemplazar el contenido del archivo/script correspondiente con la versión actual de `ops/mantenerPipelineCloudActivo.gs` en la rama principal después de integrar este cambio.
3. Guardar el proyecto.
4. Verificar que exista un único trigger temporal para `mantenerPipelineCloudActivo`. El instalador del proyecto configura una ejecución cada 5 minutos.
5. Mantener `GITHUB_PAT` como Script Property con permiso para leer y despachar GitHub Actions. No copiar el PAT a este repositorio.

La nueva lógica detiene el auto-disparo durante 6 horas después de que la última corrida finalice como `failure` o `timed_out`. Una cancelación ejecutada por el propio watchdog no activa ese enfriamiento. Una corrida manual exitosa restablece el ciclo normal.

## 4. Verificación después de configurar

Ejecutar manualmente **Actions → Pipeline Scraping y Normalizacion Cloud → Run workflow**.

Revisar:

- `[GEMINI CONFIG]`: debe listar `GEMINI_API_KEY` y las variables adicionales cargadas. La cantidad de claves únicas debe ser mayor que uno si la segunda credencial es distinta.
- `[SUPABASE CONFIG]`: debe indicar que está seleccionada `SUPABASE_SERVICE_ROLE_KEY`.
- `[GEMINI CUOTA]` / `GEMINI_COOLDOWN_ACTIVO`: el pool está respetando límites y no debe repetir llamadas durante la espera.
- `[MERCADOS]`: la tabla de observaciones debe sincronizarse sin `permission denied` ni código `42501`.
- Resumen final: debe mostrar `Integraciones: Supabase=OK | Gemini=OK`. Si una integración esencial falla, el proceso termina con código distinto de cero para que GitHub Actions no marque la ejecución como exitosa.

El cierre alrededor de los 13 minutos es preventivo: pausa y reencola scrapers para respetar el límite de la ventana cloud. No es un crash por sí mismo.

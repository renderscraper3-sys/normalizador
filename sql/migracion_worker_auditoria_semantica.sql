-- Worker de auditoría semántica: escritura atómica, idempotente y con control optimista.
CREATE OR REPLACE FUNCTION public.procesar_auditoria_semantica_lote(
  p_items jsonb,
  p_corrida_id text,
  p_modelo text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $$
DECLARE
  v_result jsonb;
BEGIN
  IF p_items IS NULL OR jsonb_typeof(p_items) <> 'array' THEN
    RAISE EXCEPTION 'p_items debe ser un array JSON';
  END IF;
  IF jsonb_array_length(p_items) = 0 THEN
    RETURN jsonb_build_object('productos', 0, 'aprobados', 0, 'rechazados', 0, 'revision', 0);
  END IF;
  IF COALESCE(btrim(p_corrida_id), '') = '' THEN
    RAISE EXCEPTION 'p_corrida_id es obligatorio';
  END IF;

  WITH entrada AS (
    SELECT *
    FROM jsonb_to_recordset(p_items) AS x(
      ean text,
      dominio text,
      estado text,
      motivo text,
      marca_norm text,
      norm_cat1 text,
      norm_cat2 text,
      expected_source jsonb
    )
  ),
  actualizados AS (
    UPDATE public.productos AS p
    SET marca_norm = CASE WHEN x.estado = 'APROBADO' THEN COALESCE(x.marca_norm, '') ELSE '' END,
        norm_cat1 = CASE WHEN x.estado = 'APROBADO' THEN COALESCE(x.norm_cat1, '') ELSE '' END,
        norm_cat2 = CASE WHEN x.estado = 'APROBADO' THEN COALESCE(x.norm_cat2, '') ELSE '' END,
        auditado = true,
        auditado_at = now(),
        updated_at = now()
    FROM entrada AS x
    WHERE p.ean = x.ean
      AND p.auditado IS FALSE
      AND x.estado IN ('APROBADO', 'RECHAZADO', 'REVISION')
      AND x.expected_source IS NOT NULL
      AND jsonb_typeof(x.expected_source) = 'object'
      AND p.nombre IS NOT DISTINCT FROM (x.expected_source ->> 'nombre')
      AND p.marca IS NOT DISTINCT FROM (x.expected_source ->> 'marca')
      AND p.cat1 IS NOT DISTINCT FROM (x.expected_source ->> 'cat1')
      AND p.cat2 IS NOT DISTINCT FROM (x.expected_source ->> 'cat2')
      AND p.url IS NOT DISTINCT FROM (x.expected_source ->> 'url')
      AND p.tienda IS NOT DISTINCT FROM (x.expected_source ->> 'tienda')
      AND (
        x.estado <> 'APROBADO'
        OR (
          COALESCE(btrim(x.marca_norm), '') <> ''
          AND COALESCE(btrim(x.norm_cat1), '') <> ''
          AND lower(btrim(COALESCE(x.norm_cat1, ''))) NOT LIKE ALL
            (ARRAY['%temporada%','%verano%','%invierno%','%otono%','%otoño%','%primavera%','%sale%','%oferta%','%black friday%','%cyber monday%','%coleccion%','%colección%','%liquidacion%','%liquidación%','%promocion%','%promoción%','%novedad%','%destacado%','%outlet%'])
          AND lower(btrim(COALESCE(x.norm_cat2, ''))) NOT LIKE ALL
            (ARRAY['%temporada%','%verano%','%invierno%','%otono%','%otoño%','%primavera%','%sale%','%oferta%','%black friday%','%cyber monday%','%coleccion%','%colección%','%liquidacion%','%liquidación%','%promocion%','%promoción%','%novedad%','%destacado%','%outlet%'])
        )
      )
    RETURNING
      p.ean, x.dominio, x.estado, x.motivo,
      p.marca, p.cat1, p.cat2,
      p.marca_norm, p.norm_cat1, p.norm_cat2
  ),
  auditoria AS (
    INSERT INTO public.auditoria_semantica
      (corrida_id, ean, dominio, campo, valor_origen, estado, motivo, evidencia, modelo)
    SELECT
      p_corrida_id,
      a.ean,
      COALESCE(NULLIF(a.dominio, ''), 'dominio-desconocido'),
      v.campo,
      v.valor_origen,
      a.estado,
      COALESCE(a.motivo, ''),
      jsonb_build_object(
        'metodo', 'auditoria_gemini_de_campos_ingestados',
        'normalizado', v.valor_normalizado,
        'nota', 'No se consultó la ficha web en esta etapa; no se infirieron valores ausentes.'
      ),
      p_modelo
    FROM actualizados AS a
    CROSS JOIN LATERAL (VALUES
      ('marca'::text, a.marca, a.marca_norm),
      ('cat1'::text, a.cat1, a.norm_cat1),
      ('cat2'::text, a.cat2, a.norm_cat2)
    ) AS v(campo, valor_origen, valor_normalizado)
    RETURNING ean
  )
  SELECT jsonb_build_object(
    'productos', count(DISTINCT a.ean),
    'aprobados', count(DISTINCT a.ean) FILTER (WHERE a.estado = 'APROBADO'),
    'rechazados', count(DISTINCT a.ean) FILTER (WHERE a.estado = 'RECHAZADO'),
    'revision', count(DISTINCT a.ean) FILTER (WHERE a.estado = 'REVISION'),
    'registros_auditoria', (SELECT count(*) FROM auditoria)
  )
  INTO v_result
  FROM actualizados AS a;

  RETURN COALESCE(v_result, jsonb_build_object(
    'productos', 0, 'aprobados', 0, 'rechazados', 0, 'revision', 0, 'registros_auditoria', 0
  ));
END;
$$;

REVOKE ALL ON FUNCTION public.procesar_auditoria_semantica_lote(jsonb, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.procesar_auditoria_semantica_lote(jsonb, text, text) TO service_role;

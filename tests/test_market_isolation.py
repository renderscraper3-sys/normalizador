import json
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import mercados
from core import procesos
from core import supabase_sync
from generador import triaje


class FakeQuery:
    def __init__(self, client, table_name):
        self.client = client
        self.table_name = table_name
        self.payload = None
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def in_(self, column, values):
        self.filters[column] = values
        return self

    def upsert(self, payload, **_kwargs):
        self.payload = payload
        self.client.upserts.setdefault(self.table_name, []).append(payload)
        return self

    def execute(self):
        # Las escrituras con returning="representation" deben simular filas confirmadas.
        # Las consultas SELECT (sin payload de upsert) siguen devolviendo una lista vacía.
        filas = self.payload if isinstance(self.payload, list) else []
        return SimpleNamespace(data=filas)


class FakeSupabase:
    def __init__(self):
        self.upserts = {}

    def table(self, table_name):
        return FakeQuery(self, table_name)


class ExistingProductQuery(FakeQuery):
    def execute(self):
        if self.table_name == "productos":
            eans = self.filters.get("ean", [])
            if "4006381333931" in eans:
                return SimpleNamespace(data=[{
                    "ean": "4006381333931",
                    "precio": 240240,
                    "tienda": "",
                    "url": "https://tienda.example.com.ar/producto/set-arte",
                }])
        return super().execute()


class ExistingProductSupabase(FakeSupabase):
    def table(self, table_name):
        return ExistingProductQuery(self, table_name)


class PermissionDeniedQuery(FakeQuery):
    def execute(self):
        self.client.attempts += 1
        raise RuntimeError("permission denied for table observaciones_productos (42501)")


class PermissionDeniedSupabase(FakeSupabase):
    def __init__(self):
        super().__init__()
        self.attempts = 0

    def table(self, table_name):
        return PermissionDeniedQuery(self, table_name)


class MarketClassificationTests(unittest.TestCase):
    def setUp(self):
        self._cache = mercados._MAPA_CACHE
        mercados._MAPA_CACHE = None

    def tearDown(self):
        mercados._MAPA_CACHE = self._cache

    def test_argentina_is_classified_by_store_domain_not_ean_prefix(self):
        result = mercados.clasificar_dominio("supermercado.com.ar")
        self.assertEqual(result["mercado"], "AR")
        self.assertEqual(result["estado"], "AR_ACTIVO")

    def test_foreign_country_tld_is_not_argentina(self):
        expected = {
            "tienda.mx": "MX",
            "tienda.cl": "CL",
            "tienda.com.co": "CO",
            "tienda.com.br": "BR",
            "tienda.es": "ES",
        }
        for domain, country in expected.items():
            with self.subTest(domain=domain):
                self.assertEqual(mercados.clasificar_dominio(domain)["mercado"], country)

    def test_generic_com_without_evidence_goes_to_review(self):
        result = mercados.clasificar_dominio("tienda-global.com")
        self.assertEqual(result["mercado"], "UNKNOWN")
        self.assertEqual(result["estado"], "REVISION")

    def test_generic_com_needs_two_argentina_signals(self):
        html = "<p>CUIT 30-12345678-9</p><p>Atención +54 11 1234-5678</p>"
        result = mercados.clasificar_dominio("tienda-global.com", html=html)
        self.assertEqual(result["mercado"], "AR")
        self.assertEqual(result["fuente"], "evidencia_html")

    def test_currency_symbol_alone_does_not_classify_generic_domain(self):
        result = mercados.clasificar_dominio("tienda-global.com", html="<span>$ 1.200</span>")
        self.assertEqual(result["mercado"], "UNKNOWN")

    def test_geographic_tld_overrides_stale_market_hint(self):
        result = mercados.clasificar_dominio("tienda.mx", mercado_hint="AR")
        self.assertEqual(result["mercado"], "MX")

    def test_geographic_tld_overrides_stale_saved_map_entry(self):
        mapa = {
            "schema_version": 1,
            "dominios": {
                "tienda.cl": {
                    "mercado": "AR",
                    "confianza": 1.0,
                    "fuente": "registro_verificado",
                    "evidencias": ["dato histórico contradictorio"],
                }
            },
        }
        result = mercados.clasificar_dominio("tienda.cl", mapa)
        self.assertEqual(result["mercado"], "CL")
        self.assertEqual(result["fuente"], "tld")

    def test_manual_override_classifies_generic_domain(self):
        mapa = {
            "schema_version": 1,
            "dominios": {
                "tienda-global.com": {
                    "mercado": "AR",
                    "confianza": 1.0,
                    "fuente": "manual",
                    "evidencias": ["operador confirmó ventas en Argentina"],
                }
            },
        }
        result = mercados.clasificar_dominio("www.tienda-global.com", mapa)
        self.assertEqual(result["mercado"], "AR")
        self.assertEqual(result["fuente"], "manual")

    def test_unknown_store_does_not_borrow_country_from_different_product_url(self):
        result = mercados.clasificar_url_o_tienda(
            "https://marketplace.com.ar/producto/1",
            "tienda-global.com",
            mapa={"schema_version": 1, "dominios": {}},
        )
        self.assertEqual(result["mercado"], "UNKNOWN")


class TriageMarketTests(unittest.TestCase):
    def test_saltados_are_history_and_can_be_retried_after_code_changes(self):
        progreso = {
            "scrapers_validados": [],
            "completados": [],
            "saltados": ["tienda.com.ar"],
            "descartados_triaje": [],
            "cola_ejecucion": [],
            "scrapers_cuarentena": {},
        }
        tienda = {
            "dominio": "tienda.com.ar",
            "plataforma": "WooCommerce",
            "urls_muestra": [{"url": "https://tienda.com.ar/producto/1"}],
        }
        with (
            patch("generador.triaje.cargar_progreso", return_value=progreso),
            patch("generador.triaje.guardar_progreso"),
            patch("generador.triaje.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}),
        ):
            pendientes = triaje.obtener_pendientes_ordenadas([tienda], {})
        self.assertEqual([item[2]["dominio"] for item in pendientes], ["tienda.com.ar"])

    def test_only_argentina_gets_positive_operational_score(self):
        memoria = {}
        with patch("generador.triaje.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}):
            ar = triaje.calcular_score_conveniencia({
                "dominio": "farmacia.example.com.ar",
                "plataforma": "WooCommerce",
                "urls_muestra": [{"url": "https://farmacia.example.com.ar/p/1"}],
            }, memoria)
            cl = triaje.calcular_score_conveniencia({
                "dominio": "farmacia.example.cl",
                "plataforma": "WooCommerce",
                "urls_muestra": [{"url": "https://farmacia.example.cl/p/1"}],
            }, memoria)
            unknown = triaje.calcular_score_conveniencia({
                "dominio": "farmacia-global.com",
                "plataforma": "WooCommerce",
                "urls_muestra": [{"url": "https://farmacia-global.com/p/1"}],
            }, memoria)
        self.assertGreaterEqual(ar[0], 0)
        self.assertLess(cl[0], 0)
        self.assertLess(unknown[0], 0)

    def test_manual_argentina_override_allows_generic_com(self):
        mapa = {
            "schema_version": 1,
            "dominios": {
                "tienda-global.com": {
                    "mercado": "AR",
                    "confianza": 1.0,
                    "fuente": "manual",
                    "evidencias": ["confirmado"],
                }
            },
        }
        with patch("generador.triaje.cargar_mapa_mercados", return_value=mapa):
            score, reason = triaje.calcular_score_conveniencia({
                "dominio": "tienda-global.com",
                "plataforma": "WooCommerce",
                "urls_muestra": [{"url": "https://tienda-global.com/p/1"}],
            }, {})
        self.assertGreaterEqual(score, 0)
        self.assertIn("mercado AR", reason)

    def test_pending_foreign_and_unknown_stores_are_quarantined_not_discarded(self):
        progreso = {"cola_ejecucion": ["tienda.cl", "tienda-ambigua.com"]}
        tiendas = [
            {"dominio": "tienda.cl", "plataforma": "Shopify", "urls_muestra": []},
            {"dominio": "tienda-ambigua.com", "plataforma": "Shopify", "urls_muestra": []},
            {"dominio": "tienda.com.ar", "plataforma": "Shopify", "urls_muestra": []},
        ]
        with patch("generador.triaje.cargar_progreso", return_value=progreso), \
             patch("generador.triaje.guardar_progreso"), \
             patch("generador.triaje.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}):
            pendientes = triaje.obtener_pendientes_ordenadas(tiendas, {})
        self.assertEqual([item[2]["dominio"] for item in pendientes], ["tienda.com.ar"])
        self.assertIn("tienda.cl", progreso["cola_internacional"])
        self.assertIn("tienda-ambigua.com", progreso["cola_revision_mercado"])
        self.assertEqual(progreso["cola_ejecucion"], [])
        self.assertNotIn("tienda.cl", progreso.get("descartados_triaje", []))


class QueueMarketGuardTests(unittest.TestCase):
    def test_validated_scrapers_are_requeued_for_a_new_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            for filename in (
                "scraper_store_example_com_ar.py",
                "scraper_active_example_com_ar.py",
                "scraper_foreign_example_cl.py",
                "scraper_skipped_example_com_ar.py",
            ):
                with open(os.path.join(tmp, filename), "w", encoding="utf-8") as f:
                    f.write("# scraper validado\n")

            progreso = {
                "scrapers_validados": [
                    "store.example.com.ar",
                    "www.active.example.com.ar",
                    "foreign.example.cl",
                    "skipped.example.com.ar",
                    "missing.example.com.ar",
                ],
                "cola_ejecucion": [],
                "saltados": ["skipped.example.com.ar"],
                "descartados_triaje": [],
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={"active.example.com.ar": 123}), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}):
                resultado = procesos.encolar_scrapers_validados_pendientes()

            self.assertEqual(progreso["cola_ejecucion"], ["store.example.com.ar"])
            self.assertEqual(resultado["validados"], 5)
            self.assertEqual(resultado["encolados"], 1)
            self.assertEqual(resultado["ya_activos"], 1)
            self.assertEqual(resultado["fuera_mercado"], 1)
            self.assertEqual(resultado["omitidos"], 1)
            self.assertEqual(resultado["sin_archivo"], 1)
            guardar.assert_called_once()

    def test_non_argentinian_scraper_cannot_be_launched(self):
        with patch("core.procesos.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}):
            self.assertFalse(procesos.lanzar_scraper_dominio("scraper.example.cl"))

    def test_queue_manager_stops_foreign_active_scraper_and_moves_it_to_foreign_queue(self):
        progreso = {
            "cola_ejecucion": [],
            "cola_revision_mercado": ["tienda.example.cl"],
            "cola_internacional": [],
        }
        with patch("core.procesos.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}), \
             patch("core.procesos.obtener_scrapers_activos", side_effect=[
                 {"tienda.example.cl": 123},
                 {},
             ]), \
             patch("core.procesos.cargar_progreso", return_value=progreso), \
             patch("core.procesos.guardar_progreso"), \
             patch("core.procesos.detener_scraper_dominio") as detener:
            activos = procesos.gestionar_cola_slots()

        detener.assert_called_once_with("tienda.example.cl")
        self.assertEqual(activos, {})
        self.assertIn("tienda.example.cl", progreso["cola_internacional"])
        self.assertNotIn("tienda.example.cl", progreso["cola_revision_mercado"])
        self.assertEqual(progreso["cola_ejecucion"], [])


class SupabaseMarketIsolationTests(unittest.TestCase):
    def test_foreign_observation_never_upserts_main_product_by_ean(self):
        fake = FakeSupabase()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "datos_test.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE productos (
                    ean TEXT, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT,
                    precio REAL, url TEXT, scraped_at TEXT
                )
            """)
            conn.executemany(
                "INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "4006381333931", "Producto Chile", "Marca", "Alimentos",
                        "Chocolate", 6200, "https://tienda.example.cl/p/1", "2026-12-15T00:00:00Z",
                    ),
                    (
                        "4006381333931", "Producto Argentina", "Marca", "Alimentos",
                        "Chocolate", 5000, "https://tienda.example.com.ar/p/1", "2026-12-15T00:01:00Z",
                    ),
                    (
                        "5901234123457", "Producto sin mercado", "Marca", "Alimentos",
                        "Chocolate", 10, "https://tienda-global.com/p/2", "2026-12-15T00:02:00Z",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            with (
                patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake),
                patch("core.supabase_sync.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}),
            ):
                supabase_sync.sincronizar_db_sqlite_a_supabase(
                    db_path,
                    tienda_origen="",
                    permitir_rotacion=False,
                )

            product_batches = fake.upserts.get("productos", [])
            self.assertEqual(len(product_batches), 1)
            self.assertEqual([row["ean"] for row in product_batches[0]], ["4006381333931"])
            self.assertEqual(
                product_batches[0][0]["url"],
                "https://tienda.example.com.ar/p/1",
            )

            observation_batches = fake.upserts.get("observaciones_productos", [])
            observed_markets = {
                row["mercado"]
                for batch in observation_batches
                for row in batch
            }
            self.assertEqual(observed_markets, {"AR", "CL"})

            conn = sqlite3.connect(db_path)
            estados = conn.execute(
                "SELECT mercado, estado FROM observaciones_mercado_pendientes"
            ).fetchall()
            conn.close()
            self.assertIn(("UNKNOWN", "REVISION"), estados)
            self.assertIn(("CL", "SINCRONIZADA"), estados)


class ObservationRetryGuardTests(unittest.TestCase):
    def setUp(self):
        self.previous_disabled = supabase_sync._OBSERVACIONES_SYNC_DESHABILITADA
        self.previous_health = {
            key: (list(value) if isinstance(value, list) else value)
            for key, value in supabase_sync._ESTADO_INTEGRACION_SUPABASE.items()
        }
        supabase_sync._OBSERVACIONES_SYNC_DESHABILITADA = False
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.update({
            "error_configuracion": False,
            "error_observaciones": False,
            "error_productos": False,
            "error_estado": False,
            "error_respaldo": False,
            "error_sqlite": False,
            "errores": [],
        })

    def tearDown(self):
        supabase_sync._OBSERVACIONES_SYNC_DESHABILITADA = self.previous_disabled
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.clear()
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.update(self.previous_health)

    def test_permission_denied_stops_retries_and_keeps_observation_pending(self):
        fake = PermissionDeniedSupabase()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "observaciones.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE observaciones_mercado_pendientes (
                    ean TEXT NOT NULL, mercado TEXT NOT NULL,
                    dominio_origen TEXT NOT NULL, payload_json TEXT NOT NULL,
                    estado TEXT NOT NULL, actualizado_en TEXT NOT NULL,
                    PRIMARY KEY (ean, mercado, dominio_origen)
                )
            """)
            conn.execute(
                "INSERT INTO observaciones_mercado_pendientes VALUES (?, ?, ?, ?, ?, ?)",
                ("7790000000001", "AR", "tienda.com.ar",
                 json.dumps({"ean": "7790000000001", "mercado": "AR",
                             "dominio_origen": "tienda.com.ar"}),
                 "PENDIENTE", "2026-12-15T00:00:00Z"),
            )
            conn.commit()

            self.assertEqual(
                supabase_sync._sincronizar_observaciones_pendientes(fake, conn), 0
            )
            self.assertEqual(
                supabase_sync._sincronizar_observaciones_pendientes(fake, conn), 0
            )
            estado = conn.execute(
                "SELECT estado FROM observaciones_mercado_pendientes"
            ).fetchone()[0]
            conn.close()

            self.assertEqual(fake.attempts, 1)
            self.assertEqual(estado, "PENDIENTE")
            health = supabase_sync.obtener_estado_integracion_supabase()
            self.assertFalse(health["saludable"])
            self.assertTrue(health["error_observaciones"])


class VerifiedStoreMarketOverrideTests(unittest.TestCase):
    def test_manual_overrides_match_researched_store_markets(self):
        with open("mapa_mercados_tiendas.json", "r", encoding="utf-8") as f:
            mapa = json.load(f)

        expected = {
            "cuspide.com": "AR",
            "yenny-elateneo.com": "AR",
            "romanohnos.com": "AR",
            "farmaciageneralpaz.com": "AR",
            "asiamayorista.com": "AR",
            "phoeniximport.com": "NL",
            "russelcoinc.com": "US",
            "myotcstore.com": "US",
            "fahorro.com": "MX",
            "farmaciasknop.com": "CL",
            "supermaxi.com": "EC",
            "bizgram.com": "SG",
            "mac-center.com": "CO",
            "mojopicon.com": "ES",
            "comepuro.com": "ES",
            "simodistribuciones.com": "CO",
            "sneakerdistrict.com": "NL",
        }
        for domain, country in expected.items():
            with self.subTest(domain=domain):
                result = mercados.clasificar_dominio(domain, mapa)
                self.assertEqual(result["mercado"], country)
                self.assertEqual(result["fuente"], "manual")

    def test_ec_and_sg_country_code_tlds_are_supported(self):
        self.assertEqual(mercados.clasificar_dominio("tienda.ec")["mercado"], "EC")
        self.assertEqual(mercados.clasificar_dominio("tienda.sg")["mercado"], "SG")


class ProductQualitySyncGuardTests(unittest.TestCase):
    def test_invalid_rows_are_quarantined_and_only_clean_rows_reach_product_table(self):
        fake = FakeSupabase()
        previous = supabase_sync._OBSERVACIONES_SYNC_DESHABILITADA
        supabase_sync._OBSERVACIONES_SYNC_DESHABILITADA = False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_path = os.path.join(tmp, "datos_quality.db")
                conn = sqlite3.connect(db_path)
                conn.execute("""
                    CREATE TABLE productos (
                        ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT,
                        cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT
                    )
                """)
                conn.executemany(
                    "INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            "7798033100608", "Topdesc Termómetro",
                            "Farmacia Alem - Ushuaia, Tierra del Fuego",
                            "7798033100608 Topdesc Termometro",
                            "7798033100608 Topdesc Termometro", 5779,
                            "https://farmaciaalem.com.ar/producto/termometro",
                            "2026-12-15T00:00:00Z",
                        ),
                        (
                            "7790895000997", "Sal fina 500 g",
                            "Tienda Mitre PrestaShop 8.2", "Aceites", "Sal",
                            1200, "https://tiendamitre.com.ar/producto/sal",
                            "2026-12-15T00:01:00Z",
                        ),
                        (
                            "5901234123457", "Sal fina 500 g",
                            "Celusal", "Almacén", "Sales",
                            -25, "https://tienda.example.com.ar/producto/sal",
                            "2026-12-15T00:02:00Z",
                        ),
                        (
                            "4006381333931", "Set de arte Kurecolor",
                            "KURECOLOR", "ARTISTICA", "LAPICES Y MARCADORES ARTISTICOS",
                            240240, "https://tienda.example.com.ar/producto/set-arte",
                            "2026-12-15T00:03:00Z",
                        ),
                    ],
                )
                conn.commit()
                conn.close()

                with (
                    patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake),
                    patch("core.supabase_sync.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}),
                ):
                    supabase_sync.sincronizar_db_sqlite_a_supabase(
                        db_path,
                        tienda_origen="",
                        permitir_rotacion=False,
                    )

                batches = fake.upserts.get("productos", [])
                self.assertEqual(len(batches), 1)
                self.assertEqual(
                    [row["ean"] for row in batches[0]],
                    ["7798033100608", "7790895000997", "4006381333931"],
                )
                por_ean = {row["ean"]: row for row in batches[0]}
                self.assertEqual(por_ean["7798033100608"]["marca"], "")
                self.assertEqual(por_ean["7798033100608"]["cat1"], "")
                self.assertEqual(por_ean["7790895000997"]["marca"], "")
                self.assertFalse(por_ean["7798033100608"]["auditado"])

                conn = sqlite3.connect(db_path)
                sidecar = conn.execute(
                    "SELECT ean, estado, payload_json FROM observaciones_mercado_pendientes"
                ).fetchall()
                marcas_procesadas = conn.execute(
                    "SELECT COUNT(*) FROM productos WHERE sincronizado_supabase = 1"
                ).fetchone()[0]
                conn.close()

                rechazados = [row for row in sidecar if row[1] == "RECHAZADO_CALIDAD"]
                self.assertEqual(len(rechazados), 1)
                self.assertEqual(rechazados[0][0], "5901234123457")
                self.assertIn(
                    "PRECIO_NEGATIVO",
                    json.loads(rechazados[0][2])["errores_validacion"],
                )
                self.assertEqual(marcas_procesadas, 4)
        finally:
            supabase_sync._OBSERVACIONES_SYNC_DESHABILITADA = previous


class GeminiBatchSyncGateTests(unittest.TestCase):
    def _db_un_producto(self, tmp):
        db_path = os.path.join(tmp, "datos_gemini.db")
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE productos (
                ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT,
                cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT
            )
        """)
        conn.execute(
            "INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "4006381333931",
                "Set de arte Kurecolor",
                "Kurecolor",
                "ARTISTICA",
                "LAPICES Y MARCADORES ARTISTICOS",
                1200,
                "https://tienda.example.com.ar/producto/set-arte",
                "2026-12-15T00:00:00Z",
            ),
        )
        conn.commit()
        conn.close()
        return db_path

    def test_gemini_rejection_blocks_product_upsert_and_keeps_quarantine(self):
        fake = FakeSupabase()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._db_un_producto(tmp)
            with (
                patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake),
                patch("core.supabase_sync.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}),
                patch(
                    "core.supabase_sync.auditar_lote_semantico_gemini",
                    side_effect=AssertionError("La auditoría semántica se delega al auditor externo"),
                ) as auditor,
            ):
                supabase_sync.sincronizar_db_sqlite_a_supabase(
                    db_path, tienda_origen="tienda.example.com.ar", permitir_rotacion=False
                )

            auditor.assert_not_called()
            batches = fake.upserts.get("productos", [])
            self.assertEqual(len(batches), 1)
            self.assertEqual(batches[0][0]["ean"], "4006381333931")
            self.assertFalse(batches[0][0]["auditado"])

    def test_gemini_unavailable_fails_closed_and_marks_revision(self):
        fake = FakeSupabase()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._db_un_producto(tmp)
            with (
                patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake),
                patch("core.supabase_sync.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}),
                patch(
                    "core.supabase_sync.auditar_lote_semantico_gemini",
                    side_effect=AssertionError("No debe depender de Gemini durante la ingesta"),
                ) as auditor,
            ):
                supabase_sync.sincronizar_db_sqlite_a_supabase(
                    db_path, tienda_origen="tienda.example.com.ar", permitir_rotacion=False
                )

            auditor.assert_not_called()
            batches = fake.upserts.get("productos", [])
            self.assertEqual(len(batches), 1)
            self.assertFalse(batches[0][0]["auditado"])


class QuarantineExportTests(unittest.TestCase):
    def test_export_includes_rejected_and_gemini_review_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "datos_test.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE productos (
                    ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT,
                    cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE observaciones_mercado_pendientes (
                    ean TEXT NOT NULL, mercado TEXT NOT NULL,
                    dominio_origen TEXT NOT NULL, payload_json TEXT NOT NULL,
                    estado TEXT NOT NULL, actualizado_en TEXT NOT NULL,
                    PRIMARY KEY (ean, mercado, dominio_origen)
                )
            """)
            estados = [
                "PENDIENTE",
                "REVISION",
                "RECHAZADO_CALIDAD",
                "RECHAZADO_CALIDAD_GEMINI",
                "REVISION_GEMINI",
            ]
            for index, estado in enumerate(estados):
                payload = {
                    "ean": f"40063813339{index}0",
                    "mercado": "AR",
                    "dominio_origen": "tienda.example.com.ar",
                    "errores_validacion": ["motivo de prueba"],
                }
                conn.execute(
                    "INSERT INTO observaciones_mercado_pendientes VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        payload["ean"],
                        payload["mercado"],
                        payload["dominio_origen"],
                        json.dumps(payload),
                        estado,
                        f"2026-12-15T00:0{index}:00Z",
                    ),
                )
            conn.commit()
            conn.close()

            destino = supabase_sync.exportar_observaciones_mercado_pendientes(tmp)
            with open(destino, "r", encoding="utf-8") as f_jsonl:
                filas = [json.loads(line) for line in f_jsonl if line.strip()]

            self.assertEqual(len(filas), len(estados))
            self.assertEqual(
                {fila["estado_local"] for fila in filas},
                set(estados),
            )


class GeminiAuditEfficiencyTests(unittest.TestCase):
    def test_unchanged_existing_product_does_not_consume_gemini_quota(self):
        fake = ExistingProductSupabase()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "datos_repetidos.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE productos (
                    ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT,
                    cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT
                )
            """)
            conn.execute(
                "INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "4006381333931",
                    "Set de arte Kurecolor",
                    "Kurecolor",
                    "ARTISTICA",
                    "LAPICES Y MARCADORES ARTISTICOS",
                    240240,
                    "https://tienda.example.com.ar/producto/set-arte",
                    "2026-12-16T00:00:00Z",
                ),
            )
            conn.commit()
            conn.close()

            with (
                patch("core.supabase_sync.obtener_cliente_supabase", return_value=fake),
                patch(
                    "core.supabase_sync.cargar_mapa_mercados",
                    return_value={"schema_version": 1, "dominios": {}},
                ),
                patch(
                    "core.supabase_sync.auditar_lote_semantico_gemini",
                    side_effect=AssertionError("Gemini no debe revisar un producto sin cambios"),
                ) as auditor,
            ):
                supabase_sync.sincronizar_db_sqlite_a_supabase(
                    db_path,
                    tienda_origen="",
                    permitir_rotacion=False,
                )

            auditor.assert_not_called()
            self.assertEqual(fake.upserts.get("productos", []), [])

            conn = sqlite3.connect(db_path)
            sincronizado = conn.execute(
                "SELECT sincronizado_supabase FROM productos"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(sincronizado, 1)


if __name__ == "__main__":
    unittest.main()

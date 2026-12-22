import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core import scraper_runner


class SelectiveUrlQueueTests(unittest.TestCase):
    def test_default_queue_capacity_preserves_large_product_sitemaps(self):
        self.assertEqual(scraper_runner._MAX_COLA_URLS, 20000)
        self.assertEqual(scraper_runner._MAX_URLS_UNICAS_COLA, 20000)
        with patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"):
            queue = scraper_runner._BoundedUniqueDeque()
            for i in range(5000):
                queue.append(f"https://store.example.com/shop/product/item-{i}")
        summary = queue.resumen_control()
        self.assertEqual(summary["pendientes"], 5000)
        self.assertEqual(summary["aceptadas"], 5000)
        self.assertEqual(summary["descartadas_por_limite"], 0)

    def test_non_url_deques_are_not_capped_or_deduplicated(self):
        with patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.extend([b"", "", "aux", "aux", "other"])
        self.assertEqual(list(queue), [b"", "", "aux", "aux", "other"])
        self.assertIsNone(queue.maxlen)
        self.assertFalse(queue.resumen_control()["es_cola_urls"])
        self.assertEqual(queue.resumen_control()["duplicadas_bloqueadas"], 0)
        self.assertEqual(queue.resumen_control()["descartadas_por_limite"], 0)

    def test_non_url_deques_keep_their_native_explicit_maxlen(self):
        queue = scraper_runner._BoundedUniqueDeque(maxlen=2)
        queue.extend(["first", "second", "third"])
        self.assertEqual(list(queue), ["second", "third"])
        self.assertEqual(queue.maxlen, 2)

    def test_url_queue_is_bounded_deduplicated_and_blocks_external_hosts(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 2),
            patch.object(scraper_runner, "_MAX_URLS_UNICAS_COLA", 10),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/p/one")
            queue.append("https://store.example.com/p/one")
            queue.append("https://outside.example.net/product/two")
            queue.append("https://store.example.com/p/two")
            queue.append("https://store.example.com/p/three")
        self.assertEqual(
            list(queue),
            [
                "https://store.example.com/p/one",
                "https://store.example.com/p/two",
            ],
        )
        summary = queue.resumen_control()
        self.assertTrue(summary["es_cola_urls"])
        self.assertEqual(summary["pendientes"], 2)
        self.assertEqual(summary["duplicadas_bloqueadas"], 1)
        self.assertEqual(summary["externas_bloqueadas"], 1)
        self.assertEqual(summary["descartadas_por_limite"], 2)

    def test_external_only_deques_are_not_treated_as_scraper_url_queues(self):
        with patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.extend([
                "https://cdn.example.net/a",
                "https://cdn.example.net/b",
            ])
        self.assertEqual(len(queue), 2)
        self.assertFalse(queue.resumen_control()["es_cola_urls"])
        self.assertEqual(queue.resumen_control()["pendientes"], 0)

    def test_mixed_deque_counts_only_urls_for_the_scraper_host(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 1),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.extend([
                "https://cdn.example.net/a",
                "https://cdn.example.net/b",
            ])
            queue.append("https://store.example.com/product/1")
            queue.append("https://store.example.com/product/2")
        self.assertEqual(len(queue), 3)
        self.assertEqual(queue.resumen_control()["pendientes"], 1)
        self.assertEqual(queue.resumen_control()["descartadas_por_limite"], 1)

    def test_pending_counter_tracks_enqueue_dequeue_eviction_and_clear(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 2),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/category/one")
            queue.append("https://store.example.com/category/two")
            self.assertEqual(queue._cantidad_urls(), 2)
            queue.popleft()
            self.assertEqual(queue._cantidad_urls(), 1)
            queue.appendleft("https://store.example.com/product/three")
            self.assertEqual(queue._cantidad_urls(), 2)
            queue.appendleft("https://store.example.com/product/four")
            self.assertEqual(queue._cantidad_urls(), 2)
            queue.pop()
            self.assertEqual(queue._cantidad_urls(), 1)
            queue.clear()
            self.assertEqual(queue._cantidad_urls(), 0)

    def test_pending_counter_does_not_scan_the_deque(self):
        with patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/category/one")
            with patch.object(
                queue,
                "_es_host_permitido",
                side_effect=AssertionError("pending counter must be O(1)"),
            ):
                self.assertEqual(queue._cantidad_urls(), 1)

    def test_priority_eviction_uses_rightmost_url_without_scanning_mixed_queue(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 2),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/category/one")
            queue.append("https://store.example.com/category/two")
            with patch.object(
                queue,
                "_es_host_permitido",
                wraps=queue._es_host_permitido,
            ) as host_check:
                queue.appendleft("https://store.example.com/product/three")
            self.assertEqual(
                list(queue),
                [
                    "https://store.example.com/product/three",
                    "https://store.example.com/category/one",
                ],
            )
            self.assertEqual(queue._cantidad_urls(), 2)
            self.assertEqual(host_check.call_count, 2)

    def test_priority_eviction_falls_back_for_mixed_deque(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 2),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/category/one")
            queue.append("https://store.example.com/category/two")
            queue.append("auxiliary")
            queue.appendleft("https://store.example.com/product/three")
        self.assertEqual(
            list(queue),
            [
                "https://store.example.com/product/three",
                "https://store.example.com/category/one",
                "auxiliary",
            ],
        )
        self.assertEqual(queue._cantidad_urls(), 2)

    def test_short_p_route_is_ambiguous_unless_it_has_product_identifier(self):
        self.assertEqual(
            scraper_runner._clasificar_url_cola("https://store.example.com/p/revista"),
            "ruta_p_ambigua",
        )
        self.assertEqual(
            scraper_runner._clasificar_url_cola("https://store.example.com/p/item-12345"),
            "producto_probable",
        )
        self.assertEqual(
            scraper_runner._clasificar_url_cola("https://store.example.com/product/item"),
            "producto_probable",
        )
        self.assertEqual(
            scraper_runner._clasificar_url_cola("https://store.example.com/p/item-12345"),
            "producto_probable",
        )

    def test_product_detail_routes_cover_uuid_p_and_store_slug_patterns(self):
        self.assertEqual(
            scraper_runner._clasificar_url_cola(
                "https://store.example.com/p/muneca-paloma-hadita/168a8efc-756e-4cf4-9287-78d24445b4f9"
            ),
            "producto_probable",
        )
        # Los slugs largos bajo /tienda/ o en raíz no se adelantan solo por su forma.
        # Pueden ser productos, campañas o navegación; permanecen en FIFO hasta obtener evidencia.
        self.assertEqual(
            scraper_runner._clasificar_url_cola(
                "https://store.example.com/tienda/jean-paul-gaultier-classique-edt-x100ml"
            ),
            "ruta_tienda_ambigua",
        )
        self.assertEqual(
            scraper_runner._clasificar_url_cola(
                "https://store.example.com/talonario-congreso-recibi-mediano"
            ),
            "ruta_raiz_ambigua",
        )
        self.assertEqual(
            scraper_runner._clasificar_url_cola(
                "https://store.example.com/dulce_de_leche_aireado_la_serenisima_x300_gr"
            ),
            "ruta_raiz_ambigua",
        )
        self.assertEqual(
            scraper_runner._clasificar_url_cola("https://store.example.com/p/revista"),
            "ruta_p_ambigua",
        )

    def test_append_automatically_promotes_product_urls_ahead_of_navigation(self):
        with patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/categoria/libreria")
            queue.append("https://store.example.com/shop/product/auriculares-x")
        self.assertEqual(
            list(queue),
            [
                "https://store.example.com/shop/product/auriculares-x",
                "https://store.example.com/categoria/libreria",
            ],
        )
        self.assertEqual(queue.resumen_control()["pendientes"], 2)

    def test_product_priority_displaces_navigation_when_pending_queue_is_full(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 2),
            patch.object(scraper_runner, "_MAX_URLS_UNICAS_COLA", 20),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/categoria/a")
            queue.append("https://store.example.com/categoria/b")
            queue.append("https://store.example.com/product/one")
            queue.append("https://store.example.com/product/two")
        self.assertEqual(
            list(queue),
            [
                "https://store.example.com/product/two",
                "https://store.example.com/product/one",
            ],
        )
        summary = queue.resumen_control()
        self.assertEqual(summary["pendientes"], 2)
        self.assertEqual(summary["descartadas_por_limite"], 2)

    def test_unique_url_budget_is_independent_from_smoke_test_pending_limit(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com"),
            patch.object(scraper_runner, "_MAX_COLA_URLS", 2),
            patch.object(scraper_runner, "_MAX_URLS_UNICAS_COLA", 20),
        ):
            queue = scraper_runner._BoundedUniqueDeque()
            queue.append("https://store.example.com/categoria/a")
            queue.append("https://store.example.com/categoria/b")
            # Aunque la cola pendiente esté llena, la ficha debe entrar y
            # desplazar una URL de navegación, no ser rechazada por cupo global.
            queue.append("https://store.example.com/product/sku-12345")
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0], "https://store.example.com/product/sku-12345")

    def test_queue_event_log_ignores_non_url_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = (
                scraper_runner._DIR,
                scraper_runner._LOCK,
                scraper_runner._RUTA_EVENTOS_COLA,
                scraper_runner._EVENTOS_COLA_ESCRITOS,
                scraper_runner._EVENTOS_COLA_OMITIDOS,
            )
            scraper_runner._DIR = Path(tmp)
            scraper_runner._LOCK = threading.Lock()
            scraper_runner._RUTA_EVENTOS_COLA = Path(tmp) / "queue_events.jsonl"
            scraper_runner._EVENTOS_COLA_ESCRITOS = 0
            scraper_runner._EVENTOS_COLA_OMITIDOS = 0
            try:
                scraper_runner._registrar_evento_cola("enqueued", b"")
                scraper_runner._registrar_evento_cola("enqueued", "")
                scraper_runner._registrar_evento_cola(
                    "enqueued", "https://store.example.com/product/1"
                )
                rows = [
                    json.loads(line)
                    for line in scraper_runner._RUTA_EVENTOS_COLA.read_text(
                        encoding="utf-8"
                    ).splitlines()
                ]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["url_type"], "producto_probable")
            finally:
                (
                    scraper_runner._DIR,
                    scraper_runner._LOCK,
                    scraper_runner._RUTA_EVENTOS_COLA,
                    scraper_runner._EVENTOS_COLA_ESCRITOS,
                    scraper_runner._EVENTOS_COLA_OMITIDOS,
                ) = old


if __name__ == "__main__":
    unittest.main()

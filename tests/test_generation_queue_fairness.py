import unittest

from generador.triaje import ordenar_pendientes_por_fallos


def tienda(dominio):
    return {"dominio": dominio}


class GenerationQueueFairnessTests(unittest.TestCase):
    def test_untried_stores_are_prioritized_over_repeated_failures(self):
        pendientes = [
            (150, "más score", tienda("fallida-a.com")),
            (120, "sin intentos", tienda("nueva-b.com")),
            (140, "más intentos", tienda("fallida-c.com")),
        ]
        fallos = {
            "fallida-a.com": {"intentos": 1},
            "fallida-c.com": {"intentos": 2},
        }

        orden = ordenar_pendientes_por_fallos(pendientes, fallos)

        self.assertEqual(
            [item[2]["dominio"] for item in orden],
            ["nueva-b.com", "fallida-a.com", "fallida-c.com"],
        )

    def test_untried_stores_keep_score_order_and_failures_are_not_dropped(self):
        pendientes = [
            (100, "b", tienda("nueva-b.com")),
            (130, "a", tienda("nueva-a.com")),
            (150, "fallida.com", tienda("fallida.com")),
        ]

        orden = ordenar_pendientes_por_fallos(
            pendientes, {"fallida.com": {"intentos": 1}}
        )

        self.assertEqual(
            [item[2]["dominio"] for item in orden],
            ["nueva-a.com", "nueva-b.com", "fallida.com"],
        )
        self.assertEqual(len(orden), len(pendientes))

    def test_http_cooldown_stores_are_deferred_after_ready_candidates(self):
        pendientes = [
            (200, "rate limited", tienda("limitada.com")),
            (100, "normal", tienda("nueva.com")),
        ]
        fallos = {
            "limitada.com": {
                "intentos": 0,
                "transitorio": True,
                "reintento_despues_epoch": 9999999999,
            }
        }
        orden = ordenar_pendientes_por_fallos(pendientes, fallos)
        self.assertEqual(
            [item[2]["dominio"] for item in orden],
            ["nueva.com", "limitada.com"],
        )

    def test_failed_stores_are_ordered_by_attempt_count_before_score(self):
        pendientes = [
            (180, "dos", tienda("dos.com")),
            (90, "uno", tienda("uno.com")),
        ]

        orden = ordenar_pendientes_por_fallos(
            pendientes,
            {"dos.com": {"intentos": 2}, "uno.com": {"intentos": 1}},
        )

        self.assertEqual(
            [item[2]["dominio"] for item in orden],
            ["uno.com", "dos.com"],
        )


if __name__ == "__main__":
    unittest.main()

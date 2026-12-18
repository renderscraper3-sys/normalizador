import unittest
from types import SimpleNamespace

from ops.auditoria_calidad_productos import auditar_calidad_catalogo


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.start = 0
        self.stop = len(rows)

    def select(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def range(self, start, end):
        self.start = start
        self.stop = end + 1
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows[self.start:self.stop])


class FakeSupabase:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def table(self, _name):
        self.calls += 1
        return FakeQuery(self.rows)


class HistoricalProductQualityAuditTests(unittest.TestCase):
    def test_audit_pages_catalog_and_returns_aggregates_without_product_data(self):
        rows = [
            {
                "ean": "7798033100608",
                "nombre": "Topdesc Termómetro",
                "marca": "Farmacia Alem - Ushuaia, Tierra del Fuego",
                "cat1": "Termómetros",
                "cat2": "Termómetros digitales",
                "tienda": "farmaciaalem.com.ar",
                "url": "https://farmaciaalem.com.ar/producto/termometro",
            },
            {
                "ean": "4006381333931",
                "nombre": "Set de arte Kurecolor",
                "marca": "Kurecolor",
                "cat1": "ARTISTICA",
                "cat2": "LAPICES Y MARCADORES ARTISTICOS",
                "tienda": "tienda.example.com.ar",
                "url": "https://tienda.example.com.ar/producto/set-arte",
            },
            {
                "ean": "7790895000997",
                "nombre": "Sal fina 500 g",
                "marca": "Tienda Mitre PrestaShop 8.2",
                "cat1": "Aceites",
                "cat2": "Sal",
                "precio": -25,
                "tienda": "tiendamitre.com.ar",
                "url": "https://tiendamitre.com.ar/producto/sal",
            },
        ]
        fake = FakeSupabase(rows)

        reporte = auditar_calidad_catalogo(fake, page_size=2)

        self.assertEqual(reporte["filas_revisadas"], 3)
        self.assertEqual(reporte["filas_rechazadas"], 2)
        self.assertEqual(reporte["filas_sin_alertas_deterministicas"], 1)
        self.assertIn("MARCA_COINCIDE_CON_TIENDA_ORIGEN", reporte["motivos_rechazo"])
        self.assertIn("MARCA_PARECE_PLATAFORMA_WEB", reporte["motivos_rechazo"])
        self.assertIn("PRECIO_NEGATIVO", reporte["motivos_rechazo"])
        self.assertEqual(fake.calls, 2)
        serialized = str(reporte)
        for sensitive in ("7798033100608", "4006381333931", "Topdesc Termómetro", "https://"):
            self.assertNotIn(sensitive, serialized)
        self.assertFalse(reporte["privacidad"]["incluye_ean"])
        self.assertFalse(reporte["privacidad"]["incluye_filas_individuales"])

    def test_invalid_page_size_is_rejected(self):
        fake = FakeSupabase([])
        with self.assertRaises(ValueError):
            auditar_calidad_catalogo(fake, page_size=1001)


if __name__ == "__main__":
    unittest.main()

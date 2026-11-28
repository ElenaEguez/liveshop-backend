"""Promociones sobre un producto activo con precio 0 (caso Gaia antes de recibir
la compra): los endpoints de la pantalla de Promociones responden sin errores y
la tienda pública no lo muestra (un producto de precio 0 no se vende en la web).
"""
from django.test import override_settings

from products.tests_precio_cero import _PrecioCeroBase

URL = '/api/v1/promociones/'


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PromocionSobrePrecioCeroTests(_PrecioCeroBase):
    precio_editable = False

    def setUp(self):
        super().setUp()
        self.vendor.slug = 'tienda-precio-cero'
        self.vendor.promociones_web_habilitadas = True
        self.vendor.save(update_fields=['slug', 'promociones_web_habilitadas'])
        self.product = self._producto_sin_precio()

    def _crear(self, tipo, valor):
        return self.client.post(URL, {
            'nombre': f'Promo {tipo}',
            'tipo': tipo,
            'valor': valor,
            'productos': [self.product.id],
            'categorias': [],
            'aplica_web': True,
            'aplica_pos': False,
            'aplica_live': False,
            'activa': True,
        }, format='json')

    def test_pantalla_muestra_cero_y_la_tienda_lo_oculta(self):
        for tipo, valor in (('porcentaje', '10'), ('monto', '5')):
            with self.subTest(tipo=tipo):
                alta = self._crear(tipo, valor)
                self.assertEqual(alta.status_code, 201, alta.data)

                previa = self.client.post(f'{URL}vista-previa/', {
                    'tipo': tipo,
                    'valor': valor,
                    'productos': [self.product.id],
                    'categorias': [],
                }, format='json')
                self.assertEqual(previa.status_code, 200, previa.data)
                self.assertEqual(previa.data['ejemplos'][0]['precio_antes'], '0.00')
                self.assertEqual(previa.data['ejemplos'][0]['precio_despues'], '0.00')

                lista = self.client.get(URL)
                self.assertEqual(lista.status_code, 200, lista.data)

                base = f'/api/public/{self.vendor.slug}/products/'
                catalogo = self.client.get(base)
                self.assertEqual(catalogo.status_code, 200, catalogo.data)
                self.assertEqual(catalogo.data['results'], [])
                detalle = self.client.get(f'{base}{self.product.id}/')
                self.assertEqual(detalle.status_code, 404)

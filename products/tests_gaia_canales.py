"""Regresión de Gaia (precio_editable=False): el precio que asigna la compra se
ve igual en POS, web y Live."""
import json
from decimal import Decimal

from products.models import Product
from products.tests_canales import CanalesBase


class GaiaPrecioEnTodosLosCanalesTests(CanalesBase):
    precio_editable = False

    def test_alta_sin_precio_y_recepcion_se_ven_igual_en_todos_los_canales(self):
        alta = self.client.post('/api/v1/products/', {
            'name': 'Prenda Gaia', 'category': self.category.id,
            'sell_by': '["unidad"]', 'variants': '[]',
            'internal_code': 'GAIA-1',
            # Sin almacén se crea un lote vacío aparte, y el catálogo del Live
            # (que mira solo el primer lote) oculta el producto aunque luego
            # tenga stock. Es anterior a este cambio y vive en livestreams/.
            'inventory_distribution': json.dumps(
                [{'almacen_id': self.almacen.id, 'quantity': 0}],
            ),
            'is_active': 'true', 'is_active_live': 'true',
            'is_active_pos': 'true', 'is_active_web': 'true',
        }, format='multipart')
        self.assertEqual(alta.status_code, 201, alta.data)
        product = Product.objects.get(pk=alta.data['id'])
        self.assertEqual(product.price, Decimal('0'))

        self.recibir_compra(product, '150.00')

        self.assertMismoPrecioEnTodosLosCanales(product, '150.00')

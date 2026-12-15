"""Setting PROMOCIONES_WEB_HABILITADAS: canal web de las promociones."""
from decimal import Decimal

from django.test import override_settings

from products.models import DescuentoPrecio, Inventory
from products.pricing import precio_vigente, precios_vigentes_bulk
from products.tests_precio_cero import _PrecioCeroBase
from website_builder.models import CartOrder

URL = '/api/v1/promociones/'
MENSAJE = 'Las promociones en la tienda web están desactivadas temporalmente.'


class _CanalWebBase(_PrecioCeroBase):
    def setUp(self):
        super().setUp()
        self.vendor.slug = 'tienda-canal-web'
        # Tienda encendida: estos tests prueban el interruptor del servidor.
        self.vendor.promociones_web_habilitadas = True
        self.vendor.save(update_fields=['slug', 'promociones_web_habilitadas'])
        self.product = self._producto_sin_precio()
        self.product.price = Decimal('100.00')
        self.product.stock = 10
        self.product.save(update_fields=['price', 'stock'])
        Inventory.objects.create(product=self.product, quantity=10)

    def _payload(self, **extra):
        data = {
            'nombre': 'Promo',
            'tipo': 'porcentaje',
            'valor': '10',
            'productos': [self.product.id],
            'categorias': [],
            'aplica_web': True,
            'aplica_pos': False,
            'aplica_live': False,
            'activa': True,
        }
        data.update(extra)
        return data

    def _promo_web_existente(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10%', tipo='porcentaje',
            valor=Decimal('10'), aplica_web=True,
        )
        promo.productos.add(self.product)
        return promo

    def _catalogo(self):
        return self.client.get(
            f'/api/public/{self.vendor.slug}/products/{self.product.id}/',
        ).data

    def _checkout(self):
        return self.client.post(f'/api/public/{self.vendor.slug}/checkout/', {
            'customer_name': 'Cliente',
            'customer_phone': '70000000',
            'delivery_method': 'pickup',
            'payment_method': 'efectivo',
            'items': [{'product_id': self.product.id, 'quantity': 1}],
        }, format='json')


@override_settings(PROMOCIONES_WEB_HABILITADAS=False)
class CanalWebDeshabilitadoTests(_CanalWebBase):
    def test_config_informa_deshabilitado(self):
        response = self.client.get(f'{URL}config/')

        self.assertIs(response.data['canal_web_habilitado'], False)

    def test_crear_con_web_se_rechaza(self):
        response = self.client.post(URL, self._payload(), format='json')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual([str(e) for e in response.data['aplica_web']], [MENSAJE])
        self.assertFalse(DescuentoPrecio.objects.exists())

    def test_omitir_aplica_web_no_activa_el_valor_por_defecto(self):
        payload = self._payload(aplica_pos=True)
        del payload['aplica_web']

        response = self.client.post(URL, payload, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(DescuentoPrecio.objects.get().aplica_web)

    def test_activar_web_en_promocion_existente_se_rechaza(self):
        promo = self._promo_web_existente()

        response = self.client.patch(
            f'{URL}{promo.id}/', {'aplica_web': True}, format='json',
        )

        self.assertEqual(response.status_code, 400, response.data)

    def test_promocion_web_existente_se_puede_desactivar(self):
        promo = self._promo_web_existente()

        response = self.client.patch(
            f'{URL}{promo.id}/', {'activa': False}, format='json',
        )

        self.assertEqual(response.status_code, 200, response.data)

    def test_catalogo_y_precio_vigente_usan_precio_base(self):
        self._promo_web_existente()

        item = self._catalogo()

        self.assertEqual(item['precio_final'], '100.00')
        self.assertIsNone(item['precio_tachado'])
        self.assertIsNone(item['promocion_porcentaje'])
        self.assertIsNone(item['promocion_id'])
        self.assertIsNone(precio_vigente(self.product, 'web')['promocion'])
        bulk = precios_vigentes_bulk([self.product], 'web')
        self.assertEqual(bulk[self.product.id]['precio_final'], Decimal('100.00'))

    def test_checkout_cobra_precio_base(self):
        self._promo_web_existente()

        response = self._checkout()

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['total_amount'], '100.00')
        self.assertIsNone(CartOrder.objects.get().items.get().promocion)


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class CanalWebHabilitadoTests(_CanalWebBase):
    def test_config_informa_habilitado(self):
        response = self.client.get(f'{URL}config/')

        self.assertIs(response.data['canal_web_habilitado'], True)

    def test_crear_con_web(self):
        response = self.client.post(URL, self._payload(), format='json')

        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(DescuentoPrecio.objects.get().aplica_web)

    def test_catalogo_y_checkout_aplican_la_promocion(self):
        self._promo_web_existente()

        self.assertEqual(self._catalogo()['precio_final'], '90.00')
        response = self._checkout()

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['total_amount'], '90.00')

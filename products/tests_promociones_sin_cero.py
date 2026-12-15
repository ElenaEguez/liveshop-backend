"""Ninguna promoción puede dejar una línea en Bs 0."""
from decimal import Decimal

from django.test import override_settings

from products.models import Category, DescuentoPrecio, Product
from products.pricing import (
    mejor_descuento_pedido,
    precio_vigente,
    precios_vigentes_bulk,
)
from products.tests_promociones_canal_web import _CanalWebBase

URL = '/api/v1/promociones/'


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class FormularioNoPermiteDejarEnCeroTests(_CanalWebBase):
    def _assert_rechazada(self, response, fragmento):
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn(fragmento, str(response.data['valor'][0]))

    def test_porcentaje_100_o_mas(self):
        for valor in ('100', '150'):
            with self.subTest(valor=valor):
                response = self.client.post(
                    URL, self._payload(valor=valor), format='json',
                )
                self._assert_rechazada(response, 'porcentaje menor que 100')
        self.assertFalse(DescuentoPrecio.objects.exists())

    def test_monto_igual_o_mayor_que_el_precio_nombra_el_producto(self):
        for valor in ('100', '500'):
            with self.subTest(valor=valor):
                response = self.client.post(
                    URL, self._payload(tipo='monto', valor=valor), format='json',
                )
                self._assert_rechazada(response, 'Sin precio (Bs 100.00)')
        self.assertFalse(DescuentoPrecio.objects.exists())

    def test_monto_menor_que_el_precio_se_acepta(self):
        response = self.client.post(
            URL, self._payload(tipo='monto', valor='99.99'), format='json',
        )

        self.assertEqual(response.status_code, 201, response.data)

    def test_revisa_productos_de_subcategorias(self):
        hija = Category.objects.create(
            vendor=self.vendor, name='Hija', slug='hija', parent=self.category,
        )
        Product.objects.create(
            vendor=self.vendor, category=hija, name='Barato', price=Decimal('20'),
        )

        response = self.client.post(URL, self._payload(
            tipo='monto', valor='30', productos=[], categorias=[self.category.id],
        ), format='json')

        self._assert_rechazada(response, 'Barato (Bs 20.00)')

    def test_vista_previa_avisa(self):
        response = self.client.post(f'{URL}vista-previa/', {
            'tipo': 'monto', 'valor': '100',
            'productos': [self.product.id], 'categorias': [],
        }, format='json')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('Sin precio (Bs 100.00)', response.data['error'])

    def test_promocion_antigua_en_cero_se_puede_desactivar_pero_no_activar(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Vieja', tipo='porcentaje',
            valor=Decimal('100'), aplica_web=True,
        )
        promo.productos.add(self.product)
        url = f'{URL}{promo.id}/'

        apagar = self.client.patch(url, {'activa': False}, format='json')
        encender = self.client.patch(url, {'activa': True}, format='json')

        self.assertEqual(apagar.status_code, 200, apagar.data)
        self.assertEqual(encender.status_code, 400, encender.data)


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PricingNuncaDejaEnCeroTests(_CanalWebBase):
    """Promociones que quedaron inválidas después de guardarse (cambió el precio)."""

    def _promo(self, tipo, valor):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre=f'{tipo} {valor}', tipo=tipo,
            valor=Decimal(valor), aplica_web=True,
        )
        promo.productos.add(self.product)
        return promo

    def test_se_ignora_en_precio_vigente_catalogo_y_checkout(self):
        for tipo, valor in (('porcentaje', '100'), ('monto', '100'), ('monto', '500')):
            with self.subTest(tipo=tipo, valor=valor):
                DescuentoPrecio.objects.all().delete()
                self._promo(tipo, valor)

                vigente = precio_vigente(self.product, 'web')
                bulk = precios_vigentes_bulk([self.product], 'web')
                pedido = mejor_descuento_pedido(
                    [{'producto': self.product, 'cantidad': 2}], None, 'web',
                )

                self.assertEqual(vigente['precio_final'], Decimal('100.00'))
                self.assertIsNone(vigente['promocion'])
                self.assertEqual(bulk[self.product.id]['precio_final'], Decimal('100.00'))
                self.assertEqual(pedido['total'], Decimal('200.00'))
                self.assertIsNone(self._catalogo()['promocion_id'])

        response = self._checkout()
        self.assertEqual(response.data['total_amount'], '100.00')

    def test_redondeo_que_llega_a_cero_se_ignora(self):
        self.product.price = Decimal('0.40')
        self.product.save(update_fields=['price'])
        self._promo('porcentaje', '99.99')

        self.assertEqual(
            precio_vigente(self.product, 'web')['precio_final'], Decimal('0.40'),
        )

    def test_gana_la_mejor_promocion_que_no_deja_en_cero(self):
        self._promo('monto', '500')
        valida = self._promo('porcentaje', '20')

        vigente = precio_vigente(self.product, 'web')

        self.assertEqual(vigente['promocion'], valida)
        self.assertEqual(vigente['precio_final'], Decimal('80.00'))

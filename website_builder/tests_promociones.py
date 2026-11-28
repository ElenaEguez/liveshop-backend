"""
Tests de Fase 2B, objetivo 2B-C: promociones aplicadas en la tienda web
(catálogo público y checkout). El precio SIEMPRE se calcula en el backend.
"""
import uuid
from decimal import Decimal

from django.test import override_settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from payments.models import Cupon
from products.models import DescuentoPrecio, Inventory, Product
from reporting.services import lineas_de_venta, resumen
from vendors.models import Vendor
from website_builder.models import CartOrder, CartOrderItem

User = get_user_model()


def _make_vendor():
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(email=f'web_{uid}@test.com', password='testpass123')
    return Vendor.objects.create(
        user=user, nombre_tienda=f'Tienda {uid}', slug=f'tienda-{uid}',
        promociones_web_habilitadas=True,
    )


def _make_product(vendor, price='100.00'):
    uid = uuid.uuid4().hex[:8]
    product = Product.objects.create(
        vendor=vendor, name=f'Producto {uid}', price=Decimal(price),
        sku=f'SKU-{uid}', stock=10, is_active=True, is_active_web=True,
    )
    Inventory.objects.create(
        product=product, quantity=10, purchase_cost=Decimal('5.00'), is_active=True,
    )
    return product


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class CatalogoPublicoPromocionTestCase(APITestCase):
    def setUp(self):
        self.vendor = _make_vendor()
        self.product = _make_product(self.vendor, '100.00')

    def test_sin_promocion_no_muestra_precio_tachado_nuevo(self):
        url = reverse('public-product-detail', args=[self.vendor.slug, self.product.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['precio_final'], '100.00')
        self.assertIsNone(response.data['precio_tachado'])
        self.assertIsNone(response.data['promocion_id'])

    def test_con_promocion_catalogo_muestra_antes_despues_y_porcentaje(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.productos.add(self.product)

        url = reverse('public-catalog', args=[self.vendor.slug])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        resultados = response.data['results']
        item = next(r for r in resultados if r['id'] == self.product.id)
        self.assertEqual(item['precio_tachado'], '100.00')
        self.assertEqual(item['precio_final'], '90.00')
        self.assertEqual(item['promocion_porcentaje'], 10)
        self.assertEqual(item['promocion_id'], promo.id)

    def test_promocion_fuera_de_fecha_no_se_muestra(self):
        from django.utils import timezone
        hoy = timezone.localdate()
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Futura', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True, fecha_inicio=hoy.replace(year=hoy.year + 1),
        )
        promo.productos.add(self.product)
        url = reverse('public-product-detail', args=[self.vendor.slug, self.product.id])
        response = self.client.get(url)
        self.assertIsNone(response.data['promocion_id'])
        self.assertEqual(response.data['precio_final'], '100.00')


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class CheckoutPromocionTestCase(APITestCase):
    def setUp(self):
        self.vendor = _make_vendor()
        self.product = _make_product(self.vendor, '100.00')
        self.checkout_url = reverse('public-checkout', args=[self.vendor.slug])

    def _payload(self, **overrides):
        payload = {
            'customer_name': 'Cliente Web',
            'customer_phone': '70000000',
            'customer_email': '',
            'customer_address': '',
            'delivery_method': 'pickup',
            'payment_method': 'efectivo',
            'items': [{'product_id': self.product.id, 'quantity': 1}],
        }
        payload.update(overrides)
        return payload

    def test_sin_promociones_cobra_precio_normal_igual_que_antes(self):
        response = self.client.post(self.checkout_url, self._payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        item = CartOrderItem.objects.get(order_id=response.data['id'])
        self.assertEqual(item.unit_price, Decimal('100.00'))
        self.assertIsNone(item.promocion_id)

    def test_con_promocion_cobra_precio_final_y_guarda_metadata(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.productos.add(self.product)

        response = self.client.post(self.checkout_url, self._payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = CartOrder.objects.get(pk=response.data['id'])
        item = CartOrderItem.objects.get(order=order)

        self.assertEqual(item.unit_price, Decimal('90.00'))
        self.assertEqual(item.precio_base, Decimal('100.00'))
        self.assertEqual(item.descuento_promocion, Decimal('10.00'))
        self.assertEqual(item.promocion_id, promo.id)
        self.assertEqual(order.total_amount, Decimal('90.00'))

    def test_manipular_precio_en_la_peticion_no_cambia_lo_cobrado(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.productos.add(self.product)

        payload = self._payload()
        payload['items'][0]['unit_price'] = '1.00'  # el serializer ni siquiera acepta este campo
        payload['items'][0]['price'] = '1.00'
        response = self.client.post(self.checkout_url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['total_amount'], '90.00')

    def test_promocion_mayor_que_cupon_se_aplica_la_promocion(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='20%', tipo='porcentaje', valor=Decimal('20'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        cupon = Cupon.objects.create(
            vendor=self.vendor, codigo='CUP5', tipo='porcentaje', valor=Decimal('5'),
            aplica_live=True,
        )
        response = self.client.post(
            self.checkout_url, self._payload(cupon_codigo='CUP5'), format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['total_amount'], '80.00')
        cupon.refresh_from_db()
        self.assertEqual(cupon.usos_actuales, 0)

    def test_cupon_mayor_que_promocion_se_aplica_el_cupon(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='5%', tipo='porcentaje', valor=Decimal('5'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        cupon = Cupon.objects.create(
            vendor=self.vendor, codigo='CUP20', tipo='porcentaje', valor=Decimal('20'),
            aplica_live=True,
        )
        response = self.client.post(
            self.checkout_url, self._payload(cupon_codigo='CUP20'), format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['total_amount'], '80.00')
        item = CartOrderItem.objects.get(order_id=response.data['id'])
        self.assertIsNone(item.promocion_id)
        cupon.refresh_from_db()
        self.assertEqual(cupon.usos_actuales, 1)

    def test_pedido_con_promocion_aparece_en_lineas_de_venta_y_resumen_cuadra(self):
        import datetime
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        response = self.client.post(self.checkout_url, self._payload(), format='json')
        order = CartOrder.objects.get(pk=response.data['id'])
        order.status = 'confirmed'
        order.save(update_fields=['status'])

        hoy = datetime.date.today()
        lineas = lineas_de_venta(self.vendor, hoy.replace(day=1), hoy, 'web')
        self.assertEqual(len(lineas), 1)
        self.assertEqual(lineas[0]['subtotal_neto'], Decimal('90.00'))

        r = resumen(self.vendor, hoy.replace(day=1), hoy, 'web')
        self.assertEqual(r['ingreso_ventas'], Decimal('90.00'))
        suma_producto = sum(p['ingreso'] for p in r['ventas_por_producto'])
        self.assertEqual(suma_producto, r['ingreso_ventas'])

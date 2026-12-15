"""La tienda pública no muestra ni vende productos con precio 0."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from payments.models import Cupon
from products.models import Category, Inventory, Product, ProductVariant
from vendors.models import Almacen, Sucursal, Vendor
from website_builder.models import CartOrder, CartOrderItem

MENSAJE_TOTAL = 'Este producto no está disponible para la venta en línea'


def mensaje(nombre):
    return (
        f'«{nombre}» no está disponible para la venta en línea. '
        'Quítelo del carrito para continuar.'
    )

BASE = '/api/public/tienda-test'


class TiendaPublicaPrecioCeroTests(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            email='web-precio-cero@test.com', password='x',
        )
        self.vendor = Vendor.objects.create(
            user=user, nombre_tienda='Tienda test', slug='tienda-test',
            precio_editable=False,
        )
        sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', activa=True,
        )
        self.almacen = Almacen.objects.create(
            sucursal=sucursal, nombre='Principal', activo=True,
        )
        self.category = Category.objects.create(
            vendor=self.vendor, name='Con precio', slug='con-precio',
        )
        self.category_cero = Category.objects.create(
            vendor=self.vendor, name='Sin precio', slug='sin-precio',
        )
        self.con_precio = self._producto('Con precio', '100.00', self.category)
        self.sin_precio = self._producto('Sin precio', '0', self.category_cero)

    def _producto(self, name, price, category):
        product = Product.objects.create(
            vendor=self.vendor, category=category, name=name,
            price=Decimal(price), stock=10, is_active=True, is_active_web=True,
        )
        Inventory.objects.create(product=product, almacen=self.almacen, quantity=10)
        return product

    def _checkout(self, *lineas, **extra):
        data = {
            'customer_name': 'Cliente',
            'customer_phone': '70000000',
            'delivery_method': 'pickup',
            'payment_method': 'efectivo',
            'items': [
                {'product_id': product.id, 'quantity': qty} for product, qty in lineas
            ],
        }
        data.update(extra)
        return self.client.post(f'{BASE}/checkout/', data, format='json')

    def _stock(self, product):
        return Inventory.objects.get(product=product).quantity

    def assertRechazadoSinCrearNada(self, response, errores=None):
        self.assertEqual(response.status_code, 400, response.data)
        if errores is None:
            errores = [mensaje('Sin precio')]
        self.assertEqual(response.data, {'errors': errores})
        self.assertFalse(CartOrder.objects.exists())
        self.assertFalse(CartOrderItem.objects.exists())
        self.assertEqual(self._stock(self.con_precio), 10)
        self.assertEqual(self._stock(self.sin_precio), 10)

    # ── Catálogo, detalle y categorías ─────────────────────────────────────

    def test_catalogo_oculta_precio_cero(self):
        response = self.client.get(f'{BASE}/products/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(
            [(p['id'], p['price']) for p in response.data['results']],
            [(self.con_precio.id, '100.00')],
        )

    def test_catalogo_oculta_precio_cero_con_variantes(self):
        ProductVariant.objects.create(
            product=self.sin_precio, talla='M', stock_extra=5,
        )

        response = self.client.get(f'{BASE}/products/', {'search': 'precio'})

        self.assertEqual(
            [p['id'] for p in response.data['results']], [self.con_precio.id],
        )

    def test_detalle(self):
        oculto = self.client.get(f'{BASE}/products/{self.sin_precio.id}/')
        visible = self.client.get(f'{BASE}/products/{self.con_precio.id}/')

        self.assertEqual(oculto.status_code, 404)
        self.assertEqual(visible.status_code, 200)
        self.assertEqual(visible.data['price'], '100.00')

    def test_categorias_no_incluyen_productos_sin_precio(self):
        self._producto('Otro sin precio', '0', self.category)

        response = self.client.get(f'{BASE}/categories/')

        self.assertEqual(response.status_code, 200)
        categorias = response.data
        if isinstance(categorias, dict):
            categorias = categorias['results']
        self.assertEqual(
            [(c['id'], c['product_count']) for c in categorias],
            [(self.category.id, 1)],
        )

    def test_contador_de_categoria_excluye_productos_fuera_de_web(self):
        fuera_de_web = self._producto('Solo POS', '80.00', self.category)
        fuera_de_web.is_active_web = False
        fuera_de_web.save(update_fields=['is_active_web'])

        categorias = self.client.get(f'{BASE}/categories/').data
        if isinstance(categorias, dict):
            categorias = categorias['results']
        catalogo = self.client.get(
            f'{BASE}/products/', {'category': self.category.id},
        )

        self.assertEqual(categorias[0]['product_count'], 1)
        self.assertEqual(catalogo.data['count'], 1)

    def test_vuelve_a_mostrarse_al_tener_precio(self):
        self.sin_precio.price = Decimal('50.00')
        self.sin_precio.save(update_fields=['price'])

        response = self.client.get(f'{BASE}/products/{self.sin_precio.id}/')

        self.assertEqual(response.status_code, 200)

    # ── Checkout ───────────────────────────────────────────────────────────

    def test_checkout_linea_con_precio_cero(self):
        self.assertRechazadoSinCrearNada(self._checkout((self.sin_precio, 1)))

    def test_checkout_mixto_se_rechaza_completo(self):
        response = self._checkout((self.con_precio, 1), (self.sin_precio, 1))

        self.assertRechazadoSinCrearNada(response)

    def test_checkout_un_mensaje_por_producto_sin_precio(self):
        otro = self._producto('Bikini coral', '0', self.category_cero)

        response = self._checkout(
            (self.sin_precio, 1), (self.con_precio, 1), (otro, 1),
            (self.sin_precio, 2),
        )

        self.assertRechazadoSinCrearNada(
            response, [mensaje('Sin precio'), mensaje('Bikini coral')],
        )
        self.assertEqual(self._stock(otro), 10)

    def test_checkout_rechaza_linea_que_el_calculo_deje_en_cero(self):
        """Segunda barrera: aunque el cálculo de promociones devolviera 0."""
        linea = {
            'precio_base': Decimal('100'), 'precio_final': Decimal('0'),
            'descuento': Decimal('100'), 'promocion': None,
        }
        resultado = {
            'usa_cupon': False, 'lineas': [linea], 'subtotal': Decimal('100'),
            'descuento_cupon': Decimal('0'), 'total': Decimal('50'),
        }
        with patch('website_builder.views.mejor_descuento_pedido', return_value=resultado):
            response = self._checkout((self.con_precio, 1))

        self.assertRechazadoSinCrearNada(response, [mensaje('Con precio')])

    def test_checkout_total_cero_por_cupon(self):
        cupon = Cupon.objects.create(
            vendor=self.vendor, codigo='GRATIS', tipo='porcentaje',
            valor=Decimal('100'), activo=True, aplica_live=True,
        )

        response = self._checkout((self.con_precio, 1), cupon_codigo='GRATIS')

        self.assertRechazadoSinCrearNada(response, [MENSAJE_TOTAL])
        cupon.refresh_from_db()
        self.assertEqual(cupon.usos_actuales, 0)

    def test_checkout_con_precio_sigue_igual(self):
        response = self._checkout((self.con_precio, 2))

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['total_amount'], '200.00')
        self.assertEqual(response.data['items'][0]['unit_price'], '100.00')
        self.assertEqual(CartOrder.objects.count(), 1)
        self.assertEqual(self._stock(self.con_precio), 8)

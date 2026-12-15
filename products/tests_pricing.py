"""
Tests de products/pricing.py (Fase 2B, objetivo 2B-A): cálculo único de precio
vigente con promociones de precio (products.DescuentoPrecio).
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from payments.models import Cupon
from products.models import Category, DescuentoPrecio, Product, ProductVariant
from products.pricing import mejor_descuento_pedido, precio_vigente, precios_vigentes_bulk
from vendors.models import Vendor

User = get_user_model()


def _make_vendor():
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(email=f'pr_{uid}@test.com', password='testpass123')
    return Vendor.objects.create(
        user=user, nombre_tienda=f'Tienda {uid}', promociones_web_habilitadas=True,
    )


def _make_product(vendor, price='100.00', category=None):
    uid = uuid.uuid4().hex[:8]
    return Product.objects.create(
        vendor=vendor, name=f'Producto {uid}', price=Decimal(price),
        sku=f'SKU-{uid}', stock=10, category=category,
    )


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PrecioVigentePorcentajeMontoTestCase(TestCase):
    def setUp(self):
        self.vendor = _make_vendor()
        self.product = _make_product(self.vendor, '100.00')

    def test_porcentaje(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10% off', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['descuento'], Decimal('10.00'))
        self.assertEqual(r['precio_final'], Decimal('90.00'))
        self.assertEqual(r['porcentaje_efectivo'], Decimal('10.00'))
        self.assertEqual(r['promocion'].id, promo.id)

    def test_monto_fijo(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Bs 15 off', tipo='monto', valor=Decimal('15'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['descuento'], Decimal('15.00'))
        self.assertEqual(r['precio_final'], Decimal('85.00'))

    def test_monto_mayor_que_precio_se_ignora(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Bs 500 off', tipo='monto', valor=Decimal('500'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('100.00'))
        self.assertIsNone(r['promocion'])

    def test_sin_promociones_precio_final_es_precio_base(self):
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['descuento'], Decimal('0.00'))
        self.assertEqual(r['precio_final'], Decimal('100.00'))
        self.assertIsNone(r['promocion'])

    def test_redondeo_half_up_2_decimales(self):
        producto = _make_product(self.vendor, '99.99')
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='33%', tipo='porcentaje', valor=Decimal('33'),
            aplica_web=True,
        )
        promo.productos.add(producto)
        r = precio_vigente(producto, 'web')
        # 99.99 * 0.33 = 32.9967 -> 33.00 (ROUND_HALF_UP)
        self.assertEqual(r['descuento'], Decimal('33.00'))
        self.assertEqual(r['precio_final'], Decimal('66.99'))


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PrecioVigenteProductoVsCategoriaTestCase(TestCase):
    def setUp(self):
        self.vendor = _make_vendor()
        self.categoria = Category.objects.create(
            vendor=self.vendor, name='Bikinis', slug='bikinis',
        )
        self.subcategoria = Category.objects.create(
            vendor=self.vendor, name='Bikinis dos piezas', slug='bikinis-2p',
            parent=self.categoria,
        )
        self.product = _make_product(self.vendor, '100.00', category=self.categoria)
        self.product_sub = _make_product(self.vendor, '100.00', category=self.subcategoria)

    def test_promocion_por_categoria_aplica_a_sus_productos(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Categoria 10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.categorias.add(self.categoria)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('90.00'))

    def test_promocion_por_categoria_incluye_subcategoria(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Categoria 10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.categorias.add(self.categoria)
        r = precio_vigente(self.product_sub, 'web')
        self.assertEqual(r['precio_final'], Decimal('90.00'))

    def test_producto_vs_categoria_gana_el_mayor_descuento(self):
        promo_categoria = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Categoria 10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo_categoria.categorias.add(self.categoria)
        promo_producto = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Producto 15%', tipo='porcentaje', valor=Decimal('15'),
            aplica_web=True,
        )
        promo_producto.productos.add(self.product)

        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('85.00'))
        self.assertEqual(r['promocion'].id, promo_producto.id)


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PrecioVigenteVigenciaYCanalTestCase(TestCase):
    def setUp(self):
        self.vendor = _make_vendor()
        self.product = _make_product(self.vendor, '100.00')

    def test_promocion_inactiva_no_aplica(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Inactiva', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True, activa=False,
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('100.00'))

    def test_promocion_fuera_de_fechas_no_aplica(self):
        hoy = timezone.localdate()
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Futura', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True, fecha_inicio=hoy.replace(year=hoy.year + 1),
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('100.00'))

    def test_promocion_dentro_de_fechas_aplica(self):
        hoy = timezone.localdate()
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Vigente', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
            fecha_inicio=hoy.replace(year=hoy.year - 1),
            fecha_fin=hoy.replace(year=hoy.year + 1),
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('90.00'))

    def test_canal_no_habilitado_no_aplica(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Solo POS', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=False, aplica_pos=True,
        )
        promo.productos.add(self.product)
        r_web = precio_vigente(self.product, 'web')
        r_pos = precio_vigente(self.product, 'pos')
        self.assertEqual(r_web['precio_final'], Decimal('100.00'))
        self.assertEqual(r_pos['precio_final'], Decimal('90.00'))

    def test_promocion_de_otro_vendor_nunca_aplica(self):
        otro_vendor = _make_vendor()
        promo = DescuentoPrecio.objects.create(
            vendor=otro_vendor, nombre='Otro vendor', tipo='porcentaje', valor=Decimal('50'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        r = precio_vigente(self.product, 'web')
        self.assertEqual(r['precio_final'], Decimal('100.00'))
        self.assertIsNone(r['promocion'])


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PrecioVigenteVarianteTestCase(TestCase):
    def test_variante_con_precio_propio_usa_ese_precio(self):
        vendor = _make_vendor()
        product = _make_product(vendor, '100.00')
        variante = ProductVariant.objects.create(product=product, talla='M', color='Rojo')
        # El modelo actual no tiene precio por variante: simula el caso futuro.
        variante.price = Decimal('80.00')
        promo = DescuentoPrecio.objects.create(
            vendor=vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'), aplica_web=True,
        )
        promo.productos.add(product)
        r = precio_vigente(product, 'web', variante=variante)
        self.assertEqual(r['precio_base'], Decimal('80.00'))
        self.assertEqual(r['precio_final'], Decimal('72.00'))

    def test_variante_sin_precio_propio_usa_precio_del_producto(self):
        vendor = _make_vendor()
        product = _make_product(vendor, '100.00')
        variante = ProductVariant.objects.create(product=product, talla='M', color='Rojo')
        r = precio_vigente(product, 'web', variante=variante)
        self.assertEqual(r['precio_base'], Decimal('100.00'))


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class PreciosVigentesBulkTestCase(TestCase):
    def test_bulk_coincide_con_individual_sin_n_mas_1(self):
        vendor = _make_vendor()
        p1 = _make_product(vendor, '100.00')
        p2 = _make_product(vendor, '50.00')
        promo = DescuentoPrecio.objects.create(
            vendor=vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'), aplica_web=True,
        )
        promo.productos.add(p1)

        individual_p1 = precio_vigente(p1, 'web')
        individual_p2 = precio_vigente(p2, 'web')
        bulk = precios_vigentes_bulk([p1, p2], 'web')

        self.assertEqual(bulk[p1.id]['precio_final'], individual_p1['precio_final'])
        self.assertEqual(bulk[p2.id]['precio_final'], individual_p2['precio_final'])


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class MejorDescuentoPedidoTestCase(TestCase):
    """N5: promoción y cupón no se combinan; gana el que deje menor total."""

    def setUp(self):
        self.vendor = _make_vendor()
        self.product = _make_product(self.vendor, '100.00')

    def _cupon(self, tipo, valor):
        return Cupon.objects.create(
            vendor=self.vendor, codigo=f'CUP{uuid.uuid4().hex[:6]}', tipo=tipo, valor=Decimal(valor),
        )

    def test_promocion_mayor_que_cupon_gana_la_promocion(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='20%', tipo='porcentaje', valor=Decimal('20'), aplica_web=True,
        )
        promo.productos.add(self.product)
        cupon = self._cupon('porcentaje', '5')

        resultado = mejor_descuento_pedido(
            [{'producto': self.product, 'variante': None, 'cantidad': 1}], cupon, 'web',
        )
        self.assertFalse(resultado['usa_cupon'])
        self.assertEqual(resultado['total'], Decimal('80.00'))

    def test_cupon_mayor_que_promocion_gana_el_cupon(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='5%', tipo='porcentaje', valor=Decimal('5'), aplica_web=True,
        )
        promo.productos.add(self.product)
        cupon = self._cupon('porcentaje', '20')

        resultado = mejor_descuento_pedido(
            [{'producto': self.product, 'variante': None, 'cantidad': 1}], cupon, 'web',
        )
        self.assertTrue(resultado['usa_cupon'])
        self.assertEqual(resultado['total'], Decimal('80.00'))
        self.assertEqual(resultado['lineas'][0]['promocion'], None)

    def test_sin_cupon_se_usan_las_promociones(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'), aplica_web=True,
        )
        promo.productos.add(self.product)
        resultado = mejor_descuento_pedido(
            [{'producto': self.product, 'variante': None, 'cantidad': 2}], None, 'web',
        )
        self.assertFalse(resultado['usa_cupon'])
        self.assertEqual(resultado['total'], Decimal('180.00'))

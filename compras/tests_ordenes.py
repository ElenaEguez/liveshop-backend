"""Tests de creación de órdenes de compra."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from compras.models import OrdenCompra, Proveedor
from products.models import Product, ProductVariant
from vendors.models import Almacen, Sucursal, Vendor


class OrdenCompraBase(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            email='oc-create@test.com',
            password='test-pass-123',
        )
        self.user = user
        self.vendor_a = Vendor.objects.create(
            user=user,
            nombre_tienda='Tienda A',
            slug='tienda-a',
        )
        other = get_user_model().objects.create_user(
            email='other-vendor@test.com',
            password='test-pass-123',
        )
        self.vendor_b = Vendor.objects.create(
            user=other,
            nombre_tienda='Tienda B',
            slug='tienda-b',
        )
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor_a,
            nombre='Central',
            activa=True,
        )
        self.almacen = Almacen.objects.create(
            sucursal=self.sucursal,
            nombre='GAIA',
            activo=True,
        )
        self.proveedor = Proveedor.objects.create(
            vendor=self.vendor_a,
            nombre='ARGENTINA',
        )
        self.product = Product.objects.create(
            vendor=self.vendor_a,
            name='Producto test',
            price=100,
            is_active=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=user)
        self.url = '/api/v1/compras/ordenes/'


class OrdenCompraCreateTests(OrdenCompraBase):
    def _payload(self):
        return {
            'proveedor': self.proveedor.id,
            'fecha': date.today().isoformat(),
            'factura_compra': '001',
            'almacen': self.almacen.id,
            'estado': 'pendiente',
            'descuento': 0,
            'notas': '',
            'items': [{
                'producto': self.product.id,
                'almacen': self.almacen.id,
                'cantidad': 1,
                'costo_mercaderia': '218.00',
                'flete_unitario': '0',
                'porcentaje_ganancia': 50,
                'precio_unitario': '218.00',
                'precio_venta_es_manual': False,
                'precio_venta_sugerido': '327.00',
            }],
        }

    def test_create_orden_pendiente(self):
        res = self.client.post(self.url, self._payload(), format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(OrdenCompra.objects.filter(vendor=self.vendor_a).count(), 1)

    def test_numero_unico_por_vendor_aunque_otro_vendor_tenga_mismo(self):
        OrdenCompra.objects.create(
            vendor=self.vendor_b,
            numero='000006',
            fecha=date.today(),
            estado='borrador',
        )
        OrdenCompra.objects.create(
            vendor=self.vendor_a,
            numero='000005',
            fecha=date.today(),
            estado='borrador',
        )
        res = self.client.post(self.url, self._payload(), format='json')
        self.assertEqual(res.status_code, 201, res.content)
        orden = OrdenCompra.objects.filter(vendor=self.vendor_a).latest('id')
        self.assertEqual(orden.numero, '000006')


class OrdenCompraFiltrosTests(OrdenCompraBase):
    def setUp(self):
        super().setUp()
        self.product.internal_code = 'COD-77'
        self.product.save()
        otro = Product.objects.create(vendor=self.vendor_a, name='Falda', price=50)
        self.ids = {}
        for dia, productos in ((10, [self.product, self.product]), (16, [otro]), (19, [otro])):
            orden = OrdenCompra.objects.create(
                vendor=self.vendor_a, fecha=date(2026, 12, dia), estado='pendiente',
            )
            for p in productos:
                orden.items.create(producto=p, cantidad=1, precio_unitario=10)
            self.ids[dia] = orden.id

    def _dias(self, **params):
        res = self.client.get(self.url, params)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['count'], len(res.data['results']))
        return [int(o['fecha'][-2:]) for o in res.data['results']]

    def test_filtro_fechas_incluye_bordes(self):
        self.assertEqual(self._dias(fecha_desde='2026-12-16', fecha_hasta='2026-12-19'), [19, 16])
        self.assertEqual(self._dias(fecha_desde='2026-12-16', fecha_hasta='2026-12-16'), [16])

    def test_filtro_producto_sin_duplicar_orden(self):
        self.assertEqual(self._dias(producto='producto TEST'), [10])
        self.assertEqual(self._dias(producto='cod-77'), [10])

    def test_filtros_combinados(self):
        self.assertEqual(self._dias(producto='falda', fecha_hasta='2026-12-16'), [16])

    def test_fecha_invalida(self):
        for valor in ('ayer', '2026-02-31'):
            res = self.client.get(self.url, {'fecha_desde': valor})
            self.assertEqual(res.status_code, 400)


class OrdenCompraErroresPorLineaTests(OrdenCompraBase):
    def test_indica_todas_las_lineas_y_no_guarda(self):
        vestido = Product.objects.create(
            vendor=self.vendor_a, name='VESTIDO', price=10, internal_code='V-9',
        )
        v = ProductVariant.objects.create(product=vestido, talla='M', color='Rojo')
        base = {'producto': vestido.id, 'cantidad': 9, 'precio_unitario': '5'}
        payload = {
            'fecha': '2026-12-16', 'almacen': self.almacen.id, 'estado': 'pendiente',
            'items': [
                {'producto': self.product.id, 'cantidad': 1, 'precio_unitario': '5'},
                {**base, 'distribuciones': []},
                {**base, 'distribuciones': [{'variante': v.id, 'cantidad': 9}]},
                {**base, 'distribuciones': [{'variante': v.id, 'cantidad': 4}]},
            ],
        }
        res = self.client.post(self.url, payload, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual([e['linea'] for e in res.data['errores_lineas']], [2, 4])
        self.assertIn('Línea 2: "VESTIDO" (cód. V-9)', res.data['error'])
        self.assertFalse(OrdenCompra.objects.exists())

        payload['items'] = [payload['items'][0], payload['items'][2]]
        res = self.client.post(self.url, payload, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        res = self.client.put(
            f"{self.url}{res.data['id']}/",
            {**payload, 'items': [{**base, 'distribuciones': []}]}, format='json',
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['errores_lineas'][0]['linea'], 1)

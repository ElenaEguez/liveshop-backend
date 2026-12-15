"""Regresión del flujo de un vendor con precio_editable=False (caso Gaia).

El alta sin precio, la edición de un activo con precio 0 y el rechazo para
precio_editable=True están en tests_precio_cero.py. Aquí se cubre lo que falta:
guardar con precio 0 explícito y recibir una compra que asigna Product.price.
"""
from datetime import date
from decimal import Decimal

from compras.models import OrdenCompra, OrdenCompraItem, Proveedor
from products.models import Inventory, Product
from products.tests_precio_cero import URL, _PrecioCeroBase
from vendors.models import Almacen, Sucursal

URL_ORDENES = '/api/v1/compras/ordenes/'


class FlujoGaiaTests(_PrecioCeroBase):
    precio_editable = False

    def setUp(self):
        super().setUp()
        sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', activa=True,
        )
        self.almacen = Almacen.objects.create(
            sucursal=sucursal, nombre='Principal', activo=True,
        )
        self.proveedor = Proveedor.objects.create(
            vendor=self.vendor, nombre='Proveedor',
        )

    def test_alta_edicion_y_recepcion_de_compra_asigna_precio(self):
        alta = self.client.post(URL, self._form(), format='multipart')
        self.assertEqual(alta.status_code, 201, alta.data)
        product = Product.objects.get(pk=alta.data['id'])

        edicion = self.client.put(
            f'{URL}{product.id}/',
            self._form(name='Editado', price='0'),
            format='multipart',
        )
        self.assertEqual(edicion.status_code, 200, edicion.data)

        orden = self.client.post(URL_ORDENES, {
            'proveedor': self.proveedor.id,
            'fecha': date.today().isoformat(),
            'almacen': self.almacen.id,
            'estado': 'pendiente',
            'descuento': 0,
            'items': [{
                'producto': product.id,
                'almacen': self.almacen.id,
                'cantidad': 2,
                'costo_mercaderia': '100.00',
                'flete_unitario': '0',
                'porcentaje_ganancia': 50,
                'precio_unitario': '100.00',
                'precio_venta_es_manual': False,
                'precio_venta_sugerido': '150.00',
            }],
        }, format='json')
        self.assertEqual(orden.status_code, 201, orden.content)

        recepcion = self.client.post(f"{URL_ORDENES}{orden.data['id']}/confirmar/")
        self.assertEqual(recepcion.status_code, 200, recepcion.content)

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal('150.00'))
        self.assertCanales(product, True)


class ActualizarPreciosTests(FlujoGaiaTests):
    """Corregir el precio de una compra recibida debe llegar a Product.price."""

    # No repetir aquí la prueba heredada.
    test_alta_edicion_y_recepcion_de_compra_asigna_precio = None

    def setUp(self):
        super().setUp()
        self.producto = Product.objects.create(
            vendor=self.vendor, name='Corset', price=Decimal('0'),
        )
        self.lote = Inventory.objects.create(
            product=self.producto, almacen=self.almacen, quantity=5,
        )

    def _item(self, precio, orden=None):
        orden = orden or OrdenCompra.objects.create(
            vendor=self.vendor, almacen=self.almacen, proveedor=self.proveedor,
            fecha=date.today(), estado='recibida',
        )
        return OrdenCompraItem.objects.create(
            orden=orden, producto=self.producto, almacen=self.almacen,
            cantidad=5, precio_unitario=Decimal('0'),
            precio_venta_sugerido=Decimal(precio), precio_venta_es_manual=True,
        )

    def _corregir(self, item, precio):
        response = self.client.patch(
            f'{URL_ORDENES}{item.orden_id}/actualizar-precios/',
            {'items': [{'id': item.id, 'precio_venta_sugerido': precio}]},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.producto.refresh_from_db()
        return response

    def _precio_producto(self, precio):
        Product.objects.filter(pk=self.producto.pk).update(price=Decimal(precio))

    def test_producto_en_cero_recibe_el_precio(self):
        self._corregir(self._item('0'), '490.00')

        self.assertEqual(self.producto.price, Decimal('490.00'))
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.precio_venta, Decimal('490.00'))

    def test_ultima_compra_actualiza_el_precio(self):
        self._item('100.00')
        ultima = self._item('150.00')
        self._precio_producto('150.00')

        self._corregir(ultima, '180.00')

        self.assertEqual(self.producto.price, Decimal('180.00'))

    def test_compra_antigua_tambien_fija_el_precio_vigente(self):
        # Precio único: vale el último cambio explícito, aunque la orden sea antigua.
        antigua = self._item('100.00')
        self._item('150.00')
        self._precio_producto('150.00')

        self._corregir(antigua, '120.00')

        self.assertEqual(self.producto.price, Decimal('120.00'))

    def test_linea_repetida_vale_el_ultimo_cambio_explicito(self):
        primera = self._item('100.00')
        self._item('150.00', orden=primera.orden)
        self._precio_producto('150.00')

        self._corregir(primera, '120.00')

        self.assertEqual(self.producto.price, Decimal('120.00'))

    def test_lote_agotado_tambien_actualiza_el_producto(self):
        item = self._item('0')
        Inventory.objects.filter(pk=self.lote.pk).update(quantity=0)

        self._corregir(item, '490.00')

        self.assertEqual(self.producto.price, Decimal('490.00'))

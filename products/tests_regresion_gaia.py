"""Regresión del flujo de un vendor con precio_editable=False (caso Gaia).

El alta sin precio, la edición de un activo con precio 0 y el rechazo para
precio_editable=True están en tests_precio_cero.py. Aquí se cubre lo que falta:
guardar con precio 0 explícito y recibir una compra que asigna Product.price.
"""
from datetime import date
from decimal import Decimal

from compras.models import Proveedor
from products.models import Product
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

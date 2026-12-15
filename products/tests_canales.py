"""Base de tests: compra por API y precio que muestra o cobra cada canal."""
from datetime import date
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from compras.models import Proveedor
from django.contrib.auth import get_user_model
from livestreams.models import LiveSession
from payments.models import MetodoPago, VentaPOSItem
from products.models import Category, Inventory, Product
from vendors.models import Almacen, Caja, Sucursal, TurnoCaja, Vendor

URL_ORDENES = '/api/v1/compras/ordenes/'


class CanalesBase(APITestCase):
    precio_editable = True

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email='canales@test.com', password='x',
        )
        self.vendor = Vendor.objects.create(
            user=self.user, nombre_tienda='Tienda canales',
            precio_editable=self.precio_editable,
        )
        self.vendor.slug = 'tienda-canales'
        self.vendor.save(update_fields=['slug'])
        self.category = Category.objects.create(
            vendor=self.vendor, name='General', slug='general',
        )
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', activa=True,
        )
        self.almacen = Almacen.objects.create(
            sucursal=self.sucursal, nombre='Principal', activo=True,
        )
        self.proveedor = Proveedor.objects.create(
            vendor=self.vendor, nombre='Proveedor',
        )
        self.caja = Caja.objects.create(sucursal=self.sucursal, nombre='Caja 1')
        self.turno = TurnoCaja.objects.create(
            caja=self.caja, usuario=self.user, status='abierto',
            monto_apertura=Decimal('0'),
        )
        self.efectivo = MetodoPago.objects.create(
            vendor=self.vendor, nombre='Efectivo', tipo='efectivo',
        )
        self.live = LiveSession.objects.create(
            vendor=self.vendor, title='Live', platform='tiktok',
            status='live', scheduled_at=timezone.now(),
        )
        self.client.force_authenticate(self.user)

    def crear_producto(self, precio='0', **extra):
        return Product.objects.create(
            vendor=self.vendor, category=self.category, name='Prenda',
            price=Decimal(precio), internal_code='COD-1', stock=0,
            is_active=True, is_active_pos=True, is_active_web=True,
            is_active_live=True, **extra,
        )

    # ── Compras ────────────────────────────────────────────────────────────

    def recibir_compra(self, product, precio_venta, cantidad=5):
        orden = self.client.post(URL_ORDENES, {
            'proveedor': self.proveedor.id,
            'fecha': date.today().isoformat(),
            'almacen': self.almacen.id,
            'estado': 'pendiente',
            'descuento': 0,
            'items': [{
                'producto': product.id,
                'almacen': self.almacen.id,
                'cantidad': cantidad,
                'costo_mercaderia': '100.00',
                'flete_unitario': '0',
                'porcentaje_ganancia': 0,
                'precio_unitario': '100.00',
                'precio_venta_es_manual': True,
                'precio_venta_sugerido': precio_venta,
            }],
        }, format='json')
        self.assertEqual(orden.status_code, 201, orden.content)
        recibida = self.client.post(f"{URL_ORDENES}{orden.data['id']}/confirmar/")
        self.assertEqual(recibida.status_code, 200, recibida.content)
        return orden.data['id']

    def actualizar_precios(self, orden_id, precio):
        item_id = self.client.get(f'{URL_ORDENES}{orden_id}/').data['items'][0]['id']
        response = self.client.patch(
            f'{URL_ORDENES}{orden_id}/actualizar-precios/',
            {'items': [{'id': item_id, 'precio_venta_sugerido': precio}]},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response

    # ── Canales ────────────────────────────────────────────────────────────

    def precios_por_canal(self, product):
        """Lo que muestra cada canal y lo que cobra el POS sin precio enviado."""
        scan = self.client.get(
            '/api/v1/pos/scan/',
            {'code': product.internal_code, 'sucursal_id': self.sucursal.id},
        )
        self.assertEqual(scan.status_code, 200, scan.content)
        pos = scan.data['product']

        venta = self.client.post('/api/v1/pos/ventas/', {
            'sucursal_id': self.sucursal.id,
            'caja_id': self.caja.id,
            'turno_id': self.turno.id,
            'metodo_pago_id': self.efectivo.id,
            'items': [{'product_id': product.id, 'cantidad': 1}],
        }, format='json')
        self.assertEqual(venta.status_code, 201, venta.content)
        cobrado = VentaPOSItem.objects.get(venta_id=venta.data['id']).precio_unitario

        web = self.client.get(
            f'/api/public/{self.vendor.slug}/products/{product.id}/',
        )
        self.assertEqual(web.status_code, 200, web.content)

        live = self.client.get(f'/api/v1/livestreams/public/{self.live.slug}/')
        self.assertEqual(live.status_code, 200, live.content)
        en_live = next(p for p in live.data['products'] if p['id'] == product.id)

        return {
            'pos_pantalla': Decimal(str(pos['precio'])),
            'pos_precio_base': Decimal(str(pos['price'])),
            'pos_cobrado': cobrado,
            'web': Decimal(str(web.data['price'])),
            'web_final': Decimal(str(web.data['precio_final'])),
            'live': Decimal(str(en_live['price'])),
        }

    def assertMismoPrecioEnTodosLosCanales(self, product, esperado):
        precios = self.precios_por_canal(product)
        self.assertEqual(
            precios, {canal: Decimal(esperado) for canal in precios},
        )
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal(esperado))
        for lote in Inventory.objects.filter(product=product, is_active=True):
            self.assertIn(lote.precio_venta, (None, Decimal(esperado)))

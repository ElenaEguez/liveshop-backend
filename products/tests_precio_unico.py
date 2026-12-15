"""Precio de venta único por producto en POS, Live y web."""
from decimal import Decimal

from django.contrib import admin
from django.test import RequestFactory

from products.models import Inventory, Product
from products.tests_canales import CanalesBase
from vendors.models import Almacen


class CasosEncontradosTests(CanalesBase):
    """Los dos desajustes reproducidos en la auditoría."""

    def test_recibir_a_180_despues_de_actualizar_a_200(self):
        product = self.crear_producto()
        primera = self.recibir_compra(product, '150.00')
        self.actualizar_precios(primera, '200.00')
        self.assertMismoPrecioEnTodosLosCanales(product, '200.00')

        self.recibir_compra(product, '180.00')

        self.assertMismoPrecioEnTodosLosCanales(product, '180.00')

    def test_editar_orden_vieja_a_120_con_producto_en_190(self):
        product = self.crear_producto()
        vieja = self.recibir_compra(product, '150.00')
        self.recibir_compra(product, '190.00')

        self.actualizar_precios(vieja, '120.00')

        # Un solo precio: el último cambio explícito vale en todos los canales.
        self.assertMismoPrecioEnTodosLosCanales(product, '120.00')


class CaminosDeEscrituraTests(CanalesBase):
    def _producto_con_lote(self, precio='100.00', lote='999.00'):
        product = self.crear_producto(precio)
        Inventory.objects.create(
            product=product, almacen=self.almacen, quantity=5,
            precio_venta=Decimal(lote),
        )
        return product

    def _editar(self, product, **datos):
        data = {
            'name': product.name, 'category': self.category.id,
            'sell_by': '["unidad"]', 'variants': '[]',
            'is_active': 'true', 'is_active_live': 'true',
            'is_active_pos': 'true', 'is_active_web': 'true',
        }
        data.update(datos)
        response = self.client.put(
            f'/api/v1/products/{product.id}/', data, format='multipart',
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_lote_desajustado_no_cambia_lo_que_cobra_el_pos(self):
        product = self._producto_con_lote()

        precios = self.precios_por_canal(product)

        self.assertEqual(set(precios.values()), {Decimal('100.00')})

    def test_formulario_al_cambiar_precio_sincroniza_los_lotes(self):
        product = self._producto_con_lote()

        self._editar(product, price='130.00')

        self.assertMismoPrecioEnTodosLosCanales(product, '130.00')

    def test_formulario_sin_cambiar_precio_no_pisa_el_lote(self):
        """Conserva el dato para revisarlo con alinear_precios."""
        product = self._producto_con_lote()

        self._editar(product, price='100.00', name='Otro nombre')

        lote = Inventory.objects.get(product=product)
        self.assertEqual(lote.precio_venta, Decimal('999.00'))

    def test_sincroniza_lotes_activos_de_todos_los_almacenes(self):
        product = self._producto_con_lote()
        otro = Almacen.objects.create(sucursal=self.sucursal, nombre='B', activo=True)
        activo = Inventory.objects.create(
            product=product, almacen=otro, quantity=0, precio_venta=Decimal('7'),
        )
        orden = self.recibir_compra(product, '150.00')
        inactivo = Inventory.objects.create(
            product=product, almacen=None, quantity=0, is_active=False,
            precio_venta=Decimal('8'),
        )

        self.actualizar_precios(orden, '160.00')

        activo.refresh_from_db()
        inactivo.refresh_from_db()
        self.assertEqual(activo.precio_venta, Decimal('160.00'))
        self.assertEqual(inactivo.precio_venta, Decimal('8'))

    def test_actualizar_precios_sin_stock_tambien_cambia_el_producto(self):
        product = self.crear_producto()
        orden = self.recibir_compra(product, '150.00')
        Inventory.objects.filter(product=product).update(quantity=0)

        response = self.actualizar_precios(orden, '170.00')

        self.assertEqual(response.data['errores'], [])
        self.assertEqual(response.data['actualizados'][0]['stock_restante'], 0)
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal('170.00'))

    def test_recepcion_sin_precio_sugerido_no_toca_el_precio(self):
        product = self._producto_con_lote('100.00', '100.00')

        self.recibir_compra(product, '0')

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal('100.00'))

    def test_api_de_inventario_no_permite_fijar_precio_de_lote(self):
        product = self._producto_con_lote('100.00', '100.00')
        lote = Inventory.objects.get(product=product)

        response = self.client.patch(
            f'/api/v1/products/inventories/{lote.id}/',
            {'precio_venta': '5.00'}, format='json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        lote.refresh_from_db()
        self.assertEqual(lote.precio_venta, Decimal('100.00'))

    def test_admin_de_django_sincroniza_al_cambiar_precio(self):
        product = self._producto_con_lote()
        modelo_admin = admin.site._registry[Product]
        product.price = Decimal('140.00')

        class Formulario:
            changed_data = ['price']

        modelo_admin.save_model(
            RequestFactory().post('/'), product, Formulario(), change=True,
        )

        self.assertEqual(
            Inventory.objects.get(product=product).precio_venta, Decimal('140.00'),
        )
        self.assertIn('precio_venta', admin.site._registry[Inventory].readonly_fields)

    def test_precio_cero_no_deja_ceros_en_los_lotes(self):
        from products.price_service import fijar_precio_venta
        product = self._producto_con_lote()

        fijar_precio_venta(product, Decimal('0'))

        self.assertIsNone(Inventory.objects.get(product=product).precio_venta)

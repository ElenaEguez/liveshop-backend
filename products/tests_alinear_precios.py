"""Comando alinear_precios sobre datos con el desajuste que dejaba el código anterior."""
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from products.models import Inventory, Product
from products.tests_canales import CanalesBase
from vendors.models import Almacen


class AlinearPreciosTests(CanalesBase):
    def _comando(self, *args):
        salida = StringIO()
        call_command('alinear_precios', *args, stdout=salida)
        return salida.getvalue()

    def _desajustar_lote(self, product, precio, cuando):
        """Deja el lote como lo dejaba el código anterior (sin sincronizar)."""
        Inventory.objects.filter(product=product).update(
            precio_venta=Decimal(precio), updated_at=cuando,
        )

    def _precios(self, product):
        product.refresh_from_db()
        return product.price, [
            lote.precio_venta
            for lote in Inventory.objects.filter(product=product, is_active=True)
        ]

    def _recibido_a_180_con_lote_viejo_en_200(self):
        product = self.crear_producto()
        self.recibir_compra(product, '180.00')
        self._desajustar_lote(product, '200.00', timezone.now() - timedelta(days=2))
        return product

    def _lote_editado_despues_de_recibir(self):
        product = self.crear_producto()
        self.recibir_compra(product, '190.00')
        self._desajustar_lote(product, '120.00', timezone.now() + timedelta(hours=1))
        return product

    def test_simulacion_no_escribe_nada(self):
        product = self._recibido_a_180_con_lote_viejo_en_200()

        with CaptureQueriesContext(connection) as consultas:
            salida = self._comando()

        escrituras = [
            q['sql'] for q in consultas.captured_queries
            if q['sql'].lstrip().split()[0].upper() in ('UPDATE', 'INSERT', 'DELETE')
        ]
        self.assertEqual(escrituras, [])
        self.assertIn('SIMULACIÓN', salida)
        self.assertIn('180.00', salida)
        self.assertIn('200.00', salida)
        self.assertIn('recepción OC-', salida)
        self.assertEqual(
            self._precios(product), (Decimal('180.00'), [Decimal('200.00')]),
        )

    def test_recepcion_posterior_al_lote_gana_el_producto(self):
        product = self._recibido_a_180_con_lote_viejo_en_200()

        salida = self._comando('--apply')

        self.assertIn('gana el producto', salida)
        self.assertEqual(
            self._precios(product), (Decimal('180.00'), [Decimal('180.00')]),
        )

    def test_producto_sin_precio_toma_el_del_lote(self):
        product = self.crear_producto('0')
        Inventory.objects.create(
            product=product, almacen=self.almacen, quantity=3,
            precio_venta=Decimal('120.00'),
        )

        self._comando('--apply')

        self.assertEqual(
            self._precios(product), (Decimal('120.00'), [Decimal('120.00')]),
        )

    def test_lote_mas_nuevo_queda_para_revisar_y_apply_no_lo_toca(self):
        product = self._lote_editado_despues_de_recibir()

        salida = self._comando('--apply')

        self.assertIn('REVISAR', salida)
        self.assertIn('sugerencia: lote', salida)
        self.assertEqual(
            self._precios(product), (Decimal('190.00'), [Decimal('120.00')]),
        )

    def test_resolver_a_mano(self):
        for usar, esperado in (('lote', '120.00'), ('producto', '190.00')):
            with self.subTest(usar=usar):
                Product.objects.all().update(is_active=True)
                product = Product.objects.filter(internal_code='COD-1').first()
                if product is None:
                    product = self._lote_editado_despues_de_recibir()
                else:
                    Product.objects.filter(pk=product.pk).update(price=Decimal('190'))
                    self._desajustar_lote(
                        product, '120.00', timezone.now() + timedelta(hours=1),
                    )

                self._comando('--apply', '--producto', str(product.id), '--usar', usar)

                self.assertEqual(
                    self._precios(product),
                    (Decimal(esperado), [Decimal(esperado)]),
                )

    def test_precios_de_lote_distintos_en_un_producto_sin_precio(self):
        product = self.crear_producto('0')
        otro = Almacen.objects.create(sucursal=self.sucursal, nombre='B', activo=True)
        for almacen, precio in ((self.almacen, '100'), (otro, '110')):
            Inventory.objects.create(
                product=product, almacen=almacen, quantity=1,
                precio_venta=Decimal(precio),
            )

        salida = self._comando('--apply')

        self.assertIn('REVISAR', salida)
        self.assertEqual(self._precios(product)[0], Decimal('0'))

    def test_ignora_lotes_vacios_iguales_o_inactivos(self):
        product = self.crear_producto('50')
        for precio, activo in ((None, True), ('50', True), ('9', False)):
            Inventory.objects.create(
                product=product, almacen=None, quantity=0, is_active=activo,
                precio_venta=Decimal(precio) if precio else None,
            )

        self.assertIn('Productos con diferencias: 0', self._comando())

    def test_filtra_por_vendor(self):
        self._recibido_a_180_con_lote_viejo_en_200()

        salida = self._comando('--vendor', str(self.vendor.id + 999))

        self.assertIn('Productos con diferencias: 0', salida)

    def test_usar_exige_producto(self):
        with self.assertRaises(CommandError):
            self._comando('--apply', '--usar', 'lote')

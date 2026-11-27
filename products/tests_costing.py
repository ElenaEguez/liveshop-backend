"""
Tests de products/costing.py (Fase 2, objetivo 2A): Live y Web deben respetar
Vendor.inventory_method con la misma semántica de POS (D2), solo sobre almacenes
marcados "disponible_live_web" (D3), y producir el mismo costo ponderado que POS
cuando una venta cruza lotes.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from payments.models import VentaPOSItem
from products.costing import consumir_stock_venta, lotes_candidatos
from products.models import Inventory, Product
from products.stock_service import StockError
from vendors.models import Almacen, Caja, Sucursal, TurnoCaja, Vendor

User = get_user_model()


def _make_vendor(inventory_method='peps'):
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(email=f'v_{uid}@test.com', password='testpass123')
    return Vendor.objects.create(
        user=user, nombre_tienda=f'Tienda {uid}', inventory_method=inventory_method,
    )


class CosteoLiveWebMetodoTestCase(TestCase):
    """D2: 2 lotes (costo 10 viejo, 20 nuevo) -> PEPS usa el de 10, UEPS/otro el de 20."""

    def _setup_dos_lotes(self, inventory_method):
        self.vendor = _make_vendor(inventory_method)
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', es_principal=True,
        )
        self.almacen = Almacen.objects.create(sucursal=self.sucursal, nombre='Principal')
        self.product = Product.objects.create(
            vendor=self.vendor, name='Shampoo', price=Decimal('100'),
            sku=f'SKU-{uuid.uuid4().hex[:6]}', stock=20,
        )
        self.lote_viejo = Inventory.objects.create(
            product=self.product, almacen=self.almacen, quantity=5,
            purchase_cost=Decimal('10.00'), precio_venta=Decimal('90.00'), is_active=True,
        )
        Inventory.objects.filter(pk=self.lote_viejo.pk).update(
            created_at='2026-01-01T00:00:00Z',
        )
        self.lote_viejo.refresh_from_db()
        self.lote_nuevo = Inventory.objects.create(
            product=self.product, almacen=self.almacen, quantity=5,
            purchase_cost=Decimal('20.00'), precio_venta=Decimal('110.00'), is_active=True,
        )

    def test_peps_usa_lote_mas_antiguo_costo_10(self):
        self._setup_dos_lotes('peps')
        resultado = consumir_stock_venta(
            vendor=self.vendor, product=self.product, quantity=1, canal='live',
        )
        self.assertEqual(resultado['costo_unitario'], Decimal('10.0000'))

    def test_ueps_usa_lote_mas_nuevo_costo_20(self):
        self._setup_dos_lotes('ueps')
        resultado = consumir_stock_venta(
            vendor=self.vendor, product=self.product, quantity=1, canal='web',
        )
        self.assertEqual(resultado['costo_unitario'], Decimal('20.0000'))

    def test_promedio_cae_en_el_else_como_pos(self):
        self._setup_dos_lotes('promedio')
        resultado = consumir_stock_venta(
            vendor=self.vendor, product=self.product, quantity=1, canal='live',
        )
        self.assertEqual(resultado['costo_unitario'], Decimal('20.0000'))

    def test_venta_cruza_lotes_costo_ponderado(self):
        self._setup_dos_lotes('peps')
        # 5 unidades a 10 (viejo) + 3 a 20 (nuevo) = 50 + 60 = 110 / 8 = 13.75
        resultado = consumir_stock_venta(
            vendor=self.vendor, product=self.product, quantity=8, canal='live',
        )
        self.assertEqual(resultado['costo_total'], Decimal('110.00'))
        self.assertEqual(resultado['costo_unitario'], Decimal('13.7500'))
        self.lote_viejo.refresh_from_db()
        self.lote_nuevo.refresh_from_db()
        self.assertEqual(self.lote_viejo.quantity, 0)
        self.assertEqual(self.lote_nuevo.quantity, 2)


class AlmacenDisponibleLiveWebTestCase(TestCase):
    """D3: un almacén desmarcado nunca se usa; con todos marcados, candidatos == los de hoy."""

    def setUp(self):
        self.vendor = _make_vendor('peps')
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', es_principal=True,
        )
        self.almacen_ok = Almacen.objects.create(
            sucursal=self.sucursal, nombre='Disponible', disponible_live_web=True,
        )
        self.almacen_no = Almacen.objects.create(
            sucursal=self.sucursal, nombre='No disponible', disponible_live_web=False,
        )
        self.product = Product.objects.create(
            vendor=self.vendor, name='Crema', price=Decimal('50'),
            sku=f'SKU-{uuid.uuid4().hex[:6]}', stock=10,
        )
        self.lote_ok = Inventory.objects.create(
            product=self.product, almacen=self.almacen_ok, quantity=3,
            purchase_cost=Decimal('5'), is_active=True,
        )
        self.lote_no = Inventory.objects.create(
            product=self.product, almacen=self.almacen_no, quantity=3,
            purchase_cost=Decimal('5'), is_active=True,
        )

    def test_almacen_desmarcado_nunca_se_usa(self):
        candidatos = lotes_candidatos(self.vendor, self.product.id, 'live')
        ids = [l.id for l in candidatos]
        self.assertIn(self.lote_ok.id, ids)
        self.assertNotIn(self.lote_no.id, ids)

    def test_sin_stock_en_almacenes_disponibles_falla_aunque_haya_en_el_no_disponible(self):
        self.lote_ok.quantity = 0
        self.lote_ok.save(update_fields=['quantity'])
        with self.assertRaises(StockError):
            consumir_stock_venta(
                vendor=self.vendor, product=self.product, quantity=1, canal='live',
            )

    def test_con_todos_marcados_candidatos_son_los_de_hoy(self):
        self.almacen_no.disponible_live_web = True
        self.almacen_no.save(update_fields=['disponible_live_web'])
        candidatos_ids = {l.id for l in lotes_candidatos(self.vendor, self.product.id, 'live')}
        todos_ids = set(
            Inventory.objects.filter(
                product=self.product, is_active=True, quantity__gt=0,
            ).values_list('id', flat=True)
        )
        self.assertEqual(candidatos_ids, todos_ids)


class ModoSimpleSinAlmacenesTestCase(TestCase):
    """
    P4: vendor modo_simple (sin Almacen, Inventory.almacen_id NULL, como el vendor 4):
    D3 no debe romper la venta — cae a los lotes sin almacén asignado.
    """

    def setUp(self):
        self.vendor = _make_vendor('peps')
        self.product = Product.objects.create(
            vendor=self.vendor, name='Perfume', price=Decimal('80'),
            sku=f'SKU-{uuid.uuid4().hex[:6]}', stock=5,
        )
        self.lote = Inventory.objects.create(
            product=self.product, almacen=None, quantity=5,
            purchase_cost=Decimal('30'), is_active=True,
        )

    def test_venta_live_funciona_sin_almacenes(self):
        resultado = consumir_stock_venta(
            vendor=self.vendor, product=self.product, quantity=2, canal='live',
        )
        self.assertEqual(resultado['costo_unitario'], Decimal('30.0000'))
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantity, 3)


class EquivalenciaConPosTestCase(APITestCase):
    """
    POS no está aislado (vive en VentaPOSViewSet.create()): se crea una venta POS
    real (mismo patrón que payments/tests/test_pagos_mixtos.py) y se compara su
    costo_unitario contra products/costing.py para el mismo escenario de 2 lotes.
    """

    def setUp(self):
        uid = uuid.uuid4().hex[:8]
        self.user = User.objects.create_user(email=f'eq_{uid}@test.com', password='testpass123')
        self.vendor = Vendor.objects.create(
            user=self.user, nombre_tienda=f'Tienda Eq {uid}', inventory_method='ueps',
        )
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', es_principal=True,
        )
        self.almacen = Almacen.objects.create(sucursal=self.sucursal, nombre='Principal')
        self.caja = Caja.objects.create(sucursal=self.sucursal, nombre='Caja 1')
        self.turno = TurnoCaja.objects.create(
            caja=self.caja, usuario=self.user, status='abierto', monto_apertura=Decimal('0'),
        )
        self.client.force_authenticate(user=self.user)

    def _crear_producto_dos_lotes(self, sku_suffix):
        product = Product.objects.create(
            vendor=self.vendor, name=f'Producto {sku_suffix}', price=Decimal('200'),
            sku=f'SKU-EQ-{sku_suffix}', stock=10,
        )
        viejo = Inventory.objects.create(
            product=product, almacen=self.almacen, quantity=3,
            purchase_cost=Decimal('15.00'), is_active=True,
        )
        Inventory.objects.filter(pk=viejo.pk).update(created_at='2026-01-01T00:00:00Z')
        nuevo = Inventory.objects.create(
            product=product, almacen=self.almacen, quantity=3,
            purchase_cost=Decimal('25.00'), is_active=True,
        )
        return product

    def test_costo_ponderado_pos_igual_a_costing(self):
        # UEPS: vende 5 -> 3 del lote nuevo (25) + 2 del lote viejo (15) = 75+30=105 / 5 = 21.00
        product_pos = self._crear_producto_dos_lotes('POS')
        response = self.client.post(
            reverse('venta-pos-list'),
            {
                'sucursal_id': self.sucursal.id,
                'caja_id': self.caja.id,
                'turno_id': self.turno.id,
                'items': [{
                    'product_id': product_pos.id,
                    'cantidad': 5,
                    'precio_unitario': '200.00',
                }],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        venta_item = VentaPOSItem.objects.get(venta_id=response.data['id'], product=product_pos)
        self.assertEqual(venta_item.costo_unitario, Decimal('21.0000'))

        product_costing = self._crear_producto_dos_lotes('COSTING')
        resultado = consumir_stock_venta(
            vendor=self.vendor, product=product_costing, quantity=5, canal='live',
        )

        self.assertEqual(venta_item.costo_unitario, resultado['costo_unitario'])

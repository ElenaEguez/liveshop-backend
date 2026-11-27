"""
Falla 11 (auditoría Fase 5): el "stock" de la API deja de ser la columna
Product.stock (desactualizada) y pasa a ser el stock real (suma de
Inventory activo) — mismo valor que stock_real, calculado con
inventory_stock.bulk_stock_real para evitar N+1 en el listado.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from products.inventory_stock import bulk_stock_real
from products.models import Inventory, Product
from vendors.models import Vendor

User = get_user_model()


class StockRealEnApiTestCase(APITestCase):
    def setUp(self):
        uid = uuid.uuid4().hex[:8]
        self.user = User.objects.create_user(email=f'f11_{uid}@test.com', password='testpass123')
        self.vendor = Vendor.objects.create(user=self.user, nombre_tienda=f'Tienda {uid}')
        self.client.force_authenticate(user=self.user)

        # La columna product.stock queda desactualizada a propósito (como en
        # producción): el valor real son 7 unidades en Inventory.
        self.product = Product.objects.create(
            vendor=self.vendor, name='Producto', price=Decimal('10'),
            sku=f'P-{uid}', stock=999,
        )
        Inventory.objects.create(
            product=self.product, quantity=5, is_active=True,
        )
        Inventory.objects.create(
            product=self.product, quantity=2, is_active=True,
        )
        Inventory.objects.create(
            product=self.product, quantity=100, is_active=False,
        )

    def test_stock_en_detalle_es_el_real_no_la_columna(self):
        url = reverse('product-detail', args=[self.product.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['stock'], 7)
        self.assertEqual(response.data['stock_real'], 7)
        self.assertNotEqual(response.data['stock'], 999)

    def test_stock_en_listado_es_el_real_sin_n_mas_1(self):
        url = reverse('product-list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        resultados = response.data['results'] if isinstance(response.data, dict) else response.data
        item = next(r for r in resultados if r['id'] == self.product.id)
        self.assertEqual(item['stock'], 7)

    def test_columna_product_stock_no_se_modifica(self):
        self.client.get(reverse('product-detail', args=[self.product.id]))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 999)

    def test_bulk_stock_real_coincide_con_individual(self):
        p2 = Product.objects.create(
            vendor=self.vendor, name='Producto 2', price=Decimal('5'),
            sku=f'P2-{uuid.uuid4().hex[:6]}', stock=0,
        )
        Inventory.objects.create(product=p2, quantity=3, is_active=True)
        resultado = bulk_stock_real([self.product.id, p2.id])
        self.assertEqual(resultado[self.product.id], 7)
        self.assertEqual(resultado[p2.id], 3)

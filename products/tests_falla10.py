"""
Falla 10 (auditoría Fase 5): filtro sin_costo del InventoryViewSet — lotes
con stock pero sin costo de compra cargado.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from products.models import Inventory, Product
from vendors.models import Vendor

User = get_user_model()


class InventorySinCostoFilterTestCase(APITestCase):
    def setUp(self):
        uid = uuid.uuid4().hex[:8]
        self.user = User.objects.create_user(email=f'f10_{uid}@test.com', password='testpass123')
        self.vendor = Vendor.objects.create(user=self.user, nombre_tienda=f'Tienda {uid}')
        self.client.force_authenticate(user=self.user)

        self.con_costo = Product.objects.create(
            vendor=self.vendor, name='Con costo', price=Decimal('10'),
            sku=f'CC-{uid}', stock=5,
        )
        Inventory.objects.create(
            product=self.con_costo, quantity=5, purchase_cost=Decimal('5.00'), is_active=True,
        )
        self.sin_costo_con_stock = Product.objects.create(
            vendor=self.vendor, name='Sin costo con stock', price=Decimal('10'),
            sku=f'SC-{uid}', stock=5,
        )
        Inventory.objects.create(
            product=self.sin_costo_con_stock, quantity=5, purchase_cost=None, is_active=True,
        )
        self.sin_costo_sin_stock = Product.objects.create(
            vendor=self.vendor, name='Sin costo sin stock', price=Decimal('10'),
            sku=f'SS-{uid}', stock=0,
        )
        Inventory.objects.create(
            product=self.sin_costo_sin_stock, quantity=0, purchase_cost=None, is_active=True,
        )

    def test_filtro_sin_costo_solo_incluye_stock_mayor_a_cero(self):
        url = reverse('inventory-list')
        response = self.client.get(url, {'sin_costo': '1'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data if isinstance(response.data, list) else response.data['results']
        product_ids = {row['product'] for row in data}
        self.assertIn(self.sin_costo_con_stock.id, product_ids)
        self.assertNotIn(self.con_costo.id, product_ids)
        self.assertNotIn(self.sin_costo_sin_stock.id, product_ids)

    def test_sin_filtro_devuelve_todos(self):
        url = reverse('inventory-list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data if isinstance(response.data, list) else response.data['results']
        self.assertEqual(len(data), 3)

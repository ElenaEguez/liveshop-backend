"""
Tests de la API CRUD de promociones de precio (Fase 2B, objetivo 2B-B).
"""
import uuid
from decimal import Decimal

from django.test import override_settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from products.models import DescuentoPrecio, Product
from vendors.models import CustomRole, TeamMember, Vendor

User = get_user_model()


def _make_vendor():
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(email=f'papi_{uid}@test.com', password='testpass123')
    return Vendor.objects.create(
        user=user, nombre_tienda=f'Tienda {uid}', promociones_web_habilitadas=True,
    )


def _make_product(vendor, price='100.00'):
    uid = uuid.uuid4().hex[:8]
    return Product.objects.create(
        vendor=vendor, name=f'Producto {uid}', price=Decimal(price),
        sku=f'SKU-{uid}', stock=10,
    )


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class DescuentoPrecioApiTestCase(APITestCase):
    def setUp(self):
        self.vendor = _make_vendor()
        self.product = _make_product(self.vendor)
        self.client.force_authenticate(user=self.vendor.user)
        self.list_url = reverse('descuento-precio-list')

    def _payload(self, **overrides):
        payload = {
            'nombre': 'Promo test',
            'tipo': 'porcentaje',
            'valor': '10.00',
            'productos': [self.product.id],
            'categorias': [],
            'aplica_web': True,
            'aplica_pos': False,
            'aplica_live': False,
            'activa': True,
        }
        payload.update(overrides)
        return payload

    def test_crear_promocion(self):
        response = self.client.post(self.list_url, self._payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(DescuentoPrecio.objects.count(), 1)
        self.assertEqual(DescuentoPrecio.objects.first().vendor_id, self.vendor.id)

    def test_requiere_al_menos_un_producto_o_categoria(self):
        response = self.client.post(
            self.list_url, self._payload(productos=[], categorias=[]), format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_requiere_al_menos_un_canal(self):
        response = self.client.post(
            self.list_url,
            self._payload(aplica_web=False, aplica_pos=False, aplica_live=False),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_porcentaje_mayor_a_100_invalido(self):
        response = self.client.post(self.list_url, self._payload(valor='150'), format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_valor_cero_invalido(self):
        response = self.client.post(self.list_url, self._payload(valor='0'), format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_no_puede_asignar_producto_de_otro_vendor(self):
        otro_vendor = _make_vendor()
        producto_ajeno = _make_product(otro_vendor)
        response = self.client.post(
            self.list_url, self._payload(productos=[producto_ajeno.id]), format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_listar_y_editar(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Original', tipo='porcentaje', valor=Decimal('5'),
            aplica_web=True,
        )
        promo.productos.add(self.product)

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        detail_url = reverse('descuento-precio-detail', args=[promo.id])
        response = self.client.patch(detail_url, {'nombre': 'Editado'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        promo.refresh_from_db()
        self.assertEqual(promo.nombre, 'Editado')

    def test_eliminar(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Borrar', tipo='porcentaje', valor=Decimal('5'),
            aplica_web=True,
        )
        promo.productos.add(self.product)
        detail_url = reverse('descuento-precio-detail', args=[promo.id])
        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(DescuentoPrecio.objects.count(), 0)

    def test_otro_vendor_no_ve_ni_edita_promocion_ajena(self):
        promo = DescuentoPrecio.objects.create(
            vendor=self.vendor, nombre='Ajena', tipo='porcentaje', valor=Decimal('5'),
            aplica_web=True,
        )
        promo.productos.add(self.product)

        otro_vendor = _make_vendor()
        self.client.force_authenticate(user=otro_vendor.user)

        response = self.client.get(self.list_url)
        self.assertEqual(response.data, [])

        detail_url = reverse('descuento-precio-detail', args=[promo.id])
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_sin_token_401(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_team_member_sin_perm_products_no_puede_crear(self):
        tm_user = User.objects.create_user(email=f'tm_{uuid.uuid4().hex[:8]}@test.com', password='x')
        role = CustomRole.objects.create(vendor=self.vendor, name='Sin permiso', perm_products=False)
        TeamMember.objects.create(vendor=self.vendor, user=tm_user, is_active=True, custom_role=role)
        self.client.force_authenticate(user=tm_user)
        response = self.client.post(self.list_url, self._payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_team_member_con_perm_products_puede_crear(self):
        tm_user = User.objects.create_user(email=f'tm_{uuid.uuid4().hex[:8]}@test.com', password='x')
        role = CustomRole.objects.create(vendor=self.vendor, name='Con permiso', perm_products=True)
        TeamMember.objects.create(vendor=self.vendor, user=tm_user, is_active=True, custom_role=role)
        self.client.force_authenticate(user=tm_user)
        response = self.client.post(self.list_url, self._payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_vista_previa_sin_guardar(self):
        preview_url = reverse('descuento-precio-vista-previa')
        response = self.client.post(preview_url, {
            'tipo': 'porcentaje',
            'valor': '10',
            'productos': [self.product.id],
            'categorias': [],
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['productos_afectados'], 1)
        self.assertEqual(response.data['ejemplos'][0]['precio_antes'], '100.00')
        self.assertEqual(response.data['ejemplos'][0]['precio_despues'], '90.00')
        self.assertEqual(DescuentoPrecio.objects.count(), 0)

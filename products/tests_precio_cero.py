"""Regla "activo exige precio > 0" según Vendor.precio_editable."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from products.models import Category, Product
from products.serializers import ProductSerializer
from vendors.models import Vendor

URL = '/api/v1/products/'
CANALES = ('is_active', 'is_active_live', 'is_active_pos', 'is_active_web')
MENSAJE = (
    'No se puede activar un producto con precio Bs 0,00. '
    'Cargue el precio o desactive el producto y sus canales de venta '
    '(LiveShop, POS y Web).'
)


class _PrecioCeroBase(APITestCase):
    precio_editable = True

    def setUp(self):
        user = get_user_model().objects.create_user(
            email='precio-cero@test.com', password='x',
        )
        self.vendor = Vendor.objects.create(
            user=user,
            nombre_tienda='Tienda precio cero',
            precio_editable=self.precio_editable,
        )
        self.category = Category.objects.create(
            vendor=self.vendor, name='General', slug='general',
        )
        self.client.force_authenticate(user)

    def _form(self, *, activo=True, **extra):
        """Multipart como el formulario Angular. Los indicadores van explícitos:
        si se omiten en multipart, DRF los toma como False."""
        data = {
            'name': 'Producto',
            'category': self.category.id,
            'sell_by': '["unidad"]',
            'variants': '[]',
        }
        data.update({canal: 'true' if activo else 'false' for canal in CANALES})
        data.update(extra)
        return data

    def _producto_sin_precio(self, *, activo=True):
        return Product.objects.create(
            vendor=self.vendor,
            category=self.category,
            name='Sin precio',
            price=Decimal('0'),
            **{canal: activo for canal in CANALES},
        )

    def assertCanales(self, product, esperado):
        for canal in CANALES:
            self.assertIs(getattr(product, canal), esperado, canal)


class PrecioNoEditableTests(_PrecioCeroBase):
    precio_editable = False

    def test_create_activo_sin_precio(self):
        response = self.client.post(URL, self._form(), format='multipart')

        self.assertEqual(response.status_code, 201, response.data)
        product = Product.objects.get(pk=response.data['id'])
        self.assertEqual(product.price, Decimal('0'))
        self.assertCanales(product, True)

    def test_update_activo_con_precio_cero(self):
        product = self._producto_sin_precio()

        response = self.client.put(
            f'{URL}{product.id}/', self._form(name='Editado'), format='multipart',
        )

        self.assertEqual(response.status_code, 200, response.data)
        product.refresh_from_db()
        self.assertEqual(product.name, 'Editado')
        self.assertCanales(product, True)

    def test_reactivar_producto_con_precio_cero(self):
        product = self._producto_sin_precio(activo=False)

        response = self.client.put(
            f'{URL}{product.id}/', self._form(), format='multipart',
        )

        self.assertEqual(response.status_code, 200, response.data)
        product.refresh_from_db()
        self.assertCanales(product, True)


class PrecioEditableTests(_PrecioCeroBase):
    precio_editable = True

    def test_create_activo_con_precio_cero_se_rechaza(self):
        response = self.client.post(URL, self._form(price='0'), format='multipart')

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual([str(e) for e in response.data['price']], [MENSAJE])
        self.assertFalse(Product.objects.exists())

    def test_create_activo_con_precio(self):
        response = self.client.post(URL, self._form(price='60.00'), format='multipart')

        self.assertEqual(response.status_code, 201, response.data)
        product = Product.objects.get(pk=response.data['id'])
        self.assertEqual(product.price, Decimal('60.00'))
        self.assertCanales(product, True)

    def test_create_inactivo_con_precio_cero(self):
        response = self.client.post(
            URL, self._form(activo=False, price='0'), format='multipart',
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertCanales(Product.objects.get(pk=response.data['id']), False)


class VendorNoResueltoTests(_PrecioCeroBase):
    precio_editable = False

    def test_sin_request_se_mantiene_la_validacion(self):
        serializer = ProductSerializer(data={'name': 'Producto', 'price': '0'})

        self.assertFalse(serializer.is_valid())
        self.assertEqual([str(e) for e in serializer.errors['price']], [MENSAJE])

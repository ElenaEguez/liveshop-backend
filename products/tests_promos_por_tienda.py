"""Interruptor de promociones web: servidor Y tienda."""
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from products.models import DescuentoPrecio, Inventory, Product
from products.pricing import precio_vigente
from vendors.models import CustomRole, TeamMember, Vendor

CONFIG = '/api/v1/promociones/config/'
URL = '/api/v1/promociones/'


class _DosTiendas(APITestCase):
    def setUp(self):
        self.a, self.producto_a = self._tienda('a')
        self.b, self.producto_b = self._tienda('b')
        self.client.force_authenticate(self.a.user)

    def _tienda(self, letra):
        user = get_user_model().objects.create_user(
            email=f'{letra}@tienda.test', password='x',
        )
        vendor = Vendor.objects.create(user=user, nombre_tienda=f'Tienda {letra}')
        producto = Product.objects.create(
            vendor=vendor, name='Prenda', price=Decimal('100'), stock=10,
            is_active=True, is_active_web=True,
        )
        Inventory.objects.create(product=producto, quantity=10)
        promo = DescuentoPrecio.objects.create(
            vendor=vendor, nombre='10%', tipo='porcentaje', valor=Decimal('10'),
            aplica_web=True,
        )
        promo.productos.add(producto)
        return vendor, producto

    def _encender(self, vendor):
        Vendor.objects.filter(pk=vendor.pk).update(promociones_web_habilitadas=True)
        # La sesión forzada guarda en memoria el vendor; una petición real lo relee.
        if vendor.pk == self.a.pk:
            self.client.force_authenticate(
                get_user_model().objects.get(pk=vendor.user_id),
            )

    def _precio(self, producto):
        """Precio final en los tres lugares donde se aplica en la web."""
        producto = Product.objects.get(pk=producto.pk)
        slug = producto.vendor.slug
        catalogo = self.client.get(f'/api/public/{slug}/products/{producto.id}/')
        pedido = self.client.post(f'/api/public/{slug}/checkout/', {
            'customer_name': 'C', 'customer_phone': '70000000',
            'delivery_method': 'pickup', 'payment_method': 'efectivo',
            'items': [{'product_id': producto.id, 'quantity': 1}],
        }, format='json')
        self.assertEqual(pedido.status_code, 201, pedido.data)
        precios = {
            str(precio_vigente(producto, 'web')['precio_final']),
            catalogo.data['precio_final'],
            pedido.data['total_amount'],
        }
        self.assertEqual(len(precios), 1, precios)
        return precios.pop()


class ValoresPorDefectoTests(_DosTiendas):
    def test_el_servidor_permite_y_cada_tienda_empieza_apagada(self):
        self.assertTrue(settings.PROMOCIONES_WEB_HABILITADAS)
        self.assertFalse(Vendor.objects.get(pk=self.a.pk).promociones_web_habilitadas)
        self.assertEqual(self._precio(self.producto_a), '100.00')


@override_settings(PROMOCIONES_WEB_HABILITADAS=False)
class ServidorApagadoTests(_DosTiendas):
    def test_nunca_aplica_aunque_la_tienda_este_encendida(self):
        self._encender(self.a)

        self.assertEqual(self._precio(self.producto_a), '100.00')
        config = self.client.get(CONFIG).data
        self.assertFalse(config['canal_web_habilitado'])
        self.assertTrue(config['tienda_habilitada'])
        self.assertFalse(config['servidor_habilitado'])


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class ServidorEncendidoTests(_DosTiendas):
    def test_tienda_apagada_no_aplica(self):
        self.assertEqual(self._precio(self.producto_a), '100.00')

    def test_ambos_encendidos_aplica(self):
        self._encender(self.a)

        self.assertEqual(self._precio(self.producto_a), '90.00')

    def test_una_tienda_no_afecta_a_otra(self):
        self._encender(self.a)

        self.assertEqual(self._precio(self.producto_a), '90.00')
        self.assertEqual(self._precio(self.producto_b), '100.00')

    def test_formulario_solo_permite_web_con_la_tienda_encendida(self):
        datos = {
            'nombre': 'Nueva', 'tipo': 'porcentaje', 'valor': '5',
            'productos': [self.producto_a.id], 'categorias': [],
            'aplica_web': True, 'aplica_pos': False, 'aplica_live': False,
        }

        apagada = self.client.post(URL, datos, format='json')
        self._encender(self.a)
        encendida = self.client.post(URL, datos, format='json')

        self.assertEqual(apagada.status_code, 400, apagada.data)
        self.assertIn('Mostrar promociones en mi tienda web', str(apagada.data['aplica_web']))
        self.assertEqual(encendida.status_code, 201, encendida.data)


class CambiarInterruptorTests(_DosTiendas):
    def _miembro(self, perm_products):
        user = get_user_model().objects.create_user(
            email=f'm{int(perm_products)}@tienda.test', password='x',
        )
        rol = CustomRole.objects.create(
            vendor=self.a, name=f'Rol {perm_products}', perm_products=perm_products,
        )
        TeamMember.objects.create(
            vendor=self.a, user=user, custom_role=rol, is_active=True,
        )
        return user

    def _cambiar(self, valor, user=None):
        if user:
            self.client.force_authenticate(user)
        return self.client.patch(CONFIG, {'tienda_habilitada': valor}, format='json')

    def _estado(self, vendor):
        return Vendor.objects.get(pk=vendor.pk).promociones_web_habilitadas

    def test_dueno_enciende_y_apaga_solo_su_tienda(self):
        response = self._cambiar(True)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['tienda_habilitada'])
        self.assertTrue(response.data['puede_cambiar'])
        self.assertTrue(self._estado(self.a))
        self.assertFalse(self._estado(self.b))
        self.assertEqual(self._cambiar(False).status_code, 200)
        self.assertFalse(self._estado(self.a))

    def test_miembro_con_perm_products_puede(self):
        response = self._cambiar(True, self._miembro(True))

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(self._estado(self.a))

    def test_miembro_sin_perm_products_no_puede(self):
        miembro = self._miembro(False)

        response = self._cambiar(True, miembro)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._estado(self.a))
        self.assertFalse(self.client.get(CONFIG).data['puede_cambiar'])

    def test_sin_sesion_no_puede(self):
        self.client.force_authenticate(None)

        self.assertEqual(self._cambiar(True).status_code, 401)
        self.assertFalse(self._estado(self.a))

    def test_valor_obligatorio_y_booleano(self):
        for datos in ({}, {'tienda_habilitada': 'quizas'}):
            with self.subTest(datos=datos):
                response = self.client.patch(CONFIG, datos, format='json')
                self.assertEqual(response.status_code, 400)

    def test_el_perfil_del_vendor_no_permite_cambiarlo(self):
        self.client.patch(
            '/api/v1/vendors/profile/', {'promociones_web_habilitadas': True},
            format='json',
        )

        self.assertFalse(self._estado(self.a))

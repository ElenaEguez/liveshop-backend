"""Autenticación de los WebSockets de vendor y de sesión de live."""
from datetime import timedelta
from decimal import Decimal

from asgiref.sync import async_to_sync, sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from config.asgi import application
from livestreams.models import LiveSession
from orders.models import Reservation
from products.models import Inventory, Product
from vendors.models import TeamMember, Vendor

PASSWORD = 'clave-de-prueba-123'


class _Base(TransactionTestCase):
    def setUp(self):
        self.dueno = self._usuario('dueno')
        self.otro = self._usuario('otro')
        self.miembro = self._usuario('miembro')
        self.inactivo = self._usuario('inactivo')
        self.sin_vendor = self._usuario('sinvendor')
        self.vendor = Vendor.objects.create(user=self.dueno, nombre_tienda='Tienda A')
        Vendor.objects.create(user=self.otro, nombre_tienda='Tienda B')
        TeamMember.objects.create(vendor=self.vendor, user=self.miembro, is_active=True)
        TeamMember.objects.create(vendor=self.vendor, user=self.inactivo, is_active=False)
        self.session = LiveSession.objects.create(
            vendor=self.vendor, title='Live', platform='tiktok',
            status='live', scheduled_at=timezone.now(),
        )
        self.product = Product.objects.create(
            vendor=self.vendor, name='Vestido', price=Decimal('100'), stock=5,
        )
        Inventory.objects.create(product=self.product, quantity=5)
        self.rutas = (
            f'/ws/vendor/{self.vendor.id}/',
            f'/ws/session/{self.session.id}/',
        )

    def _usuario(self, nombre):
        return get_user_model().objects.create_user(
            email=f'{nombre}@ws.test', password=PASSWORD,
        )

    def _token(self, user):
        return str(AccessToken.for_user(user))

    def _token_de_login(self, user):
        """El token real de la API, con todos los claims que agrega el login."""
        response = APIClient().post(
            '/api/v1/auth/login/',
            {'email': user.email, 'password': PASSWORD}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['tokens']['access']

    def _socket(self, ruta, token):
        protocolos = ['access_token', token] if token else None
        return WebsocketCommunicator(application, ruta, subprotocols=protocolos)

    def assertAcceso(self, token, permitido, rutas=None):
        async def intentar(ruta):
            socket = self._socket(ruta, token)
            conectado, subprotocolo = await socket.connect()
            if conectado:
                await socket.disconnect()
            return conectado, subprotocolo

        for ruta in rutas or self.rutas:
            with self.subTest(ruta=ruta):
                conectado, subprotocolo = async_to_sync(intentar)(ruta)
                self.assertEqual(conectado, permitido)
                if permitido:
                    self.assertEqual(subprotocolo, 'access_token')


class AccesoTests(_Base):
    def test_sin_token_rechazado(self):
        self.assertAcceso(None, False)

    def test_token_en_la_query_string_no_sirve(self):
        token = self._token(self.dueno)
        self.assertAcceso(None, False, [f'{r}?token={token}' for r in self.rutas])

    def test_token_de_otro_vendor_rechazado(self):
        self.assertAcceso(self._token(self.otro), False)

    def test_usuario_sin_vendor_rechazado(self):
        self.assertAcceso(self._token(self.sin_vendor), False)

    def test_miembro_inactivo_rechazado(self):
        self.assertAcceso(self._token(self.inactivo), False)

    def test_usuario_desactivado_rechazado(self):
        token = self._token(self.dueno)
        self.dueno.is_active = False
        self.dueno.save(update_fields=['is_active'])
        self.assertAcceso(token, False)

    def test_token_invalido_vencido_o_de_refresh_rechazado(self):
        vencido = AccessToken.for_user(self.dueno)
        vencido.set_exp(lifetime=-timedelta(minutes=1))
        for nombre, token in (
            ('basura', 'abc.def.ghi'),
            ('vencido', str(vencido)),
            ('refresh', str(RefreshToken.for_user(self.dueno))),
        ):
            with self.subTest(token=nombre):
                self.assertAcceso(token, False)

    def test_dueno_con_token_de_login_conecta(self):
        self.assertAcceso(self._token_de_login(self.dueno), True)

    def test_miembro_activo_conecta(self):
        self.assertAcceso(self._token(self.miembro), True)

    def test_rutas_no_numericas_o_ajenas_rechazadas(self):
        self.assertAcceso(self._token(self.dueno), False, [
            '/ws/session/abc/', '/ws/session/999999/', '/ws/vendor/abc/',
        ])


class EventosTests(_Base):
    def test_recibe_los_eventos_de_su_vendor(self):
        token = self._token(self.dueno)

        async def flujo():
            socket = self._socket(self.rutas[0], token)
            assert (await socket.connect())[0]
            await get_channel_layer().group_send(f'vendor_{self.vendor.id}', {
                'type': 'vendor_update', 'event_type': 'venta_pos', 'data': {'venta_id': 1},
            })
            mensaje = await socket.receive_json_from()
            await socket.disconnect()
            return mensaje

        self.assertEqual(
            async_to_sync(flujo)(), {'type': 'venta_pos', 'data': {'venta_id': 1}},
        )

    def test_flujo_del_live_reserva_publica_llega_al_vendedor(self):
        """El comprador reserva por HTTP sin sesión; el vendedor la recibe en vivo."""
        token = self._token_de_login(self.dueno)

        async def flujo():
            canal_vendor, canal_live = (self._socket(r, token) for r in self.rutas)
            assert (await canal_vendor.connect())[0]
            assert (await canal_live.connect())[0]
            respuesta = await sync_to_async(APIClient().post)(
                f'/api/v1/orders/public/live/{self.session.slug}/reserve/',
                {'customer_name': 'Cliente', 'customer_phone': '70000000',
                 'product': self.product.id, 'quantity': 1},
                format='json',
            )
            en_vendor = await canal_vendor.receive_json_from()
            en_live = await canal_live.receive_json_from()
            await canal_vendor.disconnect()
            await canal_live.disconnect()
            return respuesta, en_vendor, en_live

        respuesta, en_vendor, en_live = async_to_sync(flujo)()

        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        self.assertEqual(en_vendor['type'], 'new_order')
        self.assertEqual(en_live['type'], 'new_reservation')
        for mensaje in (en_vendor, en_live):
            self.assertEqual(mensaje['data']['customer_name'], 'Cliente')
            self.assertEqual(mensaje['data']['product_id'], self.product.id)


class CrearReservaPorSocketTests(_Base):
    def _mensaje(self):
        return {
            'type': 'new_reservation', 'product_id': self.product.id,
            'customer_name': 'Intruso', 'customer_phone': '1', 'quantity': 1,
        }

    def test_sin_token_ni_siquiera_conecta_y_no_crea_nada(self):
        async def flujo():
            socket = self._socket(self.rutas[1], None)
            conectado, _ = await socket.connect()
            if conectado:
                await socket.send_json_to(self._mensaje())
                await socket.receive_nothing()
                await socket.disconnect()
            return conectado

        self.assertFalse(async_to_sync(flujo)())
        self.assertFalse(Reservation.objects.exists())

    def test_ni_con_token_valido_se_crean_reservas_por_el_socket(self):
        token = self._token(self.dueno)

        async def flujo():
            socket = self._socket(self.rutas[1], token)
            assert (await socket.connect())[0]
            await socket.send_json_to(self._mensaje())
            silencio = await socket.receive_nothing()
            await socket.disconnect()
            return silencio

        self.assertTrue(async_to_sync(flujo)())
        self.assertFalse(Reservation.objects.exists())

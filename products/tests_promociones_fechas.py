"""Vigencia de promociones en hora de Bolivia (America/La_Paz, UTC-4)."""
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

from products.models import DescuentoPrecio
from products.pricing import precio_vigente
from products.tests_promociones_canal_web import _CanalWebBase


def utc(*args):
    return datetime(*args, tzinfo=dt_timezone.utc)


# Hora de La Paz = UTC - 4 horas.
VISPERA_2359 = utc(2026, 11, 1, 3, 59, 59)    # 31/10 23:59:59 local
INICIO_0000 = utc(2026, 11, 1, 4, 0, 0)       # 01/11 00:00:00 local
FIN_2000 = utc(2026, 12, 1, 0, 0, 0)          # 30/11 20:00:00 local
FIN_2359 = utc(2026, 12, 1, 3, 59, 59)        # 30/11 23:59:59 local
SIGUIENTE_0000 = utc(2026, 12, 1, 4, 0, 0)    # 01/12 00:00:00 local

CASOS = (
    (VISPERA_2359, False, 'programada'),
    (INICIO_0000, True, 'activa'),
    (FIN_2000, True, 'activa'),
    (FIN_2359, True, 'activa'),
    (SIGUIENTE_0000, False, 'vencida'),
)


@override_settings(PROMOCIONES_WEB_HABILITADAS=True)
class VigenciaHoraBoliviaTests(_CanalWebBase):
    def setUp(self):
        super().setUp()
        self.promo = self._promo_web_existente()
        self.promo.fecha_inicio = date(2026, 11, 1)
        self.promo.fecha_fin = date(2026, 11, 30)
        self.promo.save()

    def test_configuracion_de_zona_horaria(self):
        self.assertEqual(settings.TIME_ZONE, 'America/La_Paz')
        self.assertTrue(settings.USE_TZ)

    def test_precio_vigente_con_instante_explicito(self):
        for ahora, vigente, _ in CASOS:
            with self.subTest(ahora=ahora.isoformat()):
                resultado = precio_vigente(self.product, 'web', ahora=ahora)
                self.assertEqual(
                    resultado['precio_final'],
                    Decimal('90.00') if vigente else Decimal('100.00'),
                )

    def test_catalogo_checkout_y_estado_con_el_reloj_del_servidor(self):
        for ahora, vigente, estado in CASOS:
            with self.subTest(ahora=ahora.isoformat()):
                with patch('django.utils.timezone.now', return_value=ahora):
                    catalogo = self._catalogo()
                    lista = self.client.get('/api/v1/promociones/').data
                    pedido = self._checkout()

                esperado = '90.00' if vigente else '100.00'
                self.assertEqual(catalogo['precio_final'], esperado)
                self.assertEqual(lista[0]['estado'], estado)
                self.assertEqual(pedido.data['total_amount'], esperado)

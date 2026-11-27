"""
Tests de reporting/services.py (Fase 2, objetivo 2B): descuento prorrateado,
crédito sin VentaPOSPago, cancelado excluido, "por verificar", y reserva
confirmada sin Payment (S3). La conciliación contra datos reales de los
vendors 1 y 2 (2026) se hizo a mano (python manage.py shell, solo lectura) y
queda documentada en _analisis/reportes/FASE_2.md: no se fija en un test
automático porque depende de datos de producción que pueden cambiar.
"""
import datetime
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from livestreams.models import LiveSession
from orders.models import Reservation
from payments.models import MetodoPago, Payment, VentaPOS, VentaPOSItem
from products.models import Inventory, Product
from reporting.services import lineas_de_venta, resumen
from vendors.models import Almacen, Sucursal, TeamMember, Vendor
from website_builder.models import CartOrder, CartOrderItem

User = get_user_model()

HOY = datetime.date.today()
DESDE = HOY.replace(month=1, day=1)
HASTA = HOY.replace(month=12, day=31)


def _make_vendor():
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(email=f'rep_{uid}@test.com', password='testpass123')
    return Vendor.objects.create(user=user, nombre_tienda=f'Tienda {uid}')


class LineasPosTestCase(TestCase):
    """Descuento prorrateado, crédito sin VentaPOSPago y venta anulada excluida."""

    def setUp(self):
        self.vendor = _make_vendor()
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', es_principal=True,
        )
        self.almacen = Almacen.objects.create(sucursal=self.sucursal, nombre='Principal')
        self.mp_efectivo = MetodoPago.objects.create(
            vendor=self.vendor, nombre='Efectivo', tipo='efectivo', orden=1,
        )
        self.p1 = Product.objects.create(
            vendor=self.vendor, name='Producto A', price=Decimal('100'),
            sku=f'A-{uuid.uuid4().hex[:6]}', stock=10,
        )
        self.p2 = Product.objects.create(
            vendor=self.vendor, name='Producto B', price=Decimal('50'),
            sku=f'B-{uuid.uuid4().hex[:6]}', stock=10,
        )

    def test_descuento_prorrateado_por_subtotal(self):
        # Subtotal 100 + 50 = 150; descuento de pedido 15 -> 10 y 5 (2:1).
        venta = VentaPOS.objects.create(
            vendor=self.vendor, sucursal=self.sucursal, numero_ticket='T0001',
            metodo_pago=self.mp_efectivo, subtotal=Decimal('150.00'),
            descuento=Decimal('15.00'), total=Decimal('135.00'), status='completada',
        )
        VentaPOSItem.objects.create(
            venta=venta, product=self.p1, cantidad=1,
            precio_unitario=Decimal('100.00'), subtotal=Decimal('100.00'),
        )
        VentaPOSItem.objects.create(
            venta=venta, product=self.p2, cantidad=1,
            precio_unitario=Decimal('50.00'), subtotal=Decimal('50.00'),
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'pos')
        self.assertEqual(len(lineas), 2)
        descuentos = sorted(l['descuento_prorrateado'] for l in lineas)
        self.assertEqual(descuentos, [Decimal('5.00'), Decimal('10.00')])
        self.assertEqual(sum(l['descuento_prorrateado'] for l in lineas), Decimal('15.00'))
        subtotales_netos = sorted(l['subtotal_neto'] for l in lineas)
        self.assertEqual(subtotales_netos, [Decimal('45.00'), Decimal('90.00')])

    def test_credito_sin_ventapospago_metodo_pago_es_credito(self):
        venta = VentaPOS.objects.create(
            vendor=self.vendor, sucursal=self.sucursal, numero_ticket='T0002',
            subtotal=Decimal('100.00'), total=Decimal('100.00'),
            status='completada', es_credito=True, plazo_dias=30,
        )
        VentaPOSItem.objects.create(
            venta=venta, product=self.p1, cantidad=1,
            precio_unitario=Decimal('100.00'), subtotal=Decimal('100.00'),
        )
        self.assertEqual(venta.pagos.count(), 0)
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'pos')
        self.assertEqual(lineas[0]['metodo_pago'], 'Crédito')
        self.assertEqual(lineas[0]['estado_pago'], 'verificado')

    def test_credito_abierto_no_cuenta_como_ingreso(self):
        venta = VentaPOS.objects.create(
            vendor=self.vendor, sucursal=self.sucursal, numero_ticket='T0003',
            subtotal=Decimal('100.00'), total=Decimal('100.00'),
            status='credito', es_credito=True, plazo_dias=30,
        )
        VentaPOSItem.objects.create(
            venta=venta, product=self.p1, cantidad=1,
            precio_unitario=Decimal('100.00'), subtotal=Decimal('100.00'),
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'pos')
        self.assertEqual(lineas, [])

    def test_venta_anulada_excluida(self):
        venta = VentaPOS.objects.create(
            vendor=self.vendor, sucursal=self.sucursal, numero_ticket='T0004',
            subtotal=Decimal('100.00'), total=Decimal('100.00'), status='anulada',
        )
        VentaPOSItem.objects.create(
            venta=venta, product=self.p1, cantidad=1,
            precio_unitario=Decimal('100.00'), subtotal=Decimal('100.00'),
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'pos')
        self.assertEqual(lineas, [])
        r = resumen(self.vendor, DESDE, HASTA, 'pos')
        self.assertEqual(r['ingreso_ventas'], Decimal('0.00'))


class LineasLiveTestCase(TestCase):
    """S3: reserva confirmada sin Payment -> verificada; con Payment submitted -> por_verificar."""

    def setUp(self):
        self.vendor = _make_vendor()
        self.product = Product.objects.create(
            vendor=self.vendor, name='Shampoo', price=Decimal('80'),
            sku=f'L-{uuid.uuid4().hex[:6]}', stock=10,
        )
        self.session = LiveSession.objects.create(
            vendor=self.vendor, title='Live test', scheduled_at=timezone.now(),
        )

    def test_reserva_confirmada_sin_payment_es_venta_verificada(self):
        Reservation.objects.create(
            session=self.session, product=self.product,
            customer_name='Cliente', customer_phone='70000000',
            quantity=2, status='confirmed',
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'live')
        self.assertEqual(len(lineas), 1)
        self.assertEqual(lineas[0]['estado_pago'], 'verificado')
        self.assertEqual(lineas[0]['metodo_pago'], 'Sin método')
        self.assertEqual(lineas[0]['subtotal_neto'], Decimal('160.00'))

    def test_reserva_confirmada_con_pago_submitted_es_por_verificar(self):
        reserva = Reservation.objects.create(
            session=self.session, product=self.product,
            customer_name='Cliente', customer_phone='70000000',
            quantity=1, status='confirmed',
        )
        Payment.objects.create(
            reservation=reserva, amount=Decimal('80.00'),
            payment_method='qr', status='submitted',
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'live')
        self.assertEqual(lineas[0]['estado_pago'], 'por_verificar')
        r = resumen(self.vendor, DESDE, HASTA, 'live')
        self.assertEqual(r['ingreso_ventas'], Decimal('0.00'))
        self.assertEqual(r['por_verificar'], {'monto': Decimal('80.00'), 'cantidad': 1})

    def test_reserva_confirmada_con_pago_confirmado_es_verificada(self):
        reserva = Reservation.objects.create(
            session=self.session, product=self.product,
            customer_name='Cliente', customer_phone='70000000',
            quantity=1, status='delivered',
        )
        Payment.objects.create(
            reservation=reserva, amount=Decimal('80.00'),
            payment_method='qr', status='confirmed',
        )
        r = resumen(self.vendor, DESDE, HASTA, 'live')
        self.assertEqual(r['ingreso_ventas'], Decimal('80.00'))
        self.assertEqual(r['por_verificar']['cantidad'], 0)

    def test_reserva_pending_no_cuenta_ni_como_por_verificar(self):
        Reservation.objects.create(
            session=self.session, product=self.product,
            customer_name='Cliente', customer_phone='70000000',
            quantity=1, status='pending',
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'live')
        self.assertEqual(lineas, [])

    def test_reserva_cancelada_excluida(self):
        Reservation.objects.create(
            session=self.session, product=self.product,
            customer_name='Cliente', customer_phone='70000000',
            quantity=1, status='cancelled',
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'live')
        self.assertEqual(lineas, [])


class LineasWebTestCase(TestCase):
    """CartOrder confirmed/delivered cuentan; pending_confirmation -> por_verificar; cancelled excluido."""

    def setUp(self):
        self.vendor = _make_vendor()
        self.product = Product.objects.create(
            vendor=self.vendor, name='Crema', price=Decimal('60'),
            sku=f'W-{uuid.uuid4().hex[:6]}', stock=10,
        )

    def _crear_orden(self, status, total_amount, cantidad=1, precio=Decimal('60')):
        orden = CartOrder.objects.create(
            vendor=self.vendor, customer_name='Cliente Web', customer_phone='70000000',
            delivery_method='pickup', payment_method='efectivo',
            status=status, total_amount=total_amount,
        )
        CartOrderItem.objects.create(
            order=orden, product=self.product, quantity=cantidad,
            unit_price=precio, subtotal=precio * cantidad,
        )
        return orden

    def test_confirmada_es_venta_verificada(self):
        self._crear_orden('confirmed', Decimal('60.00'))
        r = resumen(self.vendor, DESDE, HASTA, 'web')
        self.assertEqual(r['ingreso_ventas'], Decimal('60.00'))

    def test_pending_confirmation_es_por_verificar_y_no_ingreso(self):
        self._crear_orden('pending_confirmation', Decimal('60.00'))
        r = resumen(self.vendor, DESDE, HASTA, 'web')
        self.assertEqual(r['ingreso_ventas'], Decimal('0.00'))
        self.assertEqual(r['por_verificar'], {'monto': Decimal('60.00'), 'cantidad': 1})

    def test_cancelada_excluida(self):
        self._crear_orden('cancelled', Decimal('60.00'))
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'web')
        self.assertEqual(lineas, [])

    def test_descuento_de_pedido_prorrateado_entre_items(self):
        orden = CartOrder.objects.create(
            vendor=self.vendor, customer_name='Cliente Web', customer_phone='70000000',
            delivery_method='pickup', payment_method='efectivo',
            status='confirmed', total_amount=Decimal('135.00'),
        )
        p2 = Product.objects.create(
            vendor=self.vendor, name='Crema 2', price=Decimal('50'),
            sku=f'W2-{uuid.uuid4().hex[:6]}', stock=10,
        )
        # subtotal 60 + 90 = 150 (90 = 50*1 + extra), total 135 -> descuento 15 (2:3)
        CartOrderItem.objects.create(
            order=orden, product=self.product, quantity=1,
            unit_price=Decimal('60.00'), subtotal=Decimal('60.00'),
        )
        CartOrderItem.objects.create(
            order=orden, product=p2, quantity=1,
            unit_price=Decimal('90.00'), subtotal=Decimal('90.00'),
        )
        lineas = lineas_de_venta(self.vendor, DESDE, HASTA, 'web')
        self.assertEqual(sum(l['descuento_prorrateado'] for l in lineas), Decimal('15.00'))
        self.assertEqual(sum(l['subtotal_neto'] for l in lineas), Decimal('135.00'))


class ConciliacionVendorScopeTestCase(TestCase):
    """Un vendor nunca ve líneas de otro (aislamiento multi-tenant)."""

    def test_vendor_no_ve_ventas_de_otro(self):
        vendor_a = _make_vendor()
        vendor_b = _make_vendor()
        sucursal_a = Sucursal.objects.create(vendor=vendor_a, nombre='A', es_principal=True)
        product_a = Product.objects.create(
            vendor=vendor_a, name='Prod A', price=Decimal('10'),
            sku=f'VA-{uuid.uuid4().hex[:6]}', stock=5,
        )
        venta = VentaPOS.objects.create(
            vendor=vendor_a, sucursal=sucursal_a, numero_ticket='T0001',
            subtotal=Decimal('10.00'), total=Decimal('10.00'), status='completada',
        )
        VentaPOSItem.objects.create(
            venta=venta, product=product_a, cantidad=1,
            precio_unitario=Decimal('10.00'), subtotal=Decimal('10.00'),
        )
        self.assertEqual(lineas_de_venta(vendor_b, DESDE, HASTA, 'todos'), [])
        self.assertEqual(resumen(vendor_b, DESDE, HASTA, 'todos')['ingreso_ventas'], Decimal('0.00'))


class DashboardReportingViewTestCase(APITestCase):
    """
    Objetivo 2C: mismos permisos que el dashboard actual (IsAuthenticated +
    IsVendorOrTeamMember, sin permiso granular adicional) — otro vendor no ve
    datos, sin token es 401, y un TeamMember sin permiso ve lo mismo que hoy.
    """

    def setUp(self):
        self.vendor = _make_vendor()
        self.sucursal = Sucursal.objects.create(
            vendor=self.vendor, nombre='Central', es_principal=True,
        )
        self.product = Product.objects.create(
            vendor=self.vendor, name='Producto', price=Decimal('100'),
            sku=f'EP-{uuid.uuid4().hex[:6]}', stock=10,
        )
        venta = VentaPOS.objects.create(
            vendor=self.vendor, sucursal=self.sucursal, numero_ticket='T0001',
            subtotal=Decimal('100.00'), total=Decimal('100.00'), status='completada',
        )
        VentaPOSItem.objects.create(
            venta=venta, product=self.product, cantidad=1,
            precio_unitario=Decimal('100.00'), subtotal=Decimal('100.00'),
        )
        self.url = reverse('reporting-dashboard')

    def test_sin_token_401(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_dueno_ve_su_resumen(self):
        self.client.force_authenticate(user=self.vendor.user)
        response = self.client.get(self.url, {'canal': 'tienda'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['ingreso_ventas'], '100.00')

    def test_otro_vendor_no_ve_datos_del_primero(self):
        otro_vendor = _make_vendor()
        self.client.force_authenticate(user=otro_vendor.user)
        response = self.client.get(self.url, {'canal': 'tienda'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['ingreso_ventas'], '0.00')

    def test_team_member_sin_permiso_granular_ve_el_mismo_resultado_que_el_dueno(self):
        # OrdersDashboardView (actual) solo exige IsVendorOrTeamMember, sin
        # permiso de módulo adicional: el endpoint nuevo replica esa regla.
        tm_user = User.objects.create_user(email=f'tm_{uuid.uuid4().hex[:8]}@test.com', password='x')
        TeamMember.objects.create(vendor=self.vendor, user=tm_user, is_active=True, custom_role=None)
        self.client.force_authenticate(user=tm_user)
        response = self.client.get(self.url, {'canal': 'tienda'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['ingreso_ventas'], '100.00')

    def test_usuario_sin_vendor_403(self):
        suelto = User.objects.create_user(email=f'suelto_{uuid.uuid4().hex[:8]}@test.com', password='x')
        self.client.force_authenticate(user=suelto)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ProductosVendidosSinCostoTestCase(TestCase):
    """Falla 10 (auditoría): no inflar el margen cuando falta el costo."""

    def test_producto_sin_costo_no_cuenta_en_utilidad_pero_se_reporta(self):
        vendor = _make_vendor()
        sucursal = Sucursal.objects.create(vendor=vendor, nombre='Central', es_principal=True)
        producto_con_costo = Product.objects.create(
            vendor=vendor, name='Con costo', price=Decimal('100'),
            sku=f'CC-{uuid.uuid4().hex[:6]}', stock=5,
        )
        producto_sin_costo = Product.objects.create(
            vendor=vendor, name='Sin costo', price=Decimal('50'),
            sku=f'SC-{uuid.uuid4().hex[:6]}', stock=5,
        )
        venta = VentaPOS.objects.create(
            vendor=vendor, sucursal=sucursal, numero_ticket='T0001',
            subtotal=Decimal('150.00'), total=Decimal('150.00'), status='completada',
        )
        VentaPOSItem.objects.create(
            venta=venta, product=producto_con_costo, cantidad=1,
            precio_unitario=Decimal('100.00'), costo_unitario=Decimal('60.00'),
            subtotal=Decimal('100.00'),
        )
        VentaPOSItem.objects.create(
            venta=venta, product=producto_sin_costo, cantidad=1,
            precio_unitario=Decimal('50.00'), costo_unitario=None,
            subtotal=Decimal('50.00'),
        )

        r = resumen(vendor, DESDE, HASTA, 'pos')
        self.assertEqual(r['productos_vendidos_sin_costo'], 1)
        self.assertEqual(r['pct_ventas_con_costo'], Decimal('50.00'))
        # Costo solo del producto que sí tiene costo cargado.
        self.assertEqual(r['costo'], Decimal('60.00'))
        self.assertIsNotNone(r['utilidad_bruta'])

    def test_sin_ninguna_venta_con_costo_utilidad_bruta_es_none(self):
        vendor = _make_vendor()
        sucursal = Sucursal.objects.create(vendor=vendor, nombre='Central', es_principal=True)
        producto = Product.objects.create(
            vendor=vendor, name='Sin costo', price=Decimal('50'),
            sku=f'SC-{uuid.uuid4().hex[:6]}', stock=5,
        )
        venta = VentaPOS.objects.create(
            vendor=vendor, sucursal=sucursal, numero_ticket='T0002',
            subtotal=Decimal('50.00'), total=Decimal('50.00'), status='completada',
        )
        VentaPOSItem.objects.create(
            venta=venta, product=producto, cantidad=1,
            precio_unitario=Decimal('50.00'), costo_unitario=None,
            subtotal=Decimal('50.00'),
        )
        r = resumen(vendor, DESDE, HASTA, 'pos')
        self.assertIsNone(r['utilidad_bruta'])
        self.assertEqual(r['productos_vendidos_sin_costo'], 1)

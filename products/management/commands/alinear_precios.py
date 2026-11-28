"""
Alinea Product.price con el precio de sus lotes activos (datos anteriores al
precio único). Por defecto SOLO SIMULA: lista y no escribe.

Regla: gana el precio más reciente. La base no guarda historial de precios, así
que --apply solo escribe cuando se puede demostrar:
  · el producto no tiene precio y el de los lotes es uno solo -> gana el lote;
  · la última compra recibida puso el precio actual del producto y ningún lote
    con otro precio cambió después -> gana el producto.
El resto queda en REVISAR: la fecha de un lote también cambia por movimientos de
inventario, así que una fecha más nueva no prueba que su precio lo sea. Se
resuelve con --producto ID --usar producto|lote.
"""
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from compras.models import OrdenCompraItem
from products.models import Inventory, Product
from products.price_service import fijar_precio_venta
from vendors.models import KardexMovimiento

# La recepción puede tocar el lote y registrar el movimiento en instantes distintos.
MARGEN = timedelta(seconds=5)


def _fecha(valor):
    if valor is None:
        return 'sin fecha'
    return timezone.localtime(valor).strftime('%d/%m/%Y %H:%M:%S')


def _recepcion_que_fijo_el_precio(product):
    """(fecha, referencia) si la ÚLTIMA compra recibida del producto puso su
    precio actual; None si después se cambió por otra vía."""
    movimiento = (
        KardexMovimiento.objects
        .filter(inventory__product=product, motivo='compra',
                documento_ref__startswith='OC-')
        .order_by('-created_at', '-id')
        .first()
    )
    if movimiento is None:
        return None
    coincide = OrdenCompraItem.objects.filter(
        producto=product,
        orden__vendor_id=product.vendor_id,
        orden__numero=movimiento.documento_ref[3:],
        precio_venta_sugerido=product.price,
    ).exists()
    return (movimiento.created_at, movimiento.documento_ref) if coincide else None


def analizar(product, lotes):
    """
    `lotes`: lotes activos con precio_venta distinto de Product.price.
    Devuelve (decision, motivo, precio, sugerencia); decision es 'producto',
    'lote' o None (revisar a mano).
    """
    con_precio = [l for l in lotes if l.precio_venta and l.precio_venta > 0]
    reciente = max(con_precio, key=lambda l: (l.updated_at, l.id), default=None)
    recepcion = _recepcion_que_fijo_el_precio(product)

    if not product.price or product.price <= 0:
        if len({l.precio_venta for l in con_precio}) == 1:
            return 'lote', 'el producto no tiene precio', reciente.precio_venta, 'lote'
        return None, 'el producto no tiene precio y los lotes tienen precios distintos', None, 'lote'

    if reciente is None:
        return 'producto', 'los lotes no tienen un precio válido', product.price, 'producto'

    if recepcion and reciente.updated_at <= recepcion[0] + MARGEN:
        return (
            'producto',
            f'su precio es posterior: lo puso la recepción {recepcion[1]}',
            product.price, 'producto',
        )

    fecha_producto = recepcion[0] if recepcion else product.updated_at
    sugerencia = 'lote' if reciente.updated_at > fecha_producto else 'producto'
    return None, 'no se puede demostrar cuál es más reciente', None, sugerencia


class Command(BaseCommand):
    help = 'Lista (y con --apply corrige) precios de lote distintos al del producto.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Escribe los cambios. Sin esta opción solo simula.')
        parser.add_argument('--vendor', type=int, help='Solo este vendor.')
        parser.add_argument('--producto', type=int, action='append',
                            help='Solo estos productos (se puede repetir).')
        parser.add_argument('--usar', choices=['producto', 'lote'],
                            help='Con --producto: decide a mano qué precio gana.')

    def handle(self, *args, **options):
        aplicar, usar = options['apply'], options['usar']
        if usar and not options['producto']:
            raise CommandError('--usar solo se admite junto con --producto.')

        productos = Product.objects.select_related('vendor').order_by('vendor_id', 'id')
        if options['vendor']:
            productos = productos.filter(vendor_id=options['vendor'])
        if options['producto']:
            productos = productos.filter(id__in=options['producto'])

        self.stdout.write(
            'MODO: APLICAR CAMBIOS' if aplicar else
            'MODO: SIMULACIÓN (no se escribe nada; use --apply para aplicar)'
        )
        total = aplicados = revisar = 0
        for product in productos.iterator():
            lotes = [
                lote for lote in
                Inventory.objects.filter(
                    product=product, is_active=True, precio_venta__isnull=False,
                ).select_related('almacen').order_by('created_at', 'id')
                if lote.precio_venta != product.price
                # lote en 0 y producto en 0 son lo mismo: sin precio
                and (lote.precio_venta > 0 or product.price > 0)
            ]
            if not lotes:
                continue
            total += 1
            decision, motivo, precio, sugerencia = analizar(product, lotes)
            if usar:
                con_precio = [l for l in lotes if l.precio_venta > 0]
                if usar == 'lote' and not con_precio:
                    raise CommandError(f'El producto {product.id} no tiene precio de lote válido.')
                decision = usar
                motivo = 'decidido a mano'
                precio = (
                    product.price if usar == 'producto'
                    else max(con_precio, key=lambda l: (l.updated_at, l.id)).precio_venta
                )

            self._mostrar(product, lotes, decision, motivo, precio, sugerencia)

            if decision is None:
                revisar += 1
            elif aplicar:
                with transaction.atomic():
                    fijar_precio_venta(product, Decimal(precio))
                aplicados += 1

        self.stdout.write('')
        self.stdout.write(f'Productos con diferencias: {total}')
        self.stdout.write(f'  con ganador demostrado: {total - revisar}')
        self.stdout.write(f'  para revisar a mano:    {revisar}')
        self.stdout.write(f'  modificados:            {aplicados}')

    def _mostrar(self, product, lotes, decision, motivo, precio, sugerencia):
        if decision:
            titulo = f'gana el {decision} -> Bs {precio} ({motivo})'
        else:
            titulo = f'REVISAR ({motivo}); sugerencia: {sugerencia}'
        self.stdout.write('')
        self.stdout.write(
            f'Producto {product.id} «{product.name}» | vendor {product.vendor_id} '
            f'{product.vendor.nombre_tienda}'
        )
        self.stdout.write(f'  {titulo}')
        recepcion = _recepcion_que_fijo_el_precio(product)
        origen = (
            f'{_fecha(recepcion[0])} (recepción {recepcion[1]})' if recepcion
            else f'{_fecha(product.updated_at)} (última edición del producto)'
        )
        self.stdout.write(f'  producto:  Bs {product.price} | {origen}')
        for lote in lotes:
            almacen = lote.almacen.nombre if lote.almacen else 'sin almacén'
            self.stdout.write(
                f'  lote {lote.id}: Bs {lote.precio_venta} | {_fecha(lote.updated_at)} '
                f'(último cambio del lote) | {almacen} | stock {lote.quantity}'
            )

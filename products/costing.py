"""
Costeo de ventas Live y Web respetando el método de valoración del vendor (PEPS/UEPS).

Replica la semántica de payments/pos_views.py (VentaPOSViewSet.create, líneas ~522-552 y
~729-807), que es la referencia: orden de consumo según Vendor.inventory_method, consumo
de varios lotes cuando uno solo no cubre la cantidad, y costo unitario PONDERADO cuando la
venta cruza lotes. POS no se modifica: esta es una implementación paralela para Live/Web.

D3: Live y Web solo consumen lotes de almacenes marcados como
``Almacen.disponible_live_web=True``. POS no se filtra por este campo.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from .models import Inventory, Product, ProductVariant
from .stock_service import (
    StockError,
    apply_inventory_kardex_delta,
    apply_variant_stock_delta,
    require_variant_if_product_has_variants,
)

CANALES_CON_FILTRO_ALMACEN = ('live', 'web')


def orden_consumo(inventory_method: str) -> str:
    """
    Mismo criterio que POS: 'peps' -> lote más antiguo primero (created_at ASC);
    cualquier otro valor, incluido 'promedio' (D2: el costo promedio real no está
    implementado), cae en el mismo else que POS -> lote más nuevo primero (UEPS).
    """
    return 'created_at' if inventory_method == 'peps' else '-created_at'


def _almacenes_habilitados_ids(vendor, canal: str) -> list[int] | None:
    """
    IDs de almacenes del vendor habilitados para el canal (D3).
    Devuelve None si el canal no filtra por almacén (p. ej. 'pos', fuera de alcance aquí).
    """
    if canal not in CANALES_CON_FILTRO_ALMACEN:
        return None
    from vendors.models import Almacen

    return list(
        Almacen.objects.filter(
            sucursal__vendor=vendor,
            activo=True,
            disponible_live_web=True,
        ).values_list('id', flat=True)
    )


def _lotes_qs(vendor, product_id: int, canal: str, *, lock: bool = False):
    """
    D3, con la misma excepción legacy que POS (filter_inventories_sucursal_lotes):
    si el vendor no tiene ningún almacén marcado "disponible_live_web" con lotes de
    este producto (p. ej. vendors modo_simple como el vendor 4, sin almacenes y con
    Inventory.almacen_id NULL), se cae a los lotes sin almacén asignado. Así el día
    del deploy nada cambia para esos vendors, y D3 solo filtra cuando hay almacenes
    marcados de verdad.
    """
    order = orden_consumo(vendor.inventory_method)
    base_qs = Inventory.objects.filter(
        product__vendor=vendor,
        product_id=product_id,
        is_active=True,
        quantity__gt=0,
    )
    alm_ids = _almacenes_habilitados_ids(vendor, canal)
    if alm_ids is not None:
        asignados = base_qs.filter(almacen_id__in=alm_ids) if alm_ids else base_qs.none()
        qs = asignados if (alm_ids and asignados.exists()) else base_qs.filter(almacen__isnull=True)
    else:
        qs = base_qs
    if lock:
        qs = qs.select_for_update()
    return qs.order_by(order, 'id')


def lotes_candidatos(vendor, product_id: int, canal: str) -> list[Inventory]:
    """Lotes vendibles para el canal, en el orden de consumo del vendor (D2/D3). Solo lectura."""
    return list(_lotes_qs(vendor, product_id, canal))


def precio_sugerido_lote(vendor, product_id: int, canal: str = 'web') -> Decimal | None:
    """
    Precio de venta del lote preferente según PEPS/UEPS del vendor (equivalente a
    get_precio_venta_lote, pero respetando el método en vez de forzar siempre PEPS).
    """
    lotes = lotes_candidatos(vendor, product_id, canal)
    return lotes[0].precio_venta if lotes else None


@transaction.atomic
def consumir_stock_venta(
    *,
    vendor,
    product: Product,
    quantity: int,
    canal: str,
    variant: ProductVariant | None = None,
    usuario=None,
    documento_ref: str = '',
    notas: str = '',
) -> dict:
    """
    Descuenta `quantity` del producto cruzando lotes según el método de costeo del
    vendor, solo en almacenes habilitados para el canal (D3). Devuelve costo unitario
    ponderado, costo total y el detalle de lotes consumidos (igual semántica que POS).
    """
    qty = int(quantity)
    if qty <= 0:
        raise StockError('Cantidad inválida.')

    require_variant_if_product_has_variants(product, variant, context=f'venta {canal}')

    lotes = list(_lotes_qs(vendor, product.id, canal, lock=True))
    total_disponible = sum(max(0, l.quantity - l.reserved_quantity) for l in lotes)
    if total_disponible < qty:
        raise StockError(
            f"Stock insuficiente para '{product.name}': "
            f"disponible {total_disponible}, solicitado {qty}."
        )

    if variant is not None:
        apply_variant_stock_delta(variant, -qty)

    motivo = 'venta_live' if canal == 'live' else 'venta_web'
    cantidad_pendiente = qty
    costo_total = Decimal('0')
    detalle = []
    for lote in lotes:
        if cantidad_pendiente <= 0:
            break
        disponible = lote.quantity - lote.reserved_quantity
        if disponible <= 0:
            continue
        consumir = min(cantidad_pendiente, disponible)
        costo_lote = lote.purchase_cost or Decimal('0')
        costo_total += costo_lote * consumir

        apply_inventory_kardex_delta(
            product=product,
            almacen=lote.almacen,
            delta=-consumir,
            variant=variant,
            usuario=usuario,
            motivo=motivo,
            documento_ref=documento_ref,
            notas=notas,
            costo_promedio=costo_lote,
            inventory=lote,
        )
        detalle.append({
            'inventory_id': lote.id,
            'almacen_id': lote.almacen_id,
            'cantidad': consumir,
            'costo_unitario_lote': costo_lote,
        })
        cantidad_pendiente -= consumir

    costo_unitario = (
        (costo_total / qty).quantize(Decimal('0.0001')) if qty else Decimal('0')
    )
    return {
        'costo_unitario': costo_unitario,
        'costo_total': costo_total,
        'lotes': detalle,
    }

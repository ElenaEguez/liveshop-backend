"""
Precio de venta único por producto.

El precio de venta es Product.price (o el de la variante, si algún día tiene uno
propio) y vale igual en POS, Live y web. Los lotes (Inventory) guardan el costo;
su precio_venta no es una fuente: es una copia del precio del producto, para que
cualquier lector antiguo del precio de lote muestre lo mismo.

Todo cambio de precio de venta pasa por aquí.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import Inventory, Product


def precio_venta(producto: Product, variante=None) -> Decimal:
    """Precio de venta vigente, sin promociones."""
    precio_variante = getattr(variante, 'price', None) if variante is not None else None
    return precio_variante if precio_variante is not None else producto.price


def sincronizar_lotes(producto: Product) -> int:
    """Copia el precio del producto a sus lotes activos. Un precio 0 se guarda
    como vacío: un lote no debe ofrecer Bs 0."""
    precio = producto.price if producto.price and producto.price > 0 else None
    return Inventory.objects.filter(product=producto, is_active=True).update(
        precio_venta=precio, updated_at=timezone.now(),
    )


@transaction.atomic
def fijar_precio_venta(producto: Product, precio) -> None:
    """Fija el precio de venta del producto y sincroniza sus lotes activos."""
    producto.price = Decimal(precio).quantize(Decimal('0.01'))
    producto.save(update_fields=['price', 'updated_at'])
    sincronizar_lotes(producto)

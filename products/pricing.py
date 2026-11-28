"""
Precio vigente de un producto (Fase 2B): servicio único que decide si aplica
una promoción (products.DescuentoPrecio) y calcula el precio final. El mismo
cálculo lo usan todos los canales habilitados; el precio SIEMPRE se resuelve
en el backend (N1-N6 del encargo de Fase 2B).
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .models import Category, DescuentoPrecio, Product, ProductVariant
from .price_service import precio_venta

TWO_PLACES = Decimal('0.01')


def _money(value) -> Decimal:
    if value is None:
        return Decimal('0.00')
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _precio_base(producto: Product, variante: ProductVariant | None) -> Decimal:
    """Precio base: el único precio de venta (ver price_service)."""
    return _money(precio_venta(producto, variante))


def _categoria_ids_con_subcategorias(categoria_ids) -> set:
    """Category.parent es de un solo nivel: expande a los hijos directos."""
    ids = set(categoria_ids)
    if not ids:
        return ids
    hijos = Category.objects.filter(parent_id__in=ids).values_list('id', flat=True)
    ids.update(hijos)
    return ids


def canal_web_habilitado(vendor) -> bool:
    """El servidor lo permite Y la tienda lo activó."""
    return bool(settings.PROMOCIONES_WEB_HABILITADAS and vendor.promociones_web_habilitadas)


def promociones_vigentes(vendor, canal: str, ahora=None):
    """Promociones activas, dentro de fecha, y habilitadas para `canal` ('web'|'pos'|'live')."""
    # La vigencia va por día calendario de Bolivia (settings.TIME_ZONE), no UTC.
    # `ahora` es un datetime con zona horaria.
    hoy = timezone.localdate(ahora)

    campo_canal = {'web': 'aplica_web', 'pos': 'aplica_pos', 'live': 'aplica_live'}.get(canal)
    if campo_canal is None:
        return DescuentoPrecio.objects.none()
    if canal == 'web' and not canal_web_habilitado(vendor):
        return DescuentoPrecio.objects.none()

    qs = DescuentoPrecio.objects.filter(
        vendor=vendor, activa=True, **{campo_canal: True},
    ).filter(
        Q(fecha_inicio__isnull=True) | Q(fecha_inicio__lte=hoy),
    ).filter(
        Q(fecha_fin__isnull=True) | Q(fecha_fin__gte=hoy),
    ).prefetch_related('productos', 'categorias')
    return qs


def _descuento_de_promocion(promo: DescuentoPrecio, precio_base: Decimal) -> Decimal:
    if promo.tipo == 'porcentaje':
        descuento = precio_base * promo.valor / 100
    else:
        descuento = promo.valor
    return _money(min(descuento, precio_base))


def _deja_en_cero(precio_base: Decimal, descuento: Decimal) -> bool:
    """True si el descuento llevaría a Bs 0 un producto que sí tiene precio."""
    return precio_base > 0 and descuento >= precio_base


def productos_que_quedarian_en_cero(tipo: str, valor: Decimal, productos) -> list:
    """[(nombre, precio)] de los productos con precio que esa promoción dejaría en Bs 0."""
    promo = DescuentoPrecio(tipo=tipo, valor=valor)
    resultado = []
    for producto in productos:
        precio = _precio_base(producto, None)
        if _deja_en_cero(precio, _descuento_de_promocion(promo, precio)):
            resultado.append((producto.name, precio))
    return resultado


def mensaje_promocion_en_cero(tipo: str, valor: Decimal, productos) -> str | None:
    """Mensaje para el formulario, o None si la promoción es válida."""
    if tipo == 'porcentaje' and valor >= 100:
        return (
            'Un descuento del 100 % o más dejaría los productos en Bs 0. '
            'Use un porcentaje menor que 100.'
        )
    afectados = productos_que_quedarian_en_cero(tipo, valor, productos)
    if not afectados:
        return None
    nombres = ', '.join(f'{nombre} (Bs {precio})' for nombre, precio in afectados[:5])
    if len(afectados) > 5:
        nombres += f' y {len(afectados) - 5} más'
    return (
        f'El descuento dejaría en Bs 0 estos productos: {nombres}. '
        'Use un descuento menor que su precio o quítelos de la promoción.'
    )


def productos_alcanzados(vendor, productos_ids, categoria_ids):
    """Productos del vendor elegidos directamente o por categoría (con subcategorías)."""
    return Product.objects.filter(vendor=vendor).filter(
        Q(id__in=productos_ids)
        | Q(category_id__in=_categoria_ids_con_subcategorias(categoria_ids))
    ).order_by('name', 'id')


def _mejor_promocion(promos, producto: Product, precio_base: Decimal):
    """N4: entre las promociones que aplican al producto, gana la de MAYOR descuento en Bs."""
    mejor = None
    mejor_descuento = Decimal('-1')
    for promo in promos:
        if not _promocion_aplica_a_producto(promo, producto):
            continue
        descuento = _descuento_de_promocion(promo, precio_base)
        # Una promoción nunca deja una línea en Bs 0: se ignora para este producto.
        if _deja_en_cero(precio_base, descuento):
            continue
        if descuento > mejor_descuento:
            mejor_descuento = descuento
            mejor = promo
    if mejor is None:
        return None, Decimal('0.00')
    return mejor, mejor_descuento


def _promocion_aplica_a_producto(promo: DescuentoPrecio, producto: Product) -> bool:
    producto_ids = {p.id for p in promo.productos.all()}
    if producto.id in producto_ids:
        return True
    categoria_ids = _categoria_ids_con_subcategorias(
        {c.id for c in promo.categorias.all()}
    )
    return producto.category_id in categoria_ids


def precio_vigente(
    producto: Product, canal: str, variante: ProductVariant | None = None, ahora=None,
) -> dict:
    """
    precio_base, descuento, precio_final, porcentaje_efectivo, promocion (o None).
    Solo considera promociones del vendor del producto (otro vendor nunca aplica).
    """
    precio_base = _precio_base(producto, variante)
    promos = list(promociones_vigentes(producto.vendor, canal, ahora))
    promo, descuento = _mejor_promocion(promos, producto, precio_base)
    precio_final = _money(max(precio_base - descuento, Decimal('0.00')))
    porcentaje_efectivo = (
        _money((descuento / precio_base) * 100) if precio_base > 0 else Decimal('0.00')
    )
    return {
        'precio_base': precio_base,
        'descuento': descuento,
        'precio_final': precio_final,
        'porcentaje_efectivo': porcentaje_efectivo,
        'promocion': promo,
    }


def precios_vigentes_bulk(productos, canal: str, ahora=None) -> dict:
    """Mismo cálculo que precio_vigente, sin N+1: una sola consulta de promociones."""
    productos = list(productos)
    if not productos:
        return {}

    por_vendor = {}
    for p in productos:
        por_vendor.setdefault(p.vendor_id, []).append(p)

    resultado = {}
    for vendor_id, productos_vendor in por_vendor.items():
        vendor = productos_vendor[0].vendor
        promos = list(promociones_vigentes(vendor, canal, ahora))
        for producto in productos_vendor:
            precio_base = _precio_base(producto, None)
            promo, descuento = _mejor_promocion(promos, producto, precio_base)
            precio_final = _money(max(precio_base - descuento, Decimal('0.00')))
            porcentaje_efectivo = (
                _money((descuento / precio_base) * 100) if precio_base > 0 else Decimal('0.00')
            )
            resultado[producto.id] = {
                'precio_base': precio_base,
                'descuento': descuento,
                'precio_final': precio_final,
                'porcentaje_efectivo': porcentaje_efectivo,
                'promocion': promo,
            }
    return resultado


def mejor_descuento_pedido(lineas: list, cupon, canal: str, ahora=None) -> dict:
    """
    N5: promoción y cupón no se combinan. Devuelve, para el pedido completo,
    el mecanismo (promociones por línea, o cupón sobre el subtotal base) que
    deja el MENOR total a pagar.

    `lineas`: [{'producto': Product, 'variante': ProductVariant|None, 'cantidad': int}, ...]
    """
    lineas_con_promo = []
    subtotal_base = Decimal('0.00')
    total_con_promos = Decimal('0.00')

    for linea in lineas:
        vigente = precio_vigente(linea['producto'], canal, linea.get('variante'), ahora)
        cantidad = int(linea['cantidad'])
        lineas_con_promo.append({**linea, **vigente})
        subtotal_base += vigente['precio_base'] * cantidad
        total_con_promos += vigente['precio_final'] * cantidad

    subtotal_base = _money(subtotal_base)
    total_con_promos = _money(total_con_promos)

    descuento_cupon = Decimal('0.00')
    total_con_cupon = subtotal_base
    if cupon is not None:
        if cupon.tipo == 'porcentaje':
            descuento_cupon = _money(subtotal_base * cupon.valor / 100)
        else:
            descuento_cupon = _money(min(cupon.valor, subtotal_base))
        total_con_cupon = _money(subtotal_base - descuento_cupon)

    if cupon is not None and total_con_cupon < total_con_promos:
        lineas_sin_promo = [
            {
                **linea,
                'precio_base': linea['precio_base'],
                'descuento': Decimal('0.00'),
                'precio_final': linea['precio_base'],
                'porcentaje_efectivo': Decimal('0.00'),
                'promocion': None,
            }
            for linea in lineas_con_promo
        ]
        return {
            'usa_cupon': True,
            'lineas': lineas_sin_promo,
            'subtotal': subtotal_base,
            'descuento_cupon': descuento_cupon,
            'total': total_con_cupon,
        }

    return {
        'usa_cupon': False,
        'lineas': lineas_con_promo,
        'subtotal': subtotal_base,
        'descuento_cupon': Decimal('0.00'),
        'total': total_con_promos,
    }

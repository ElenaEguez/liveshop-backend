"""
Fuente única de ventas (Fase 2, objetivo 2B).

``lineas_de_venta`` devuelve UNA fila por línea vendida de los tres canales
(POS, Live, Web) y ``resumen`` agrega SOLO a partir de esas líneas. Reemplaza,
para el dashboard, los números que hoy calcula orders.views.OrdersDashboardView
de forma duplicada por canal (esa vista no se toca; queda sin uso cuando el
frontend migre al endpoint nuevo).

Reglas (ver _analisis/ARQUITECTURA.md y el encargo de Fase 2 para el detalle):
- S1: ingreso por ventas = subtotal de líneas - descuentos y cupones. El envío
  no es ingreso por ventas (ver decisión abierta: el esquema actual no tiene un
  monto de envío cobrado al cliente; Product.shipping_cost es costo de
  flete/importación, no un cargo al cliente — "envio" se reporta en 0).
- S2: devoluciones aparte; ingreso_neto = ingreso_ventas - devoluciones.
- S3: cuenta como venta Live = Reservation confirmed/delivered con pago
  verificado (o sin ningún Payment: el vendedor confirmó sin comprobante);
  POS = VentaPOS completada/credito (también devuelto/parcialmente_devuelto:
  la venta íntegra sigue contando en el bruto, la devolución se resta aparte);
  Web = CartOrder confirmed/delivered. Cancelados nunca. pending_confirmation
  (Web) y Payment pending/submitted (Live) → "por_verificar", no ingreso.
- D2/D3: el costo de Live y Web se reconstruye desde KardexMovimiento (motivo
  venta_live/venta_web), que products/costing.py deja con costo_promedio por
  lote consumido. El costo de POS se lee directo de VentaPOSItem.costo_unitario
  (ya correcto; no se recalcula).
"""
from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Sum

CANAL_POS = 'pos'
CANAL_LIVE = 'live'
CANAL_WEB = 'web'
CANALES = (CANAL_POS, CANAL_LIVE, CANAL_WEB)

TWO_PLACES = Decimal('0.01')

# Estados POS que cuentan como venta (bruto); la devolución se resta aparte (S2).
# 'credito' = venta a crédito AÚN ABIERTA (sin cobrar del todo): no cuenta como
# ingreso todavía. payments/pos_views.py cambia el status a 'completada' cuando
# el saldo se termina de pagar (cash o credito ya cobrado son 'completada'; ver
# S3: "POS = VentaPOS 'completada' (contado y crédito)" y la conciliación del
# vendor 1 2026 (Bs 1.071,60), que excluye la única venta con status='credito'.
_POS_ESTADOS_VALIDOS = ('completada', 'devuelto', 'parcialmente_devuelto')
# Reservation/CartOrder: mismos nombres de estado que D2/S3 (confirmados contra los modelos).
_LIVE_ESTADOS_VENTA = ('confirmed', 'delivered')
_WEB_ESTADOS_VENTA = ('confirmed', 'delivered')
_WEB_ESTADO_POR_VERIFICAR = 'pending_confirmation'


def normalizar_canal(canal: str | None) -> str:
    """'tienda' (nombre del filtro del dashboard) es alias de 'pos' (fuente POS)."""
    canal = (canal or 'todos').lower()
    return CANAL_POS if canal == 'tienda' else canal


def _money(value) -> Decimal:
    if value is None:
        return Decimal('0.00')
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _prorratear(montos: list, total_a_repartir: Decimal) -> list:
    """
    Reparte `total_a_repartir` entre líneas proporcional a `montos` (p. ej. el
    subtotal de cada línea), redondeado a 2 decimales; la diferencia de
    redondeo cae en la última línea para que la suma sea exacta.
    """
    montos = [Decimal(m) for m in montos]
    base_total = sum(montos)
    total_a_repartir = _money(total_a_repartir)
    if base_total <= 0 or total_a_repartir == 0 or not montos:
        return [Decimal('0.00')] * len(montos)
    partes = []
    acumulado = Decimal('0.00')
    for monto in montos[:-1]:
        parte = _money(total_a_repartir * monto / base_total)
        partes.append(parte)
        acumulado += parte
    partes.append(_money(total_a_repartir - acumulado))
    return partes


def _variante_label(talla=None, color=None, variant_detail: str = '') -> str:
    partes = [p for p in [talla, color] if p]
    if partes:
        return ' / '.join(partes)
    if variant_detail:
        return variant_detail
    return 'Sin variante'


def _costo_desde_kardex(documento_refs: set) -> dict:
    """Costo ponderado por documento_ref, reconstruido desde KardexMovimiento (Live/Web)."""
    from vendors.models import KardexMovimiento

    if not documento_refs:
        return {}
    rows = KardexMovimiento.objects.filter(
        documento_ref__in=documento_refs,
        motivo__in=('venta_live', 'venta_web'),
    ).values('documento_ref', 'cantidad', 'costo_promedio')

    acumulado = defaultdict(lambda: {'costo_total': Decimal('0'), 'cantidad': 0})
    for row in rows:
        cantidad = abs(row['cantidad'])
        costo = row['costo_promedio'] if row['costo_promedio'] is not None else None
        acc = acumulado[row['documento_ref']]
        if costo is not None:
            acc['costo_total'] += costo * cantidad
            acc['costo_conocido'] = True
        acc['cantidad'] += cantidad
    return acumulado


def _costo_linea(costos: dict, documento_ref: str):
    """(costo_unitario, costo_total) o (None, None) si no hay kardex con costo (falla 10)."""
    info = costos.get(documento_ref)
    if not info or not info.get('costo_conocido') or not info['cantidad']:
        return None, None
    costo_total = _money(info['costo_total'])
    costo_unitario = (info['costo_total'] / info['cantidad']).quantize(Decimal('0.0001'))
    return costo_unitario, costo_total


def _lineas_pos(vendor, desde, hasta) -> list:
    from payments.models import VentaPOS, VentaPOSItem

    ventas = list(
        VentaPOS.objects.filter(
            vendor=vendor, status__in=_POS_ESTADOS_VALIDOS,
            created_at__date__gte=desde, created_at__date__lte=hasta,
        ).select_related('sucursal', 'usuario', 'metodo_pago')
    )
    if not ventas:
        return []
    ventas_by_id = {v.id: v for v in ventas}
    items = (
        VentaPOSItem.objects.filter(venta_id__in=ventas_by_id.keys())
        .select_related('product', 'variant')
        .order_by('id')
    )
    items_by_venta = defaultdict(list)
    for item in items:
        items_by_venta[item.venta_id].append(item)

    lineas = []
    for venta_id, venta_items in items_by_venta.items():
        venta = ventas_by_id[venta_id]
        montos = [item.subtotal for item in venta_items]
        descuentos = _prorratear(montos, venta.descuento)

        if venta.es_credito:
            metodo_pago = 'Crédito'
        elif venta.metodo_pago_id:
            metodo_pago = venta.metodo_pago.nombre
        else:
            metodo_pago = 'Sin método'

        vendedor = None
        if venta.usuario_id:
            vendedor = venta.usuario.get_full_name() or venta.usuario.email

        for item, descuento in zip(venta_items, descuentos):
            costo_unitario = item.costo_unitario
            costo_total = (
                _money(costo_unitario * item.cantidad) if costo_unitario is not None else None
            )
            lineas.append({
                'fecha': venta.created_at,
                'canal': CANAL_POS,
                'documento_id': venta.numero_ticket,
                'producto_id': item.product_id,
                'producto': item.product.name if item.product else '(producto eliminado)',
                'variante': _variante_label(
                    item.variant.talla if item.variant else None,
                    item.variant.color if item.variant else None,
                ),
                'cantidad': item.cantidad,
                'precio_unitario': _money(item.precio_unitario),
                'descuento_prorrateado': descuento,
                'subtotal_neto': _money(item.subtotal) - descuento,
                'costo_unitario': costo_unitario,
                'costo_total': costo_total,
                'metodo_pago': metodo_pago,
                'estado_pago': 'verificado',
                'sucursal': venta.sucursal.nombre if venta.sucursal_id else None,
                'vendedor': vendedor,
                'cliente': venta.cliente_nombre,
            })
    return lineas


def _lineas_live(vendor, desde, hasta) -> list:
    from orders.models import Reservation
    from payments.models import Payment

    reservas = list(
        Reservation.objects.filter(
            product__vendor=vendor, status__in=_LIVE_ESTADOS_VENTA,
            created_at__date__gte=desde, created_at__date__lte=hasta,
        ).select_related('product', 'variant')
    )
    if not reservas:
        return []

    pagos_by_reserva = {
        p.reservation_id: p
        for p in Payment.objects.filter(reservation_id__in=[r.id for r in reservas])
    }
    doc_refs = {f'LIVE-{r.id}' for r in reservas}
    costos = _costo_desde_kardex(doc_refs)

    lineas = []
    for r in reservas:
        pago = pagos_by_reserva.get(r.id)
        if pago is None:
            # Vendedor confirmó la reserva sin comprobante: venta verificada (S3).
            estado_pago = 'verificado'
            metodo_pago = 'Sin método'
        elif pago.status == 'confirmed':
            estado_pago = 'verificado'
            metodo_pago = pago.get_payment_method_display()
        else:
            estado_pago = 'por_verificar'
            metodo_pago = pago.get_payment_method_display()

        doc_ref = f'LIVE-{r.id}'
        costo_unitario, costo_total = _costo_linea(costos, doc_ref)

        subtotal = _money(r.product.price) * r.quantity
        descuento = _money(r.descuento)
        lineas.append({
            'fecha': r.created_at,
            'canal': CANAL_LIVE,
            'documento_id': doc_ref,
            'producto_id': r.product_id,
            'producto': r.product.name,
            'variante': _variante_label(
                r.variant.talla if r.variant else None,
                r.variant.color if r.variant else None,
                r.variant_detail,
            ),
            'cantidad': r.quantity,
            'precio_unitario': _money(r.product.price),
            'descuento_prorrateado': descuento,
            'subtotal_neto': subtotal - descuento,
            'costo_unitario': costo_unitario,
            'costo_total': costo_total,
            'metodo_pago': metodo_pago,
            'estado_pago': estado_pago,
            'sucursal': None,
            'vendedor': None,
            'cliente': r.customer_name,
        })
    return lineas


def _lineas_web(vendor, desde, hasta) -> list:
    from products.models import ProductVariant
    from website_builder.models import CartOrder, CartOrderItem

    estados = _WEB_ESTADOS_VENTA + (_WEB_ESTADO_POR_VERIFICAR,)
    ordenes = list(
        CartOrder.objects.filter(
            vendor=vendor, status__in=estados,
            created_at__date__gte=desde, created_at__date__lte=hasta,
        )
    )
    if not ordenes:
        return []
    orden_ids = [o.id for o in ordenes]
    items = list(
        CartOrderItem.objects.filter(order_id__in=orden_ids)
        .select_related('product')
        .order_by('id')
    )
    items_by_orden = defaultdict(list)
    for it in items:
        items_by_orden[it.order_id].append(it)

    variant_ids = {it.variant_id for it in items if it.variant_id}
    variants_by_id = {
        v.id: v for v in ProductVariant.objects.filter(pk__in=variant_ids)
    } if variant_ids else {}

    doc_refs = {f'WEB-{o.id}-{it.id}' for o in ordenes for it in items_by_orden.get(o.id, [])}
    costos = _costo_desde_kardex(doc_refs)

    lineas = []
    for o in ordenes:
        orden_items = items_by_orden.get(o.id, [])
        if not orden_items:
            continue
        subtotal_orden = sum((_money(it.subtotal) for it in orden_items), Decimal('0.00'))
        descuento_orden = max(subtotal_orden - _money(o.total_amount), Decimal('0.00'))
        descuentos = _prorratear([it.subtotal for it in orden_items], descuento_orden)

        estado_pago = (
            'por_verificar' if o.status == _WEB_ESTADO_POR_VERIFICAR else 'verificado'
        )
        metodo_pago = o.get_payment_method_display()

        for it, descuento in zip(orden_items, descuentos):
            doc_ref = f'WEB-{o.id}-{it.id}'
            costo_unitario, costo_total = _costo_linea(costos, doc_ref)
            variant = variants_by_id.get(it.variant_id) if it.variant_id else None
            lineas.append({
                'fecha': o.created_at,
                'canal': CANAL_WEB,
                'documento_id': f'WEB-{o.id}',
                'producto_id': it.product_id,
                'producto': it.product.name if it.product else '(producto eliminado)',
                'variante': _variante_label(
                    variant.talla if variant else None,
                    variant.color if variant else None,
                ),
                'cantidad': it.quantity,
                'precio_unitario': _money(it.unit_price),
                'descuento_prorrateado': descuento,
                'subtotal_neto': _money(it.subtotal) - descuento,
                'costo_unitario': costo_unitario,
                'costo_total': costo_total,
                'metodo_pago': metodo_pago,
                'estado_pago': estado_pago,
                'sucursal': None,
                'vendedor': None,
                'cliente': o.customer_name,
            })
    return lineas


def lineas_de_venta(vendor, desde, hasta, canal: str = 'todos') -> list:
    """Una fila por línea vendida de los canales incluidos en `canal` (D1/S1/S3)."""
    canal = normalizar_canal(canal)
    lineas = []
    if canal in ('todos', CANAL_POS):
        lineas.extend(_lineas_pos(vendor, desde, hasta))
    if canal in ('todos', CANAL_LIVE):
        lineas.extend(_lineas_live(vendor, desde, hasta))
    if canal in ('todos', CANAL_WEB):
        lineas.extend(_lineas_web(vendor, desde, hasta))
    lineas.sort(key=lambda l: l['fecha'])
    return lineas


def _devoluciones_monto(vendor, desde, hasta, canal: str) -> Decimal:
    """Solo POS tiene modelo de devolución post-venta hoy (ver decisión abierta)."""
    if canal not in ('todos', CANAL_POS):
        return Decimal('0.00')
    from payments.models import Devolucion

    total = Devolucion.objects.filter(
        vendor=vendor, created_at__date__gte=desde, created_at__date__lte=hasta,
    ).aggregate(t=Sum('monto_devuelto'))['t']
    return _money(total)


def _agrupar_por_periodo(lineas: list) -> list:
    acc = defaultdict(lambda: {'ingreso': Decimal('0.00'), 'documentos': set()})
    for l in lineas:
        key = l['fecha'].strftime('%Y-%m')
        acc[key]['ingreso'] += l['subtotal_neto']
        acc[key]['documentos'].add((l['canal'], l['documento_id']))
    return [
        {'periodo': k, 'ingreso': _money(v['ingreso']), 'documentos': len(v['documentos'])}
        for k, v in sorted(acc.items())
    ]


def _agrupar_por_producto(lineas: list) -> list:
    acc = defaultdict(lambda: {'producto': '', 'cantidad': 0, 'ingreso': Decimal('0.00')})
    for l in lineas:
        row = acc[l['producto_id']]
        row['producto'] = l['producto']
        row['cantidad'] += l['cantidad']
        row['ingreso'] += l['subtotal_neto']
    return [
        {'producto_id': pid, 'producto': v['producto'], 'cantidad': v['cantidad'],
         'ingreso': _money(v['ingreso'])}
        for pid, v in sorted(acc.items(), key=lambda kv: -kv[1]['ingreso'])
    ]


def _agrupar_por_variante(lineas: list) -> list:
    acc = defaultdict(lambda: {'producto': '', 'variante': '', 'cantidad': 0, 'ingreso': Decimal('0.00')})
    for l in lineas:
        key = (l['producto_id'], l['variante'])
        row = acc[key]
        row['producto'] = l['producto']
        row['variante'] = l['variante']
        row['cantidad'] += l['cantidad']
        row['ingreso'] += l['subtotal_neto']
    return [
        {'producto_id': pid, 'producto': v['producto'], 'variante': v['variante'],
         'cantidad': v['cantidad'], 'ingreso': _money(v['ingreso'])}
        for (pid, _var), v in acc.items()
    ]


def _agrupar_por_metodo_pago(lineas: list) -> list:
    acc = defaultdict(lambda: {'ingreso': Decimal('0.00'), 'documentos': set()})
    for l in lineas:
        row = acc[l['metodo_pago']]
        row['ingreso'] += l['subtotal_neto']
        row['documentos'].add((l['canal'], l['documento_id']))
    return [
        {'metodo_pago': k, 'cantidad_documentos': len(v['documentos']), 'ingreso': _money(v['ingreso'])}
        for k, v in acc.items()
    ]


def resumen(vendor, desde, hasta, canal: str = 'todos') -> dict:
    """Agregados del dashboard, construidos SOLO a partir de lineas_de_venta."""
    canal = normalizar_canal(canal)
    lineas = lineas_de_venta(vendor, desde, hasta, canal)

    verificadas = [l for l in lineas if l['estado_pago'] == 'verificado']
    por_verificar_lineas = [l for l in lineas if l['estado_pago'] == 'por_verificar']

    ingreso_ventas = _money(sum((l['subtotal_neto'] for l in verificadas), Decimal('0.00')))
    lineas_con_costo = [l for l in verificadas if l['costo_total'] is not None]
    costo = _money(sum((l['costo_total'] for l in lineas_con_costo), Decimal('0.00')))
    pct_ventas_con_costo = (
        _money(Decimal(len(lineas_con_costo)) * 100 / Decimal(len(verificadas)))
        if verificadas else Decimal('100.00')
    )

    por_verificar_monto = _money(sum((l['subtotal_neto'] for l in por_verificar_lineas), Decimal('0.00')))
    por_verificar_cantidad = len({(l['canal'], l['documento_id']) for l in por_verificar_lineas})

    devoluciones = _devoluciones_monto(vendor, desde, hasta, canal)
    ingreso_neto = ingreso_ventas - devoluciones
    # Si falta costo en parte de las ventas, la utilidad bruta solo refleja el
    # % de ventas con costo cargado (pct_ventas_con_costo) — ver Fase 5 / falla 10.
    utilidad_bruta = ingreso_neto - costo if lineas_con_costo else None
    productos_vendidos_sin_costo = len({
        l['producto_id'] for l in verificadas if l['costo_total'] is None
    })

    cantidad_documentos = len({(l['canal'], l['documento_id']) for l in verificadas})
    ticket_promedio = (
        _money(ingreso_ventas / cantidad_documentos) if cantidad_documentos else Decimal('0.00')
    )

    return {
        'ingreso_ventas': ingreso_ventas,
        'por_verificar': {'monto': por_verificar_monto, 'cantidad': por_verificar_cantidad},
        'devoluciones': devoluciones,
        'ingreso_neto': ingreso_neto,
        'costo': costo,
        'utilidad_bruta': utilidad_bruta,
        'pct_ventas_con_costo': pct_ventas_con_costo,
        'productos_vendidos_sin_costo': productos_vendidos_sin_costo,
        'envio': Decimal('0.00'),
        'cantidad_documentos': cantidad_documentos,
        'ticket_promedio': ticket_promedio,
        'ventas_por_periodo': _agrupar_por_periodo(verificadas),
        'ventas_por_producto': _agrupar_por_producto(verificadas),
        'ventas_por_variante': _agrupar_por_variante(verificadas),
        'ventas_por_metodo_pago': _agrupar_por_metodo_pago(verificadas),
    }

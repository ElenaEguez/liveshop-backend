from decimal import Decimal

from django.conf import settings
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from vendors.permissions import VendorScopedMixin, get_role_for_user

from .models import Category, DescuentoPrecio, Product
from .pricing import _precio_base, canal_web_habilitado, mensaje_promocion_en_cero
from .promociones_serializers import DescuentoPrecioSerializer


class DescuentoPrecioViewSet(VendorScopedMixin, viewsets.ModelViewSet):
    """
    CRUD de promociones de precio del vendor (objetivo 2B-B).
    GET/POST   /api/v1/promociones/
    GET/PATCH/DELETE /api/v1/promociones/{id}/
    POST       /api/v1/promociones/vista_previa/
    """
    serializer_class = DescuentoPrecioSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            self._check_perm_products()

    def _puede_cambiar(self) -> bool:
        user = self.request.user
        if hasattr(user, 'vendor_profile'):
            return True
        role = get_role_for_user(user)
        return bool(role is not None and getattr(role, 'perm_products', False))

    def _check_perm_products(self):
        if not self._puede_cambiar():
            raise PermissionDenied('Su rol no permite administrar promociones.')

    def get_queryset(self):
        return (
            DescuentoPrecio.objects.filter(vendor=self.vendor)
            .prefetch_related('productos', 'categorias')
            .order_by('-created_at')
        )

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['vendor'] = self.vendor
        return ctx

    def perform_create(self, serializer):
        serializer.save(vendor=self.vendor)

    @action(detail=False, methods=['get', 'patch'], url_path='config')
    def config(self, request):
        """
        GET: estado del canal web. PATCH {tienda_habilitada}: interruptor de la
        tienda. Escribir exige ser el dueño o tener perm_products (initial()).
        """
        if request.method == 'PATCH':
            campo = serializers.BooleanField()
            try:
                valor = campo.run_validation(
                    request.data.get('tienda_habilitada', serializers.empty)
                )
            except serializers.ValidationError as exc:
                return Response({'tienda_habilitada': exc.detail}, status=400)
            self.vendor.promociones_web_habilitadas = valor
            self.vendor.save(update_fields=['promociones_web_habilitadas'])
        return Response({
            'canal_web_habilitado': canal_web_habilitado(self.vendor),
            'tienda_habilitada': self.vendor.promociones_web_habilitadas,
            'servidor_habilitado': settings.PROMOCIONES_WEB_HABILITADAS,
            'puede_cambiar': self._puede_cambiar(),
        })

    @action(detail=False, methods=['post'], url_path='vista-previa')
    def vista_previa(self, request):
        """
        Vista previa SIN guardar: productos afectados y ejemplos antes/después
        para el tipo/valor/productos/categorias que el formulario tiene en pantalla.
        """
        tipo = request.data.get('tipo')
        valor_raw = request.data.get('valor')
        productos_ids = request.data.get('productos') or []
        categorias_ids = request.data.get('categorias') or []

        if tipo not in ('porcentaje', 'monto'):
            return Response({'error': 'tipo inválido.'}, status=400)
        try:
            valor = Decimal(str(valor_raw))
        except Exception:
            return Response({'error': 'valor inválido.'}, status=400)
        if valor <= 0:
            return Response({'error': 'valor fuera de rango.'}, status=400)

        productos_directos = Product.objects.filter(
            vendor=self.vendor, id__in=productos_ids,
        )
        categoria_ids_expandidos = set(categorias_ids)
        if categorias_ids:
            hijos = Category.objects.filter(
                vendor=self.vendor, parent_id__in=categorias_ids,
            ).values_list('id', flat=True)
            categoria_ids_expandidos.update(hijos)

        productos_afectados = Product.objects.filter(vendor=self.vendor).filter(
            models_q_productos_o_categoria(productos_ids, categoria_ids_expandidos)
        ).distinct()

        mensaje = mensaje_promocion_en_cero(tipo, valor, productos_afectados)
        if mensaje:
            return Response({'error': mensaje}, status=400)

        total = productos_afectados.count()
        ejemplos = []
        for producto in productos_afectados[:5]:
            precio_base = _precio_base(producto, None)
            if tipo == 'porcentaje':
                descuento = precio_base * valor / 100
            else:
                descuento = valor
            descuento = min(descuento, precio_base)
            precio_final = max(precio_base - descuento, Decimal('0.00'))
            ejemplos.append({
                'producto_id': producto.id,
                'producto': producto.name,
                'precio_antes': str(precio_base),
                'precio_despues': str(precio_final.quantize(Decimal('0.01'))),
            })

        return Response({
            'productos_afectados': total,
            'ejemplos': ejemplos,
        })


def models_q_productos_o_categoria(productos_ids, categoria_ids):
    from django.db.models import Q
    return Q(id__in=productos_ids) | Q(category_id__in=categoria_ids)

import json
import logging
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
from rest_framework import generics, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from django.db.models import Q, Sum, Min, Count, Prefetch
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from .models import Category, Product, ProductImage, Inventory, ProductVariant
from vendors.permissions import get_vendor_for_user
from vendors.models import Almacen
from .serializers import (
    CategorySerializer, CategoryWithSubcategoriesSerializer,
    ProductSerializer, InventorySerializer, InventoryAggregatedSerializer, ProductVariantSerializer,
)


class CategoryPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50


class CategoryViewSet(viewsets.ModelViewSet):
    serializer_class = CategorySerializer
    permission_classes = [IsAuthenticated]
    pagination_class = CategoryPagination

    def get_queryset(self):
        vendor = get_vendor_for_user(self.request.user)
        if vendor is None:
            return Category.objects.none()
        qs = Category.objects.filter(vendor=vendor).order_by('-created_at')
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(name__icontains=search)
        return qs

    def perform_create(self, serializer):
        vendor = get_vendor_for_user(self.request.user)
        if not vendor:
            raise ValidationError({'vendor': 'Sin perfil de vendedor asociado.'})
        serializer.save(vendor=vendor)

    def perform_destroy(self, instance):
        if instance.products.exists():
            raise ValidationError({
                'detail': 'No se puede eliminar: la categoría tiene productos asociados.',
            })
        super().perform_destroy(instance)


class ProductListPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


class ProductViewSet(viewsets.ModelViewSet):
    MAX_IMAGES = 3
    serializer_class = ProductSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = ProductListPagination
    ordering = ['-created_at']

    def get_queryset(self):
        vendor = get_vendor_for_user(self.request.user)
        if not vendor:
            return Product.objects.none()
        qs = Product.objects.filter(vendor=vendor)
        canal = (self.request.query_params.get('canal') or '').strip().lower()
        if canal == 'live':
            qs = qs.filter(is_active_live=True)
        elif canal in ('pos', 'tienda'):
            qs = qs.filter(is_active_pos=True)
        elif canal == 'web':
            qs = qs.filter(is_active_web=True)


        # Manual search to support both ?search= and ?q=
        search = self.request.query_params.get('search') or self.request.query_params.get('q')
        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(description__icontains=search) |
                Q(internal_code__icontains=search) |
                Q(barcode__icontains=search)
            )

        # Category filter
        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category_id=category)

        # Active status filter
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ('true', '1', 'yes'))

        # Filter by variant talla
        talla = (self.request.query_params.get('talla') or '').strip()
        if talla:
            qs = qs.filter(
                Q(variant_objects__talla__iexact=talla, variant_objects__is_active=True) |
                Q(variants__icontains=f'"size": "{talla}"') |
                Q(variants__icontains=f'"talla": "{talla}"')
            ).distinct()

        # Filter by variant color
        color = (self.request.query_params.get('color') or '').strip()
        if color:
            qs = qs.filter(
                Q(variant_objects__color__icontains=color, variant_objects__is_active=True) |
                Q(variants__icontains=f'"color": "{color}"')
            ).distinct()

        return qs.select_related('category', 'vendor').prefetch_related(
            Prefetch(
                'variant_objects',
                queryset=ProductVariant.objects.filter(is_active=True).select_related('product'),
            ),
            Prefetch(
                'inventories',
                queryset=Inventory.objects.filter(is_active=True).select_related('almacen'),
            ),
            'images',
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        instance = args[0] if args else kwargs.get('instance')
        if instance is not None:
            from .inventory_stock import bulk_stock_real
            productos = [instance] if isinstance(instance, Product) else list(instance)
            serializer.context['stock_real_bulk'] = bulk_stock_real([p.id for p in productos])
        return serializer

    def _parse_variants(self, request):
        variants_raw = request.data.get('variants', '[]')
        if isinstance(variants_raw, str):
            try:
                return json.loads(variants_raw)
            except (json.JSONDecodeError, TypeError):
                return []
        return variants_raw if isinstance(variants_raw, list) else []

    def _parse_inventory_distribution(self, request):
        raw = request.data.get('inventory_distribution', '[]')
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                parsed = []
        else:
            parsed = raw if isinstance(raw, list) else []

        out = []
        seen_almacenes = set()
        for row in parsed:
            if not isinstance(row, dict):
                continue
            almacen_id = row.get('almacen_id')
            qty_raw = row.get('quantity', 0)
            try:
                qty = int(qty_raw)
            except (TypeError, ValueError):
                qty = 0
            if almacen_id in (None, '', 'null'):
                normalized_almacen = None
            else:
                try:
                    normalized_almacen = int(almacen_id)
                except (TypeError, ValueError):
                    raise ValidationError({'inventory_distribution': f'Almacén inválido: {almacen_id}.'})
            if normalized_almacen is not None:
                if normalized_almacen in seen_almacenes:
                    raise ValidationError({'inventory_distribution': 'No puedes repetir el mismo almacén en más de una fila.'})
                seen_almacenes.add(normalized_almacen)
            out.append({'almacen_id': normalized_almacen, 'quantity': max(qty, 0)})
        return out

    def _validate_stock_consistency(self, request, *, variants, distribution):
        stock_raw = request.data.get('stock', 0)
        try:
            stock_total = int(stock_raw)
        except (TypeError, ValueError):
            stock_total = 0

        if variants:
            variant_sum = 0
            for v in variants:
                if not isinstance(v, dict):
                    continue
                try:
                    variant_sum += int(v.get('stock', 0))
                except (TypeError, ValueError):
                    pass
            if variant_sum != stock_total:
                raise ValidationError({'variants': f'La suma de variantes ({variant_sum}) debe ser igual al stock total ({stock_total}).'})

        if distribution:
            dist_sum = sum(int(r.get('quantity', 0)) for r in distribution)
            if dist_sum != stock_total:
                raise ValidationError({'inventory_distribution': f'La suma distribuida ({dist_sum}) debe ser igual al stock total ({stock_total}).'})

    def _almacen_principal_vendor(self, vendor):
        """
        # MODO SIMPLE - almacén de la sucursal principal del vendor.
        """
        from vendors.models import Sucursal, Almacen
        sucursal = (
            Sucursal.objects.filter(vendor=vendor, activa=True)
            .order_by('-es_principal', 'id')
            .first()
        )
        if not sucursal:
            return None
        return (
            Almacen.objects.filter(sucursal=sucursal, activo=True)
            .order_by('id')
            .first()
        )

    def _sync_inventory_modo_simple(self, product, vendor, variants):
        """
        # MODO SIMPLE - crea Inventory básico sin kardex de entrada.
        # Solo para vendors con modo_simple=True.
        # NUNCA llamar para Gaia ni vendors con modo_simple=False.
        """
        almacen = self._almacen_principal_vendor(vendor)
        stock_total = int(product.stock or 0)

        inv, created = Inventory.objects.get_or_create(
            product=product,
            almacen=almacen,
            defaults={
                'quantity': stock_total,
                'reserved_quantity': 0,
                'is_active': True,
            }
        )
        if not created:
            inv.quantity = stock_total
            inv.is_active = True
            inv.save(update_fields=['quantity', 'is_active', 'updated_at'])

        active_variants = list(
            ProductVariant.objects.filter(
                product=product, is_active=True
            )
        )
        if active_variants and stock_total > 0:
            per = stock_total // len(active_variants)
            remainder = stock_total - per * len(active_variants)
            for i, pv in enumerate(active_variants):
                pv.stock_extra = per + (remainder if i == 0 else 0)
                pv.save(update_fields=['stock_extra'])

    def _sync_inventory_distribution(self, product, vendor, distribution):
        if not distribution:
            inv, _ = Inventory.objects.get_or_create(
                product=product,
                almacen=None,
                defaults={'quantity': product.stock}
            )
            inv.quantity = product.stock
            inv.is_active = True
            inv.save(update_fields=['quantity', 'is_active'])
            return

        desired = {}
        for row in distribution:
            almacen_id = row.get('almacen_id')
            qty = int(row.get('quantity', 0))
            if almacen_id is not None:
                almacen = Almacen.objects.filter(id=almacen_id, sucursal__vendor=vendor, activo=True).first()
                if not almacen:
                    raise ValidationError({'inventory_distribution': f'Almacén inválido: {almacen_id}.'})
            desired[almacen_id] = desired.get(almacen_id, 0) + qty

        existing = list(product.inventories.all())
        existing_map = {(inv.almacen_id): inv for inv in existing}

        for almacen_id, qty in desired.items():
            inv = existing_map.get(almacen_id)
            if inv is None:
                inv = Inventory(product=product, almacen_id=almacen_id, reserved_quantity=0)
            if inv.reserved_quantity and qty < inv.reserved_quantity:
                raise ValidationError({'inventory_distribution': f'No puedes asignar menos de {inv.reserved_quantity} unidades en almacén {almacen_id or "sin almacén"}.'})
            inv.quantity = qty
            inv.is_active = True
            inv.save()

        desired_ids = set(desired.keys())
        for inv in existing:
            if inv.almacen_id in desired_ids:
                continue
            if inv.reserved_quantity and inv.reserved_quantity > 0:
                raise ValidationError({'inventory_distribution': f'No se puede quitar almacén {inv.almacen_id or "sin almacén"} porque tiene reserva activa.'})
            inv.quantity = 0
            inv.is_active = False
            inv.save(update_fields=['quantity', 'is_active'])

    def _normalize_keep_images(self, raw_keep):
        if not raw_keep:
            return set()
        if isinstance(raw_keep, str):
            try:
                raw_keep = json.loads(raw_keep)
            except (json.JSONDecodeError, TypeError):
                raw_keep = []
        if not isinstance(raw_keep, list):
            return set()
        normalized = set()
        for item in raw_keep:
            if not item:
                continue
            val = str(item).strip()
            if not val:
                continue
            parsed = urlparse(val)
            normalized.add(parsed.path or val)
        return normalized

    def _sync_existing_images_on_update(self, product, request):
        if 'keep_images' not in request.data:
            return
        keep_paths = self._normalize_keep_images(request.data.get('keep_images'))
        for img in product.images.all():
            current = img.image.url if img.image else ''
            if current not in keep_paths and urlparse(current).path not in keep_paths:
                img.delete()

    def _validate_images_limit(self, product, request, *, is_update=False):
        incoming_count = len(request.FILES.getlist('images'))
        if not is_update:
            if incoming_count > self.MAX_IMAGES:
                raise ValidationError({'images': f'Máximo {self.MAX_IMAGES} imágenes por producto.'})
            return
        has_keep_images = 'keep_images' in request.data
        keep_paths = self._normalize_keep_images(request.data.get('keep_images'))
        if has_keep_images:
            existing_kept = 0
            for img in product.images.all():
                current = img.image.url if img.image else ''
                if current in keep_paths or urlparse(current).path in keep_paths:
                    existing_kept += 1
        else:
            existing_kept = product.images.count()
        if existing_kept + incoming_count > self.MAX_IMAGES:
            raise ValidationError({'images': f'Máximo {self.MAX_IMAGES} imágenes por producto.'})

    def _save_images(self, product, request):
        for image in request.FILES.getlist('images'):
            ProductImage.objects.create(product=product, image=image)

    @staticmethod
    def _variant_key(talla: str, color: str) -> tuple[str, str]:
        return ((talla or '').strip().lower(), (color or '').strip().lower())

    def _normalize_variant_row(self, raw) -> dict | None:
        if not isinstance(raw, dict):
            return None
        talla = (raw.get('size') or raw.get('talla') or '').strip()
        color = (raw.get('color') or '').strip()
        if not talla and not color:
            return None
        color_hex = (raw.get('color_hex') or '').strip()
        stock_int = None
        if 'stock' in raw or 'stock_extra' in raw:
            stock_raw = raw.get('stock', raw.get('stock_extra', 0))
            try:
                stock_int = max(int(stock_raw), 0)
            except (TypeError, ValueError):
                stock_int = 0
        return {
            'talla': talla,
            'color': color,
            'color_hex': color_hex,
            'stock_int': stock_int,
        }

    def _sync_variant_objects(self, product, variants, *, is_create: bool = False):
        if not isinstance(variants, list):
            variants = []

        rows = []
        for item in variants:
            row = self._normalize_variant_row(item)
            if row:
                rows.append(row)

        if is_create:
            for row in rows:
                stock_val = row['stock_int'] if row['stock_int'] is not None else 0
                if stock_val > 0:
                    logger.warning(
                        f'[STOCK] Variante {row["talla"]}/{row["color"]} '
                        f'producto_id={product.id}: '
                        f'stock_extra={stock_val} seteado desde formulario '
                        f'sin Inventory. Ejecutar sync_legacy_stock para sincronizar.'
                    )
                ProductVariant.objects.create(
                    product=product,
                    talla=row['talla'],
                    color=row['color'],
                    color_hex=row['color_hex'],
                    stock_extra=stock_val,
                    is_active=True,
                )
            return

        desired = {
            self._variant_key(row['talla'], row['color']): row
            for row in rows
        }
        existing = list(ProductVariant.objects.filter(product=product))
        existing_by_key = {
            self._variant_key(pv.talla, pv.color): pv for pv in existing
        }

        for key, row in desired.items():
            pv = existing_by_key.get(key)
            if pv:
                pv.color_hex = row['color_hex']
                pv.is_active = True
                update_fields = ['color_hex', 'is_active']
                if row['stock_int'] is not None:
                    pv.stock_extra = row['stock_int']
                    update_fields.append('stock_extra')
                    if pv.stock_extra > 0:
                        logger.warning(
                            f'[STOCK] Variante {pv.talla}/{pv.color} '
                            f'producto_id={pv.product_id}: '
                            f'stock_extra={pv.stock_extra} seteado desde formulario '
                            f'sin Inventory. Ejecutar sync_legacy_stock para sincronizar.'
                        )
                pv.save(update_fields=update_fields)
            else:
                stock_val = row['stock_int'] if row['stock_int'] is not None else 0
                if stock_val > 0:
                    logger.warning(
                        f'[STOCK] Variante {row["talla"]}/{row["color"]} '
                        f'producto_id={product.id}: '
                        f'stock_extra={stock_val} seteado desde formulario '
                        f'sin Inventory. Ejecutar sync_legacy_stock para sincronizar.'
                    )
                ProductVariant.objects.create(
                    product=product,
                    talla=row['talla'],
                    color=row['color'],
                    color_hex=row['color_hex'],
                    stock_extra=stock_val,
                    is_active=True,
                )

        blocked_labels = []
        for key, pv in existing_by_key.items():
            if key in desired:
                continue
            try:
                pv.delete()
            except ProtectedError:
                label = ' / '.join(p for p in [pv.talla, pv.color] if p) or 'sin talla/color'
                blocked_labels.append(label)

        if blocked_labels:
            raise ValidationError({
                'variants': (
                    'No se pueden quitar variantes usadas en compras, transferencias o conteos: '
                    + ', '.join(blocked_labels)
                ),
            })

    def _parse_stock(self, request) -> int:
        raw = request.data.get('stock', 0)
        try:
            return max(int(raw), 0)
        except (TypeError, ValueError):
            return 0

    def perform_create(self, serializer):
        vendor = get_vendor_for_user(self.request.user)
        if not vendor:
            raise ValidationError({'detail': 'Sin perfil de vendedor asociado.'})
        variants = self._parse_variants(self.request)
        distribution = self._parse_inventory_distribution(self.request)
        if not getattr(vendor, 'modo_simple', False):
            self._validate_stock_consistency(self.request, variants=variants, distribution=distribution)
        self._validate_images_limit(None, self.request, is_update=False)
        product = serializer.save(
            vendor=vendor,
            stock=self._parse_stock(self.request),
            variants=variants,
        )
        self._save_images(product, self.request)
        self._sync_variant_objects(product, variants, is_create=True)

        # MODO SIMPLE - bifurcación según tipo de vendor
        if getattr(vendor, 'modo_simple', False):
            # Vendedor simple: inventario directo sin compras ni kardex entrada
            parsed_stock = self._parse_stock(self.request)
            if product.stock != parsed_stock:
                product.stock = parsed_stock
                product.save(update_fields=['stock'])
            self._sync_inventory_modo_simple(product, vendor, variants)
        else:
            # Flujo completo (Gaia): código original intacto
            self._sync_inventory_distribution(product, vendor, distribution)

    def perform_update(self, serializer):
        current = self.get_object()
        self._validate_images_limit(current, self.request, is_update=True)
        variants = self._parse_variants(self.request)
        has_distribution_payload = 'inventory_distribution' in self.request.data
        distribution = self._parse_inventory_distribution(self.request) if has_distribution_payload else []
        if has_distribution_payload:
            self._validate_stock_consistency(self.request, variants=variants, distribution=distribution)
        product = serializer.save(variants=variants)
        self._sync_existing_images_on_update(product, self.request)
        self._save_images(product, self.request)
        self._sync_variant_objects(product, variants, is_create=False)
        vendor = get_vendor_for_user(self.request.user)
        if has_distribution_payload:
            self._sync_inventory_distribution(product, vendor, distribution)

    def perform_destroy(self, instance):
        from payments.models import VentaPOSItem
        if VentaPOSItem.objects.filter(product=instance).exists():
            raise ValidationError({
                'detail': 'No se puede eliminar: el producto tiene ventas registradas.',
            })
        try:
            super().perform_destroy(instance)
        except ProtectedError:
            raise ValidationError({
                'detail': (
                    'No se puede eliminar: el producto está vinculado a compras, '
                    'transferencias, conteos u otros movimientos.'
                ),
            }) from None

    @action(detail=True, methods=['get'], url_path='variantes')
    def variantes(self, request, pk=None):
        product = self.get_object()
        variants = ProductVariant.objects.filter(
            product=product, is_active=True
        ).order_by('talla', 'color')
        serializer = ProductVariantSerializer(variants, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='variantes/tallas')
    def variantes_tallas(self, request, pk=None):
        product = self.get_object()
        tallas = (
            ProductVariant.objects.filter(product=product, is_active=True)
            .exclude(talla='')
            .values_list('talla', flat=True)
            .distinct()
            .order_by('talla')
        )
        return Response({'tallas': list(tallas)})

    @action(detail=True, methods=['get'], url_path='variantes/colores')
    def variantes_colores(self, request, pk=None):
        product = self.get_object()
        talla = request.query_params.get('talla')
        qs = ProductVariant.objects.filter(product=product, is_active=True)
        if talla:
            qs = qs.filter(talla=talla)
        colores = qs.exclude(color='').order_by('color').values(
            'id', 'color', 'color_hex', 'stock_extra'
        )
        return Response({'colores': list(colores)})

    @action(detail=False, methods=['get'], url_path='variant-options')
    def variant_options(self, request):
        """Return all distinct tallas and colors across vendor's products."""
        vendor = get_vendor_for_user(request.user)
        if not vendor:
            return Response({'tallas': [], 'colors': []})

        # From ProductVariant model objects
        pv_qs = ProductVariant.objects.filter(
            product__vendor=vendor, is_active=True
        )
        tallas_set = set(
            pv_qs.exclude(talla='').values_list('talla', flat=True)
        )
        colors_set = set(
            pv_qs.exclude(color='').values_list('color', flat=True)
        )

        # Also extract from legacy JSONField `variants` on Product
        products_with_json = Product.objects.filter(vendor=vendor, is_active=True).exclude(variants=[])
        for product in products_with_json:
            if not isinstance(product.variants, list):
                continue
            for v in product.variants:
                if not isinstance(v, dict):
                    continue
                size = v.get('size') or v.get('talla') or ''
                color = v.get('color') or ''
                if size:
                    tallas_set.add(str(size).strip())
                if color:
                    colors_set.add(str(color).strip())

        tallas = sorted(t for t in tallas_set if t)
        colors = sorted(c for c in colors_set if c)
        return Response({'tallas': tallas, 'colors': colors})


class InventoryListPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class InventoryViewSet(viewsets.ModelViewSet):
    serializer_class = InventorySerializer
    permission_classes = [IsAuthenticated]
    pagination_class = InventoryListPagination

    def get_queryset(self):
        vendor = get_vendor_for_user(self.request.user)
        if not vendor:
            return Inventory.objects.none()
        qs = Inventory.objects.filter(product__vendor=vendor)
        almacen_id = self.request.query_params.get('almacen_id')
        sucursal_id = self.request.query_params.get('sucursal_id')
        product_id = self.request.query_params.get('product_id')
        category_id = self.request.query_params.get('category')
        search = self.request.query_params.get('search', '').strip()
        talla = self.request.query_params.get('talla', '').strip()
        color = self.request.query_params.get('color', '').strip()
        sin_costo = self.request.query_params.get('sin_costo') in ('1', 'true', 'yes')

        if almacen_id:
            qs = qs.filter(almacen_id=almacen_id)
        if sucursal_id:
            try:
                qs = qs.filter(almacen__sucursal_id=int(sucursal_id))
            except (TypeError, ValueError):
                pass
        if product_id:
            qs = qs.filter(product_id=product_id)
        if category_id:
            qs = qs.filter(product__category_id=category_id)
        if search:
            qs = qs.filter(
                Q(product__name__icontains=search) |
                Q(product__internal_code__icontains=search) |
                Q(product__barcode__icontains=search)
            )
        if talla:
            qs = qs.filter(
                Q(product__variant_objects__talla__iexact=talla, product__variant_objects__is_active=True) |
                Q(product__variants__icontains=f'"size": "{talla}"') |
                Q(product__variants__icontains=f'"talla": "{talla}"')
            ).distinct()
        if color:
            qs = qs.filter(
                Q(product__variant_objects__color__icontains=color, product__variant_objects__is_active=True) |
                Q(product__variants__icontains=f'"color": "{color}"')
            ).distinct()
        if sin_costo:
            # Falla 10 (auditoría): lotes con stock pero sin costo de compra cargado.
            qs = qs.filter(quantity__gt=0).filter(
                Q(purchase_cost__isnull=True) | Q(purchase_cost=0)
            )

        return qs

    def list(self, request, *args, **kwargs):
        from .inventory_stock import apply_stock_to_inventory_row, bulk_variant_stock_breakdown

        almacen_id = request.query_params.get('almacen_id')
        almacen_id_int = int(almacen_id) if almacen_id else None
        sucursal_id_int = None
        sucursal_id = request.query_params.get('sucursal_id')
        if sucursal_id and not almacen_id_int:
            try:
                sucursal_id_int = int(sucursal_id)
            except (TypeError, ValueError):
                sucursal_id_int = None

        qs = self.filter_queryset(self.get_queryset())
        agg_qs = (
            qs.values('product_id')
            .annotate(
                quantity=Sum('quantity'),
                reserved_quantity=Sum('reserved_quantity'),
                id=Min('id'),
                purchase_cost=Min('purchase_cost'),
                almacen_id_agg=Min('almacen_id'),
                almacen_nombre=Min('almacen__nombre'),
                sucursal_nombre=Min('almacen__sucursal__nombre'),
                num_almacenes=Count('almacen_id', distinct=True),
                product_name=Min('product__name'),
                product_price=Min('product__price'),
                low_stock_alert=Min('low_stock_alert'),
            )
            .order_by('product_name')
        )

        page = self.paginate_queryset(agg_qs)
        iterable = list(page if page is not None else agg_qs)

        product_ids = [row['product_id'] for row in iterable]
        stock_map = bulk_variant_stock_breakdown(
            product_ids,
            almacen_id_int,
            sucursal_id_int,
        )

        rows = []
        for row in iterable:
            q = int(row['quantity'] or 0)
            r = int(row['reserved_quantity'] or 0)
            low_alert = int(row['low_stock_alert'] or 5)
            item = {
                'id': row['id'],
                'product': row['product_id'],
                'product_name': row['product_name'],
                'product_price': row['product_price'],
                'quantity': q,
                'reserved_quantity': r,
                'available_quantity': max(0, q - r),
                'purchase_cost': row['purchase_cost'],
                'almacen': almacen_id_int if almacen_id_int else row['almacen_id_agg'],
                'almacen_nombre': (
                    row.get('almacen_nombre')
                    if almacen_id_int or int(row.get('num_almacenes') or 0) <= 1
                    else None
                ),
                'sucursal_nombre': (
                    row.get('sucursal_nombre')
                    if almacen_id_int or int(row.get('num_almacenes') or 0) <= 1
                    else None
                ),
                'is_active': True,
                'low_stock_alert': low_alert,
                'created_at': None,
                'updated_at': None,
                'variante': None,
            }
            stock = stock_map.get(
                row['product_id'],
                {
                    'disponible_total': 0,
                    'variantes': [],
                    'sin_asignar_variante': 0,
                    'inventario_disponible': 0,
                    'stock_scope': 'global',
                },
            )
            apply_stock_to_inventory_row(item, stock)
            variante_id = request.query_params.get('variante_id')
            if variante_id:
                try:
                    vid = int(variante_id)
                    for v in item.get('variantes') or []:
                        if v.get('id') == vid:
                            disp = int(v.get('disponible') or 0)
                            item['available_quantity'] = disp
                            item['inventario_disponible'] = disp
                            break
                except (TypeError, ValueError):
                    pass
            rows.append(item)

        ser = InventoryAggregatedSerializer(rows, many=True)
        if page is not None:
            return self.get_paginated_response(ser.data)
        return Response(ser.data)


class InventoryAdjustView(APIView):
    """
    Ajusta el stock de un registro Inventory.
    PATCH body: { "cantidad": <int>, "nota": "<str>" }
    cantidad positivo = entrada, negativo = salida.
    Crea KardexMovimiento automáticamente.
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        from products.stock_service import StockError, apply_stock_delta, product_has_variants

        vendor = get_vendor_for_user(request.user)
        if not vendor:
            return Response({'error': 'Sin perfil de vendedor asociado.'}, status=403)

        inv = get_object_or_404(
            Inventory.objects.select_related('product', 'almacen'),
            pk=pk,
            product__vendor=vendor,
        )

        if product_has_variants(inv.product_id):
            return Response(
                {
                    'error': (
                        'Este producto tiene variantes. '
                        'Ajuste el stock por variante (talla/color).'
                    ),
                },
                status=400,
            )

        cantidad = request.data.get('cantidad', 0)
        nota = request.data.get('nota', 'Ajuste manual')

        try:
            cantidad = int(cantidad)
        except (ValueError, TypeError):
            return Response({'error': 'cantidad debe ser un número entero'}, status=400)

        if cantidad == 0:
            return Response({'error': 'cantidad no puede ser 0'}, status=400)

        try:
            result = apply_stock_delta(
                product=inv.product,
                almacen=inv.almacen,
                delta=cantidad,
                variant=None,
                usuario=request.user,
                motivo='ajuste_manual',
                documento_ref=f'AJUSTE-{inv.id}',
                notas=nota,
            )
        except StockError as exc:
            return Response({'error': str(exc)}, status=400)

        inv.refresh_from_db()
        return Response({
            'ok': True,
            'inventory_id': inv.id,
            'producto': inv.product.name,
            'stock_anterior': result['stock_anterior'] if result else inv.quantity,
            'stock_nuevo': inv.quantity,
            'cantidad': cantidad,
        })


class VariantStockAdjustView(APIView):
    """
    Ajusta stock_extra de una ProductVariant.
    PATCH body: { "cantidad": <int>, "nota": "<str>" }
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        from products.stock_service import StockError, apply_stock_delta

        vendor = get_vendor_for_user(request.user)
        if not vendor:
            return Response({'error': 'Sin perfil de vendedor asociado.'}, status=403)

        variante = get_object_or_404(
            ProductVariant.objects.select_related('product'),
            pk=pk,
            product__vendor=vendor,
        )

        cantidad = request.data.get('cantidad', 0)
        nota = request.data.get('nota', 'Ajuste manual')
        almacen_id = request.data.get('almacen_id')

        try:
            cantidad = int(cantidad)
        except (ValueError, TypeError):
            return Response({'error': 'cantidad debe ser un número entero'}, status=400)

        if cantidad == 0:
            return Response({'error': 'cantidad no puede ser 0'}, status=400)

        almacen = None
        if almacen_id:
            almacen = get_object_or_404(
                Almacen,
                pk=almacen_id,
                sucursal__vendor=variante.product.vendor,
            )
        else:
            inv = Inventory.objects.filter(
                product=variante.product, is_active=True,
            ).select_related('almacen').first()
            almacen = inv.almacen if inv else None

        if not almacen:
            return Response(
                {'error': 'Indique almacen_id o cree inventario para el producto.'},
                status=400,
            )

        stock_anterior = variante.stock_extra
        try:
            apply_stock_delta(
                product=variante.product,
                almacen=almacen,
                delta=cantidad,
                variant=variante,
                usuario=request.user,
                motivo='ajuste_manual',
                documento_ref=f'AJUSTE-VAR-{variante.id}',
                notas=nota,
            )
        except StockError as exc:
            return Response({'error': str(exc)}, status=400)

        variante.refresh_from_db()
        return Response({
            'ok': True,
            'variante_id': variante.id,
            'talla': variante.talla,
            'color': variante.color,
            'stock_anterior': stock_anterior,
            'stock_nuevo': variante.stock_extra,
        })


class PublicCategoryListView(generics.ListAPIView):
    """
    Endpoint público: /api/public/{vendor_slug}/categories/
    Retorna solo categorías raíz (parent=None) con sus subcategorías anidadas.
    """
    serializer_class = CategoryWithSubcategoriesSerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        vendor_slug = self.kwargs['vendor_slug']
        return (
            Category.objects.filter(
                vendor__slug=vendor_slug,
                parent=None,
                is_active=True,
            )
            .prefetch_related('subcategories')
            .order_by('order', 'name')
        )

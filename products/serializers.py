import json
import logging
from decimal import Decimal

from rest_framework import serializers

logger = logging.getLogger(__name__)
from django.utils.text import slugify
from config.request_utils import secure_absolute_uri
from .barcode_utils import is_valid_ean13, normalize_barcode_value
from .models import Category, Product, ProductImage, Inventory, ProductVariant
from .price_service import sincronizar_lotes
from vendors.models import KardexMovimiento
from vendors.permissions import get_vendor_for_user


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = '__all__'
        # vendor is injected by CategoryViewSet.perform_create/perform_update — never from client
        read_only_fields = ['created_at', 'vendor', 'slug']

    def _build_unique_slug(self, *, name, vendor, instance=None):
        base_slug = slugify((name or '').strip()) or 'categoria'
        candidate = base_slug
        suffix = 2

        while True:
            qs = Category.objects.filter(vendor=vendor, slug=candidate)
            if instance is not None:
                qs = qs.exclude(pk=instance.pk)
            if not qs.exists():
                return candidate
            candidate = f'{base_slug}-{suffix}'
            suffix += 1

    def create(self, validated_data):
        # vendor is passed in by the ViewSet via serializer.save(vendor=...)
        if not (validated_data.get('slug') or '').strip():
            validated_data['slug'] = self._build_unique_slug(
                name=validated_data.get('name', ''),
                vendor=validated_data.get('vendor'),
            )
        return super().create(validated_data)

    def update(self, instance, validated_data):
        vendor = instance.vendor
        incoming_slug = (validated_data.get('slug') or '').strip()
        incoming_name = (validated_data.get('name') or instance.name or '').strip()

        if not incoming_slug:
            validated_data['slug'] = self._build_unique_slug(
                name=incoming_name,
                vendor=vendor,
                instance=instance,
            )

        return super().update(instance, validated_data)


class ProductSerializer(serializers.ModelSerializer):
    images = serializers.SerializerMethodField()
    vendor = serializers.PrimaryKeyRelatedField(read_only=True)
    variantes = serializers.SerializerMethodField()
    stock_disponible = serializers.SerializerMethodField()
    stock_real = serializers.SerializerMethodField()
    # Falla 11 (auditoría): "stock" dejó de ser la columna Product.stock
    # (desactualizada); ahora es el mismo cálculo que stock_real. Solo
    # lectura, no se escribe nada — la columna sigue existiendo tal cual.
    stock = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'description', 'price', 'stock', 'stock_disponible', 'stock_real', 'category',
            'is_active', 'variants', 'variantes', 'images', 'vendor',
            'barcode', 'internal_code', 'sell_by',
            'is_active_live', 'is_active_pos', 'is_active_web',
            'web_is_bestseller', 'web_is_new', 'compare_at_price',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'vendor', 'images', 'variants', 'variantes', 'stock_disponible', 'stock_real',
            'stock', 'created_at', 'updated_at',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self._price_obligatorio():
            price_field = self.fields.get('price')
            if price_field is not None:
                price_field.required = False
                price_field.allow_null = True

    def _vendor_from_context(self):
        request = self.context.get('request')
        if request is None or not getattr(request, 'user', None):
            return None
        return get_vendor_for_user(request.user)

    def _precio_editable(self):
        vendor = self._vendor_from_context()
        if vendor is None:
            return True
        return getattr(vendor, 'precio_editable', True)

    def _modo_simple(self):
        vendor = self._vendor_from_context()
        if vendor is None:
            return False
        return getattr(vendor, 'modo_simple', False)

    def _price_obligatorio(self):
        """Precio requerido solo en cuentas simples con precio editable en panel."""
        return self._modo_simple() and self._precio_editable()

    def validate_price(self, value):
        if not self._price_obligatorio() and value in (None, ''):
            return None
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if not self._price_obligatorio():
            if attrs.get('price') in (None, ''):
                attrs.pop('price', None)
        elif self.instance is None and attrs.get('price') in (None, ''):
            raise serializers.ValidationError({'price': 'Este campo es requerido.'})
        self._apply_internal_code(attrs)
        self._validate_active_requires_price(attrs)
        return attrs

    def _final_price(self, attrs):
        if 'price' in attrs:
            value = attrs['price']
            if value in (None, ''):
                return Decimal('0')
            return Decimal(str(value))
        if self.instance is not None:
            return self.instance.price if self.instance.price is not None else Decimal('0')
        return Decimal('0')

    def _final_flag(self, attrs, name, *, default_on_create=True):
        if name in attrs:
            return bool(attrs[name])
        if self.instance is not None:
            return bool(getattr(self.instance, name))
        return default_on_create

    def _validate_active_requires_price(self, attrs):
        """Activo en algún canal exige price > 0. No bloquea editar descripción de
        productos ya activos a Bs 0 (datos históricos) si no se reactivan ni se
        baja el precio.

        No aplica a vendors con precio_editable=False: su formulario no tiene
        campo precio; este se asigna al recibir compras."""
        if not self._precio_editable():
            return
        channel_flags = (
            'is_active', 'is_active_live', 'is_active_pos', 'is_active_web',
        )
        price = self._final_price(attrs)
        any_active = any(self._final_flag(attrs, name) for name in channel_flags)
        if not any_active or price > 0:
            return

        is_create = self.instance is None
        price_touched = 'price' in attrs
        activating = False
        for name in channel_flags:
            if name not in attrs:
                continue
            new_val = bool(attrs[name])
            old_val = False if is_create else bool(getattr(self.instance, name))
            if new_val and not old_val:
                activating = True
                break

        if is_create or price_touched or activating:
            raise serializers.ValidationError({
                'price': (
                    'No se puede activar un producto con precio Bs 0,00. '
                    'Cargue el precio o desactive el producto y sus canales de venta '
                    '(LiveShop, POS y Web).'
                ),
            })

    def _apply_internal_code(self, attrs):
        from .internal_code import DuplicateInternalCode, resolve_internal_code

        is_create = self.instance is None
        if not is_create and 'internal_code' not in attrs:
            return
        vendor = self.instance.vendor if self.instance is not None else self._vendor_from_context()
        if vendor is None:
            return
        raw = attrs.get('internal_code', '' if is_create else self.instance.internal_code)
        previous = None if is_create else self.instance.internal_code
        try:
            attrs['internal_code'] = resolve_internal_code(
                vendor_id=vendor.id,
                raw=raw,
                previous=previous,
                exclude_pk=None if is_create else self.instance.pk,
                is_create=is_create,
            )
        except DuplicateInternalCode as exc:
            raise serializers.ValidationError({
                'detail': str(exc),
                'internal_code': str(exc),
                'existing_product_id': exc.product.pk,
                'existing_product_name': exc.product.name,
            }) from exc

    def get_stock_disponible(self, obj):
        from .inventory_stock import variant_stock_breakdown
        return variant_stock_breakdown(obj.id)['disponible_total']

    def get_stock_real(self, obj):
        bulk = self.context.get('stock_real_bulk')
        if bulk is not None:
            return bulk.get(obj.id, 0)
        from .inventory_stock import bulk_stock_real
        return bulk_stock_real([obj.id]).get(obj.id, 0)

    def get_stock(self, obj):
        """Falla 11: mismo valor que stock_real, no la columna Product.stock."""
        return self.get_stock_real(obj)

    def get_variantes(self, obj):
        qs = obj.variant_objects.filter(is_active=True).order_by('id')
        return ProductVariantSerializer(qs, many=True).data

    def get_images(self, obj):
        request = self.context.get('request')
        return [
            secure_absolute_uri(request, img.image.url) if request else img.image.url
            for img in obj.images.all()
        ]

    def validate_barcode(self, value):
        """Vacío -> None; EAN-13 inválido o SKU se normaliza en create/update."""
        if value == '' or value is None:
            return None
        return str(value).strip()

    def _ensure_scannable_barcode(self, value, *, exclude_pk=None):
        qs = Product.objects.all()
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        return normalize_barcode_value(value, existing_products=qs)

    def create(self, validated_data):
        if validated_data.get('price') is None:
            validated_data['price'] = Decimal('0')
        validated_data['barcode'] = self._ensure_scannable_barcode(
            validated_data.get('barcode'),
        )
        return super().create(validated_data)

    def update(self, instance, validated_data):
        if 'barcode' in validated_data:
            validated_data['barcode'] = self._ensure_scannable_barcode(
                validated_data.get('barcode'),
                exclude_pk=instance.pk,
            )
        elif not is_valid_ean13(instance.barcode):
            validated_data['barcode'] = self._ensure_scannable_barcode(
                instance.barcode,
                exclude_pk=instance.pk,
            )
        precio_anterior = instance.price
        producto = super().update(instance, validated_data)
        # Solo si cambió: una edición de otros datos no pisa los lotes.
        if producto.price != precio_anterior:
            sincronizar_lotes(producto)
        return producto

    def validate_sell_by(self, value):
        """Multipart/form-data envía sell_by como JSON string."""
        if value is None or value == '':
            return []
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                raise serializers.ValidationError('Formato de "se vende por" inválido.')
            if not isinstance(parsed, list):
                raise serializers.ValidationError('sell_by debe ser una lista.')
            return parsed
        if isinstance(value, list):
            return value
        raise serializers.ValidationError('sell_by debe ser una lista.')


class InventorySerializer(serializers.ModelSerializer):
    available_quantity = serializers.ReadOnlyField()
    is_low_stock = serializers.ReadOnlyField()
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_price = serializers.DecimalField(source='product.price', read_only=True, max_digits=10, decimal_places=2)
    vendido = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Inventory
        fields = '__all__'
        # El precio de venta se fija en el producto (ver price_service).
        read_only_fields = ['precio_venta']


class InventoryAggregatedSerializer(serializers.Serializer):
    """Misma forma que InventorySerializer para listados agrupados por producto."""
    id = serializers.IntegerField()
    product = serializers.IntegerField()
    product_name = serializers.CharField()
    product_price = serializers.DecimalField(max_digits=10, decimal_places=2)
    quantity = serializers.IntegerField()
    reserved_quantity = serializers.IntegerField()
    available_quantity = serializers.IntegerField()
    purchase_cost = serializers.DecimalField(
        max_digits=10, decimal_places=2, allow_null=True, required=False,
    )
    almacen = serializers.IntegerField(allow_null=True)
    is_active = serializers.BooleanField()
    low_stock_alert = serializers.IntegerField(required=False)
    created_at = serializers.DateTimeField(allow_null=True, required=False)
    updated_at = serializers.DateTimeField(allow_null=True, required=False)
    variante = serializers.JSONField(allow_null=True, required=False)
    vendido = serializers.IntegerField(required=False, default=0)
    variantes = serializers.ListField(child=serializers.DictField(), required=False)
    sin_asignar_variante = serializers.IntegerField(required=False, default=0)
    inventario_disponible = serializers.IntegerField(required=False)
    almacen_nombre = serializers.CharField(allow_null=True, required=False)
    sucursal_nombre = serializers.CharField(allow_null=True, required=False)
    stock_scope = serializers.CharField(required=False)


class ProductVariantSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductVariant
        fields = ('id', 'talla', 'color', 'color_hex', 'sku', 'stock_extra', 'is_active')


class ProductPOSSerializer(serializers.ModelSerializer):
    """Serializer ligero para búsqueda POS."""
    stock_disponible = serializers.SerializerMethodField()
    variantes = serializers.SerializerMethodField()
    imagen_thumbnail = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = (
            'id', 'name', 'barcode', 'internal_code', 'price',
            'stock_disponible', 'sell_by', 'variantes', 'imagen_thumbnail',
        )

    def _pos_sucursal_id(self):
        request = self.context.get('request')
        if not request:
            return None
        raw = request.query_params.get('sucursal_id')
        if raw in (None, ''):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _log_pos_legacy_mismatch(self, obj):
        from .inventory_stock import inventory_disponible_sucursal
        from .stock_service import product_has_variants, sum_variant_stock

        sucursal_id = self._pos_sucursal_id()
        if sucursal_id is None or not product_has_variants(obj.id):
            return
        suma_stock_extra = sum_variant_stock(obj.id)
        if suma_stock_extra <= 0:
            return
        total_inventory = inventory_disponible_sucursal(obj.id, sucursal_id)
        if total_inventory <= 0:
            logger.warning(
                f'[POS-SYNC] Producto {obj.id} \'{obj.name}\': '
                f'stock_extra={suma_stock_extra} pero Inventory en sucursal '
                f'\'{sucursal_id}\'={total_inventory}. Posible dato legacy sin sync.'
            )

    def get_stock_disponible(self, obj):
        from .inventory_stock import variant_stock_breakdown_sucursal
        self._log_pos_legacy_mismatch(obj)
        return variant_stock_breakdown_sucursal(obj.id, self._pos_sucursal_id())['disponible_total']

    def get_imagen_thumbnail(self, obj):
        request = self.context.get('request')
        img = obj.images.first()
        if img:
            return secure_absolute_uri(request, img.image.url) if request else img.image.url
        return None

    def get_variantes(self, obj):
        from .inventory_stock import variant_stock_breakdown_sucursal
        breakdown = variant_stock_breakdown_sucursal(obj.id, self._pos_sucursal_id())
        return [
            {
                'id': v['id'],
                'talla': v['talla'],
                'color': v['color'],
                'color_hex': v['color_hex'],
                'sku': v['sku'],
                'stock_extra': v['disponible'],
                'is_active': True,
            }
            for v in breakdown['variantes']
        ]


class KardexMovimientoSerializer(serializers.ModelSerializer):
    product_id = serializers.IntegerField(source='inventory.product_id', read_only=True)
    product_name = serializers.CharField(source='inventory.product.name', read_only=True)
    almacen_nombre = serializers.CharField(source='almacen.nombre', read_only=True, allow_null=True)
    usuario_email = serializers.EmailField(source='usuario.email', read_only=True, allow_null=True)
    usuario_nombre = serializers.SerializerMethodField()
    variant_name = serializers.SerializerMethodField()
    detalle_variantes = serializers.SerializerMethodField()

    def get_usuario_nombre(self, obj):
        if not obj.usuario:
            return None
        full = obj.usuario.get_full_name()
        return full if full.strip() else obj.usuario.email

    def get_variant_name(self, obj):
        if not obj.variant:
            return None
        parts = [p for p in [obj.variant.talla, obj.variant.color] if p]
        return ' / '.join(parts) if parts else None

    def _variant_label(self, variant) -> str:
        parts = [p for p in [variant.talla, variant.color] if p]
        return ' / '.join(parts) if parts else '—'

    def get_detalle_variantes(self, obj):
        """Desglose por variante en el mismo documento y producto."""
        ref = (obj.documento_ref or '').strip()
        if not ref:
            return []
        qs = KardexMovimiento.objects.filter(
            documento_ref=ref,
            inventory__product_id=obj.inventory.product_id,
            variant__isnull=False,
        ).select_related('variant').order_by('variant__talla', 'variant__color', 'id')
        lines = []
        for mov in qs:
            lines.append({
                'variant_name': self._variant_label(mov.variant),
                'cantidad': mov.cantidad,
                'stock_anterior': mov.stock_anterior,
                'stock_actual': mov.stock_actual,
            })
        return lines

    class Meta:
        model = KardexMovimiento
        fields = (
            'id', 'inventory', 'product_id', 'product_name', 'almacen', 'almacen_nombre',
            'tipo', 'motivo', 'cantidad', 'stock_anterior', 'stock_actual',
            'costo_promedio', 'documento_ref', 'usuario', 'usuario_email', 'usuario_nombre',
            'notas', 'created_at', 'variant_name', 'detalle_variantes',
        )
        read_only_fields = (
            'id', 'created_at', 'product_id', 'product_name', 'almacen_nombre',
            'usuario_email', 'usuario_nombre', 'variant_name', 'detalle_variantes',
        )


class POSScanProductSerializer(serializers.ModelSerializer):
    """Serializer para el endpoint de escaneo POS."""
    nombre = serializers.CharField(source='name')
    precio_venta = serializers.DecimalField(source='price', max_digits=10, decimal_places=2)
    unidad_venta = serializers.JSONField(source='sell_by')
    imagen = serializers.SerializerMethodField()
    categoria = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'nombre', 'barcode', 'internal_code', 'precio_venta',
            'stock', 'unidad_venta', 'imagen', 'categoria'
        ]

    def get_imagen(self, obj):
        img = obj.images.first()
        if img:
            request = self.context.get('request')
            return secure_absolute_uri(request, img.image.url) if request else img.image.url
        return None

    def get_categoria(self, obj):
        return obj.category.name if obj.category else None


class SubcategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ['id', 'name', 'slug', 'order', 'is_active']


class CategoryWithSubcategoriesSerializer(serializers.ModelSerializer):
    subcategories = SubcategorySerializer(many=True, read_only=True)

    class Meta:
        model = Category
        fields = ['id', 'name', 'slug', 'order', 'is_active', 'subcategories']


class PublicProductSerializer(serializers.ModelSerializer):
    colors = serializers.SerializerMethodField()
    category = SubcategorySerializer(read_only=True)
    images = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'price', 'description',
            'category', 'colors', 'images', 'is_active',
        ]

    def get_colors(self, obj):
        """Devuelve lista de colores únicos de las variantes del producto."""
        return list(
            obj.variant_objects.filter(is_active=True)
            .exclude(color='')
            .values('color', 'color_hex')
            .distinct()
        )

    def get_images(self, obj):
        request = self.context.get('request')
        return [
            secure_absolute_uri(request, img.image.url) if request else img.image.url
            for img in obj.images.all()
        ]

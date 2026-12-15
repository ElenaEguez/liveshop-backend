from django import forms
from django.contrib import admin
from .internal_code import DuplicateInternalCode, resolve_internal_code
from .models import Category, Product, ProductImage, Inventory, ProductVariant
from .price_service import sincronizar_lotes


class ProductAdminForm(forms.ModelForm):
    class Meta:
        model = Product
        fields = '__all__'

    def clean_internal_code(self):
        raw = self.cleaned_data.get('internal_code')
        vendor = self.cleaned_data.get('vendor') or getattr(self.instance, 'vendor', None)
        if vendor is None:
            return raw
        is_create = not self.instance.pk
        previous = None
        if not is_create:
            previous = (
                Product.objects.filter(pk=self.instance.pk)
                .values_list('internal_code', flat=True)
                .first()
            )
        try:
            return resolve_internal_code(
                vendor_id=vendor.id,
                raw=raw,
                previous=previous,
                exclude_pk=self.instance.pk,
                is_create=is_create,
            )
        except DuplicateInternalCode as exc:
            raise forms.ValidationError(str(exc)) from exc

@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'is_active', 'created_at']
    list_filter = ['is_active']
    search_fields = ['name']

class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    extra = 0
    fields = ['talla', 'color', 'color_hex', 'sku', 'stock_extra', 'is_active']


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    form = ProductAdminForm
    inlines = [ProductVariantInline]
    list_display = ['name', 'vendor', 'category', 'price', 'barcode', 'stock', 'is_active', 'created_at']
    list_filter = ['is_active', 'category', 'vendor']
    search_fields = ['name', 'sku', 'barcode', 'internal_code']

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and 'price' in form.changed_data:
            sincronizar_lotes(obj)


@admin.register(ProductVariant)
class ProductVariantAdmin(admin.ModelAdmin):
    list_display = ['product', 'talla', 'color', 'color_hex', 'sku', 'stock_extra', 'is_active']
    list_filter = ['is_active', 'product__vendor']
    search_fields = ['product__name', 'sku', 'talla', 'color']

@admin.register(ProductImage)
class ProductImageAdmin(admin.ModelAdmin):
    list_display = ['product', 'image']

@admin.register(Inventory)
class InventoryAdmin(admin.ModelAdmin):
    list_display = ['product', 'almacen', 'quantity', 'reserved_quantity', 'precio_venta', 'purchase_cost', 'available_quantity', 'is_low_stock', 'is_active', 'updated_at']
    list_filter = ['is_active', 'almacen__sucursal__vendor']
    search_fields = ['product__name']
    # precio_venta es copia del precio del producto (ver price_service).
    readonly_fields = ['available_quantity', 'is_low_stock', 'precio_venta']

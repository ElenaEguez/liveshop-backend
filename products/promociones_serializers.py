from django.utils import timezone
from rest_framework import serializers

from .models import Category, DescuentoPrecio, Product
from .pricing import (
    canal_web_habilitado,
    mensaje_promocion_en_cero,
    productos_alcanzados,
)

MENSAJE_WEB_APAGADA_TIENDA = (
    'Active «Mostrar promociones en mi tienda web» en Configuración.'
)
MENSAJE_WEB_APAGADA_SERVIDOR = (
    'Las promociones en la tienda web están desactivadas temporalmente.'
)


class DescuentoPrecioSerializer(serializers.ModelSerializer):
    productos = serializers.PrimaryKeyRelatedField(many=True, queryset=Product.objects.all(), required=False)
    categorias = serializers.PrimaryKeyRelatedField(many=True, queryset=Category.objects.all(), required=False)
    estado = serializers.SerializerMethodField()
    productos_detalle = serializers.SerializerMethodField()
    categorias_detalle = serializers.SerializerMethodField()

    class Meta:
        model = DescuentoPrecio
        fields = [
            'id', 'nombre', 'tipo', 'valor',
            'productos', 'categorias', 'productos_detalle', 'categorias_detalle',
            'aplica_web', 'aplica_pos', 'aplica_live',
            'fecha_inicio', 'fecha_fin', 'activa', 'estado',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        vendor = self.context.get('vendor')
        if vendor is not None:
            # many=True envuelve el campo en ManyRelatedField: el queryset vive en child_relation.
            self.fields['productos'].child_relation.queryset = Product.objects.filter(vendor=vendor)
            self.fields['categorias'].child_relation.queryset = Category.objects.filter(vendor=vendor)

    def get_estado(self, obj):
        return _estado_promocion(obj)

    def get_productos_detalle(self, obj):
        return [
            {'id': p.id, 'nombre': p.name, 'sku': p.sku, 'precio': str(p.price)}
            for p in obj.productos.all()
        ]

    def get_categorias_detalle(self, obj):
        return [{'id': c.id, 'nombre': c.name} for c in obj.categorias.all()]

    def validate(self, attrs):
        tienda = self.context.get('vendor')
        if tienda is not None and not canal_web_habilitado(tienda):
            if attrs.get('aplica_web'):
                raise serializers.ValidationError({'aplica_web': (
                    MENSAJE_WEB_APAGADA_TIENDA
                    if not tienda.promociones_web_habilitadas
                    else MENSAJE_WEB_APAGADA_SERVIDOR
                )})
            # El modelo tiene aplica_web=True por defecto: al crear, fijarlo en False.
            if self.instance is None:
                attrs['aplica_web'] = False

        tipo = attrs.get('tipo', getattr(self.instance, 'tipo', None))
        valor = attrs.get('valor', getattr(self.instance, 'valor', None))
        if valor is None or valor <= 0:
            raise serializers.ValidationError({'valor': 'Debe ser mayor a 0.'})

        fecha_inicio = attrs.get('fecha_inicio', getattr(self.instance, 'fecha_inicio', None))
        fecha_fin = attrs.get('fecha_fin', getattr(self.instance, 'fecha_fin', None))
        if fecha_inicio and fecha_fin and fecha_fin < fecha_inicio:
            raise serializers.ValidationError(
                {'fecha_fin': 'Debe ser posterior o igual a la fecha de inicio.'}
            )

        productos = attrs.get('productos')
        categorias = attrs.get('categorias')
        if productos is None and self.instance is not None:
            productos = list(self.instance.productos.all())
        if categorias is None and self.instance is not None:
            categorias = list(self.instance.categorias.all())
        if not productos and not categorias:
            raise serializers.ValidationError(
                'Debe elegir al menos un producto o una categoría.'
            )

        aplica_web = attrs.get('aplica_web', getattr(self.instance, 'aplica_web', False))
        aplica_pos = attrs.get('aplica_pos', getattr(self.instance, 'aplica_pos', False))
        aplica_live = attrs.get('aplica_live', getattr(self.instance, 'aplica_live', False))
        if not (aplica_web or aplica_pos or aplica_live):
            raise serializers.ValidationError('Debe habilitar al menos un canal.')

        # Desactivar siempre se permite (también promociones antiguas inválidas).
        activa = attrs.get('activa', getattr(self.instance, 'activa', True))
        vendor = self.context.get('vendor')
        if vendor is not None and (self.instance is None or activa):
            alcanzados = productos_alcanzados(
                vendor,
                [p.id for p in productos or []],
                [c.id for c in categorias or []],
            )
            mensaje = mensaje_promocion_en_cero(tipo, valor, alcanzados)
            if mensaje:
                raise serializers.ValidationError({'valor': mensaje})

        return attrs


def _estado_promocion(obj) -> str:
    hoy = timezone.localdate()
    if not obj.activa:
        return 'inactiva'
    if obj.fecha_inicio and obj.fecha_inicio > hoy:
        return 'programada'
    if obj.fecha_fin and obj.fecha_fin < hoy:
        return 'vencida'
    return 'activa'

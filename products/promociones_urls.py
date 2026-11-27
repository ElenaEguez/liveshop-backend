from rest_framework.routers import DefaultRouter

from .promociones_views import DescuentoPrecioViewSet

router = DefaultRouter()
router.register(r'', DescuentoPrecioViewSet, basename='descuento-precio')

urlpatterns = router.urls

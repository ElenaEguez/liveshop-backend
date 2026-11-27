"""Objetivo 2C: endpoint de dashboard sobre la fuente única de ventas (reporting/services.py)."""
from __future__ import annotations

import datetime
from decimal import Decimal

from rest_framework.response import Response
from rest_framework.views import APIView

from vendors.permissions import VendorScopedMixin

from .services import CANALES, resumen


def _decimal_to_str(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _decimal_to_str(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimal_to_str(v) for v in value]
    return value


class DashboardReportingView(VendorScopedMixin, APIView):
    """
    GET /api/v1/reporting/dashboard/?desde=YYYY-MM-DD&hasta=YYYY-MM-DD&canal=todos|live|tienda|web

    Mismos permisos que el dashboard actual (orders.views.OrdersDashboardView,
    que no se toca): IsAuthenticated + IsVendorOrTeamMember, sin permiso
    granular adicional.
    """

    def get(self, request):
        hoy = datetime.date.today()
        desde_raw = request.query_params.get('desde')
        hasta_raw = request.query_params.get('hasta')
        canal = request.query_params.get('canal', 'todos')

        try:
            desde = datetime.date.fromisoformat(desde_raw) if desde_raw else hoy.replace(day=1)
            hasta = datetime.date.fromisoformat(hasta_raw) if hasta_raw else hoy
        except ValueError:
            return Response({'error': 'Formato de fecha inválido. Use YYYY-MM-DD.'}, status=400)

        if canal not in ('todos', 'tienda', *CANALES):
            return Response({'error': f"Canal inválido: {canal}."}, status=400)

        data = resumen(self.vendor, desde, hasta, canal)
        return Response(_decimal_to_str(data))

from django.urls import path

from .views import DashboardReportingView

urlpatterns = [
    path('dashboard/', DashboardReportingView.as_view(), name='reporting-dashboard'),
]

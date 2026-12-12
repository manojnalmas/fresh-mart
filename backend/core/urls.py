from django.urls import path

from .views import DatabaseHealthCheckView, HealthCheckView

app_name = "core"

urlpatterns = [
    path("health/", HealthCheckView.as_view(), name="health-check"),
    path("health/db/", DatabaseHealthCheckView.as_view(), name="database-health-check"),
]

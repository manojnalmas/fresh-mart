from django.urls import path

from .views import (
    DeliveryAddressDefaultView,
    DeliveryAddressDetailView,
    DeliveryAddressListCreateView,
)

app_name = "orders"

urlpatterns = [
    path(
        "",
        DeliveryAddressListCreateView.as_view(),
        name="delivery-address-list",
    ),
    path(
        "<int:pk>/",
        DeliveryAddressDetailView.as_view(),
        name="delivery-address-detail",
    ),
    path(
        "<int:pk>/default/",
        DeliveryAddressDefaultView.as_view(),
        name="delivery-address-default",
    ),
]

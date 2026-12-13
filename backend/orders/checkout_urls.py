from django.urls import path

from orders.views import (
    CheckoutAPIView,
    OrderDetailAPIView,
    OrderHistoryAPIView,
)

app_name = "orders_checkout"

urlpatterns = [
    path("", OrderHistoryAPIView.as_view(), name="order-history"),
    path("<int:pk>/", OrderDetailAPIView.as_view(), name="order-detail"),
    path("checkout/", CheckoutAPIView.as_view(), name="checkout"),
]

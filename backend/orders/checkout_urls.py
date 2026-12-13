from django.urls import path

from orders.views import (
    AdminOrderDetailAPIView,
    AdminOrderListAPIView,
    AdminOrderStatusUpdateAPIView,
    CancelOrderAPIView,
    CheckoutAPIView,
    OrderDetailAPIView,
    OrderHistoryAPIView,
)

app_name = "orders_checkout"

urlpatterns = [
    path("", OrderHistoryAPIView.as_view(), name="order-history"),
    path("admin/", AdminOrderListAPIView.as_view(), name="admin-order-list"),
    path(
        "admin/<int:pk>/",
        AdminOrderDetailAPIView.as_view(),
        name="admin-order-detail",
    ),
    path(
        "admin/<int:pk>/status/",
        AdminOrderStatusUpdateAPIView.as_view(),
        name="admin-order-status-update",
    ),
    path("<int:pk>/", OrderDetailAPIView.as_view(), name="order-detail"),
    path(
        "<int:pk>/cancel/",
        CancelOrderAPIView.as_view(),
        name="order-cancel",
    ),
    path("checkout/", CheckoutAPIView.as_view(), name="checkout"),
]

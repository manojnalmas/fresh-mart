from django.urls import path

from products.views import (
    AdminStockAdjustmentAPIView,
    ProductCreateView,
    ProductDetailView,
    ProductListView,
)

app_name = "products"

urlpatterns = [
    path("", ProductListView.as_view(), name="product-list"),
    path(
        "admin/create/",
        ProductCreateView.as_view(),
        name="product-create",
    ),
    path(
        "admin/<int:product_id>/stock/",
        AdminStockAdjustmentAPIView.as_view(),
        name="admin-stock-adjustment",
    ),
    path(
        "<slug:slug>/",
        ProductDetailView.as_view(),
        name="product-detail",
    ),
]

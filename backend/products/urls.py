from django.urls import path

from products.views import (
    AdminInventoryHistoryListAPIView,
    AdminInventoryListAPIView,
    AdminPhysicalStockCountAPIView,
    AdminStockAdjustmentAPIView,
    ProductCreateView,
    ProductDetailView,
    ProductListView,
)

app_name = "products"

urlpatterns = [
    path("", ProductListView.as_view(), name="product-list"),
    path(
        "admin/inventory/",
        AdminInventoryListAPIView.as_view(),
        name="admin-inventory",
    ),
    path(
        "admin/inventory/history/",
        AdminInventoryHistoryListAPIView.as_view(),
        name="admin-inventory-history",
    ),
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
        "admin/<int:product_id>/stock/count/",
        AdminPhysicalStockCountAPIView.as_view(),
        name="admin-stock-count",
    ),
    path(
        "<slug:slug>/",
        ProductDetailView.as_view(),
        name="product-detail",
    ),
]

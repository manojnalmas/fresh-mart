from django.urls import path

from products.views import ProductCreateView, ProductDetailView, ProductListView

app_name = "products"

urlpatterns = [
    path("", ProductListView.as_view(), name="product-list"),
    path(
        "admin/create/",
        ProductCreateView.as_view(),
        name="product-create",
    ),
    path(
        "<slug:slug>/",
        ProductDetailView.as_view(),
        name="product-detail",
    ),
]

from django.urls import path

from .views import CartAPIView, CartItemDetailAPIView, CartItemListAPIView

app_name = "cart"

urlpatterns = [
    path("", CartAPIView.as_view(), name="detail"),
    path("items/", CartItemListAPIView.as_view(), name="item-list"),
    path(
        "items/<int:pk>/",
        CartItemDetailAPIView.as_view(),
        name="item-detail",
    ),
]

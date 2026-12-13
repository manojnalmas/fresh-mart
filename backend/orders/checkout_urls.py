from django.urls import path

from orders.views import CheckoutAPIView

app_name = "orders_checkout"

urlpatterns = [
    path("checkout/", CheckoutAPIView.as_view(), name="checkout"),
]

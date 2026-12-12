from django.urls import path

from .views import (
    CsrfTokenView,
    CustomerLoginView,
    CustomerLogoutView,
    CustomerMeView,
    CustomerPasswordChangeView,
    CustomerRegistrationView,
)

app_name = "accounts"

urlpatterns = [
    path("register/", CustomerRegistrationView.as_view(), name="register"),
    path("csrf/", CsrfTokenView.as_view(), name="csrf"),
    path("login/", CustomerLoginView.as_view(), name="login"),
    path("me/", CustomerMeView.as_view(), name="me"),
    path("logout/", CustomerLogoutView.as_view(), name="logout"),
    path(
        "password/change/",
        CustomerPasswordChangeView.as_view(),
        name="password-change",
    ),
]

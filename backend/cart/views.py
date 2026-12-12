from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .serializers import (
    AddCartItemSerializer,
    CartItemSerializer,
    CartSerializer,
    UpdateCartItemSerializer,
    empty_cart_data,
)


def _raise_api_validation_error(error):
    details = (
        error.message_dict
        if getattr(error, "error_dict", None) is not None
        else error.messages
    )
    raise serializers.ValidationError(details) from error


@method_decorator(csrf_protect, name="dispatch")
class AuthenticatedCartAPIView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAuthenticated,)


class CartAPIView(AuthenticatedCartAPIView):
    def get(self, request):
        cart = services.get_cart_for_user(request.user)
        if cart is None:
            return Response(empty_cart_data())
        return Response(CartSerializer(cart).data)

    def delete(self, request):
        services.clear_cart(user=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CartItemListAPIView(AuthenticatedCartAPIView):
    def post(self, request):
        serializer = AddCartItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            item, created = services.add_cart_item(
                user=request.user,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(
            CartItemSerializer(item).data,
            status=(
                status.HTTP_201_CREATED
                if created
                else status.HTTP_200_OK
            ),
        )


class CartItemDetailAPIView(AuthenticatedCartAPIView):
    def patch(self, request, pk):
        serializer = UpdateCartItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            item = services.update_cart_item(
                user=request.user,
                item_id=pk,
                quantity=serializer.validated_data["quantity"],
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(CartItemSerializer(item).data)

    def delete(self, request, pk):
        try:
            services.delete_cart_item(user=request.user, item_id=pk)
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

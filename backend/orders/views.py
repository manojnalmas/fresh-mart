from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import DeliveryAddress, Order
from .serializers import (
    AdminOrderDetailSerializer,
    AdminOrderListSerializer,
    CheckoutOrderResponseSerializer,
    CheckoutRequestSerializer,
    DeliveryAddressSerializer,
    OrderDetailSerializer,
    OrderHistorySerializer,
    OrderStatusUpdateSerializer,
)


def _raise_api_validation_error(error):
    details = (
        error.message_dict
        if getattr(error, "error_dict", None) is not None
        else error.messages
    )
    raise serializers.ValidationError(details) from error


@method_decorator(csrf_protect, name="dispatch")
class AuthenticatedDeliveryAddressAPIView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAuthenticated,)


class IsStaffWithOrderViewPermission(IsAdminUser):
    def has_permission(self, request, view):
        return (
            super().has_permission(request, view)
            and request.user.has_perm("orders.view_order")
        )


class IsStaffWithOrderChangePermission(IsAdminUser):
    def has_permission(self, request, view):
        return (
            super().has_permission(request, view)
            and request.user.has_perm("orders.change_order")
        )


class CheckoutAPIView(AuthenticatedDeliveryAddressAPIView):
    def post(self, request):
        serializer = CheckoutRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        idempotency_key = request.headers.get("Idempotency-Key")
        if idempotency_key is None:
            raise serializers.ValidationError(
                {"Idempotency-Key": ["This header is required."]}
            )

        try:
            order = services.create_order_from_cart(
                customer=request.user,
                delivery_address_id=serializer.validated_data[
                    "delivery_address_id"
                ],
                idempotency_key=idempotency_key,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(
            CheckoutOrderResponseSerializer(order).data,
            status=status.HTTP_201_CREATED,
        )


class OrderHistoryAPIView(AuthenticatedDeliveryAddressAPIView):
    def get(self, request):
        orders = Order.objects.filter(
            customer=request.user,
        ).order_by("-created_at", "-pk")
        serializer = OrderHistorySerializer(orders, many=True)
        return Response(serializer.data)


class AdminOrderListAPIView(AuthenticatedDeliveryAddressAPIView):
    permission_classes = (
        IsAuthenticated,
        IsStaffWithOrderViewPermission,
    )

    def get(self, request):
        orders = Order.objects.select_related("customer").order_by(
            "-created_at",
            "-pk",
        )
        serializer = AdminOrderListSerializer(orders, many=True)
        return Response(serializer.data)


class AdminOrderDetailAPIView(AuthenticatedDeliveryAddressAPIView):
    permission_classes = (
        IsAuthenticated,
        IsStaffWithOrderViewPermission,
    )

    def get(self, request, pk):
        order = get_object_or_404(
            Order.objects.select_related("customer").prefetch_related("items"),
            pk=pk,
        )
        serializer = AdminOrderDetailSerializer(order)
        return Response(serializer.data)


class AdminOrderStatusUpdateAPIView(AuthenticatedDeliveryAddressAPIView):
    permission_classes = (
        IsAuthenticated,
        IsStaffWithOrderChangePermission,
    )

    def patch(self, request, pk):
        serializer = OrderStatusUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            order = services.update_order_status(
                order_id=pk,
                admin=request.user,
                new_status=serializer.validated_data["order_status"],
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(
            AdminOrderDetailSerializer(order).data,
            status=status.HTTP_200_OK,
        )


class OrderDetailAPIView(AuthenticatedDeliveryAddressAPIView):
    def get(self, request, pk):
        order = get_object_or_404(
            Order.objects.filter(
                customer=request.user,
            ).prefetch_related("items"),
            pk=pk,
        )
        return Response(OrderDetailSerializer(order).data)


class CancelOrderAPIView(AuthenticatedDeliveryAddressAPIView):
    def post(self, request, pk):
        try:
            order = services.cancel_order(
                order_id=pk,
                customer=request.user,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(
            OrderDetailSerializer(order).data,
            status=status.HTTP_200_OK,
        )


class DeliveryAddressListCreateView(AuthenticatedDeliveryAddressAPIView):
    def get(self, request):
        addresses = DeliveryAddress.objects.filter(user=request.user)
        serializer = DeliveryAddressSerializer(addresses, many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = DeliveryAddressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            address = services.create_delivery_address(
                user=request.user,
                validated_data=serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(
            DeliveryAddressSerializer(address).data,
            status=status.HTTP_201_CREATED,
        )


class DeliveryAddressDetailView(AuthenticatedDeliveryAddressAPIView):
    def get(self, request, pk):
        address = get_object_or_404(
            DeliveryAddress,
            pk=pk,
            user=request.user,
        )
        return Response(DeliveryAddressSerializer(address).data)

    def patch(self, request, pk):
        address = get_object_or_404(
            DeliveryAddress,
            pk=pk,
            user=request.user,
        )
        serializer = DeliveryAddressSerializer(
            address,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)

        try:
            address = services.update_delivery_address(
                user=request.user,
                address_id=pk,
                validated_data=serializer.validated_data,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(DeliveryAddressSerializer(address).data)

    def delete(self, request, pk):
        try:
            services.delete_delivery_address(
                user=request.user,
                address_id=pk,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)


class DeliveryAddressDefaultView(AuthenticatedDeliveryAddressAPIView):
    def post(self, request, pk):
        try:
            address = services.set_default_delivery_address(
                user=request.user,
                address_id=pk,
            )
        except DjangoValidationError as exc:
            _raise_api_validation_error(exc)

        return Response(DeliveryAddressSerializer(address).data)

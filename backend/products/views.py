from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import generics, serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.views import APIView
from rest_framework.response import Response

from .models import Product
from .serializers import (
    AdminPhysicalStockCountSerializer,
    AdminStockAdjustmentSerializer,
    ProductSerializer,
)
from .services import (
    IdempotencyConflict,
    adjust_stock_for_admin,
    count_stock_for_admin,
    create_product,
)


class ActiveProductQuerysetMixin:
    queryset = Product.objects.filter(
        is_active=True,
        category__is_active=True,
    ).select_related("category")
    serializer_class = ProductSerializer


class CanAdjustProductStock(IsAdminUser):
    def has_permission(self, request, view):
        return (
            super().has_permission(request, view)
            and request.user.has_perm("products.adjust_product_stock")
        )


class ProductListView(ActiveProductQuerysetMixin, generics.ListAPIView):
    permission_classes = [AllowAny]


class ProductDetailView(ActiveProductQuerysetMixin, generics.RetrieveAPIView):
    permission_classes = [AllowAny]
    lookup_field = "slug"


class ProductCreateView(generics.CreateAPIView):
    queryset = Product.objects.all()
    serializer_class = ProductSerializer
    permission_classes = [IsAdminUser]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            product = create_product(
                validated_data=serializer.validated_data,
                actor=request.user,
            )
        except DjangoValidationError as exc:
            errors = (
                exc.message_dict
                if getattr(exc, "error_dict", None) is not None
                else exc.messages
            )
            raise serializers.ValidationError(errors) from exc

        output_serializer = self.get_serializer(product)
        return Response(
            output_serializer.data,
            status=status.HTTP_201_CREATED,
            headers=self.get_success_headers(output_serializer.data),
        )


@method_decorator(csrf_protect, name="dispatch")
class AdminStockAdjustmentAPIView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAuthenticated, CanAdjustProductStock)

    def patch(self, request, product_id):
        product = get_object_or_404(Product, pk=product_id)

        serializer = AdminStockAdjustmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        idempotency_key = request.headers.get("Idempotency-Key")
        if idempotency_key is None or not idempotency_key.strip():
            raise serializers.ValidationError(
                {"Idempotency-Key": ["This header is required."]}
            )

        try:
            transaction = adjust_stock_for_admin(
                product_id=product.pk,
                actor=request.user,
                idempotency_token=idempotency_key,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            details = (
                exc.message_dict
                if getattr(exc, "error_dict", None) is not None
                else exc.messages
            )
            raise serializers.ValidationError(details) from exc
        except IdempotencyConflict as exc:
            return Response(
                {"idempotency_key": [str(exc)]},
                status=status.HTTP_409_CONFLICT,
            )
        except DjangoPermissionDenied as exc:
            raise DRFPermissionDenied(str(exc)) from exc
        except (Http404, Product.DoesNotExist) as exc:
            raise Http404("Product not found.") from exc

        product.refresh_from_db()
        return Response(
            {
                "product": {
                    "id": product.pk,
                    "stock_quantity": product.stock_quantity,
                    "stock_unit_verified": product.stock_unit_verified,
                },
                "inventory_transaction": {
                    "id": transaction.pk,
                    "transaction_type": transaction.transaction_type,
                    "quantity": transaction.quantity,
                    "previous_stock": transaction.previous_stock,
                    "new_stock": transaction.new_stock,
                    "reason": transaction.reason,
                    "actor_type": transaction.actor_type,
                    "source": transaction.source,
                    "created_at": transaction.created_at,
                },
            },
            status=status.HTTP_200_OK,
        )


@method_decorator(csrf_protect, name="dispatch")
class AdminPhysicalStockCountAPIView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAuthenticated, CanAdjustProductStock)

    def post(self, request, product_id):
        product = get_object_or_404(Product, pk=product_id)

        serializer = AdminPhysicalStockCountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        idempotency_key = request.headers.get("Idempotency-Key")
        if idempotency_key is None or not idempotency_key.strip():
            raise serializers.ValidationError(
                {"Idempotency-Key": ["This header is required."]}
            )

        try:
            result = count_stock_for_admin(
                product_id=product.pk,
                actor=request.user,
                idempotency_token=idempotency_key,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            details = (
                exc.message_dict
                if getattr(exc, "error_dict", None) is not None
                else exc.messages
            )
            raise serializers.ValidationError(details) from exc
        except IdempotencyConflict as exc:
            return Response(
                {"idempotency_key": [str(exc)]},
                status=status.HTTP_409_CONFLICT,
            )
        except DjangoPermissionDenied as exc:
            raise DRFPermissionDenied(str(exc)) from exc
        except (Http404, Product.DoesNotExist) as exc:
            raise Http404("Product not found.") from exc

        product.refresh_from_db()
        audit = result.audit
        inventory_transaction = result.inventory_transaction
        return Response(
            {
                "product_id": product.pk,
                "previous_stock": audit.previous_stock,
                "actual_stock": audit.actual_stock,
                "difference": audit.difference,
                "stock_unit_verified": product.stock_unit_verified,
                "audit_id": audit.pk,
                "inventory_transaction_id": (
                    inventory_transaction.pk
                    if inventory_transaction is not None
                    else None
                ),
            },
            status=status.HTTP_200_OK,

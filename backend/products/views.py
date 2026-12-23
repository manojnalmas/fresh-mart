from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db.models import Case, CharField, F, IntegerField, Q, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect
from rest_framework import generics, serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    InventoryTransaction,
    InventoryTransactionType,
    Product,
    StockCountAudit,
)
from .serializers import (
    AdminInventoryProductSerializer,
    AdminInventoryHistoryFilterSerializer,
    AdminInventoryHistoryRecordSerializer,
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

_INVENTORY_STATUSES = (
    "UNVERIFIED",
    "OUT_OF_STOCK",
    "LOW_STOCK",
    "IN_STOCK",
)
_INVENTORY_HISTORY_ROW_FIELDS = (
    "history_record_type",
    "history_transaction_id",
    "history_audit_id",
    "history_product_id",
    "history_product_name",
    "history_transaction_type",
    "history_quantity",
    "history_previous_stock",
    "history_new_stock",
    "history_actual_stock",
    "history_difference",
    "history_stock_unit",
    "history_actor_type",
    "history_actor_id",
    "history_reason",
    "history_timestamp",
    "history_verification_result",
    "history_source",
    "history_reference_type",
    "history_reference_id",
)


class ActiveProductQuerysetMixin:
    queryset = Product.objects.filter(
        is_active=True,
        category__is_active=True,
    ).select_related("category")
    serializer_class = ProductSerializer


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


class CanAdjustProductStock(IsAdminUser):
    def has_permission(self, request, view):
        return (
            super().has_permission(request, view)
            and request.user.has_perm("products.adjust_product_stock")
        )


class AdminInventoryPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100


class AdminInventoryListAPIView(generics.ListAPIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAuthenticated, CanAdjustProductStock)
    serializer_class = AdminInventoryProductSerializer
    pagination_class = AdminInventoryPagination

    def get_queryset(self):
        queryset = Product.objects.select_related("category").annotate(
            inventory_status=Case(
                When(
                    stock_unit_verified=False,
                    then=Value("UNVERIFIED"),
                ),
                When(
                    stock_quantity=0,
                    then=Value("OUT_OF_STOCK"),
                ),
                When(
                    stock_quantity__lte=F("low_stock_threshold"),
                    then=Value("LOW_STOCK"),
                ),
                default=Value("IN_STOCK"),
                output_field=CharField(),
            )
        )

        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search)
                | Q(sku__icontains=search)
                | Q(slug__icontains=search)
            )

        status_filter = self.request.query_params.get("status", "").strip()
        if status_filter:
            status_filter = status_filter.upper()
            if status_filter not in _INVENTORY_STATUSES:
                raise serializers.ValidationError(
                    {
                        "status": [
                            "Must be one of: "
                            + ", ".join(_INVENTORY_STATUSES)
                            + "."
                        ]
                    }
                )
            queryset = queryset.filter(inventory_status=status_filter)

        return queryset.order_by("pk")


class AdminInventoryHistoryListAPIView(generics.ListAPIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAuthenticated, CanAdjustProductStock)
    serializer_class = AdminInventoryHistoryRecordSerializer
    pagination_class = AdminInventoryPagination

    def get_queryset(self):
        filter_serializer = AdminInventoryHistoryFilterSerializer(
            data=self.request.query_params
        )
        filter_serializer.is_valid(raise_exception=True)
        filters = filter_serializer.validated_data

        movements = InventoryTransaction.objects.all()
        physical_counts = StockCountAudit.objects.all()
        product_id = filters.get("product_id")
        if product_id is not None:
            movements = movements.filter(product_id=product_id)
            physical_counts = physical_counts.filter(product_id=product_id)

        date_from = filters.get("date_from")
        current_timezone = timezone.get_current_timezone()
        if date_from is not None:
            start_datetime = timezone.make_aware(
                datetime.combine(date_from, time.min),
                current_timezone,
            )
            movements = movements.filter(created_at__gte=start_datetime)
            physical_counts = physical_counts.filter(
                created_at__gte=start_datetime
            )
        date_to = filters.get("date_to")
        if date_to is not None:
            end_datetime = timezone.make_aware(
                datetime.combine(date_to + timedelta(days=1), time.min),
                current_timezone,
            )
            movements = movements.filter(created_at__lt=end_datetime)
            physical_counts = physical_counts.filter(
                created_at__lt=end_datetime
            )

        transaction_type = filters.get("transaction_type")
        if transaction_type is not None:
            movements = movements.filter(
                transaction_type=transaction_type
            )

        movement_rows = self._movement_rows(movements)
        record_type = filters.get("record_type")
        if record_type == "MOVEMENT" or transaction_type is not None:
            return movement_rows.order_by(
                "-history_timestamp",
                "-history_transaction_id",
            )

        count_rows = self._physical_count_rows(physical_counts)
        if record_type == "PHYSICAL_COUNT":
            return count_rows.order_by(
                "-history_timestamp",
                "-history_audit_id",
            )
        return movement_rows.union(count_rows, all=True).order_by(
            "-history_timestamp",
            "history_record_type",
            "-history_transaction_id",
            "-history_audit_id",
        )

    @staticmethod
    def _movement_rows(queryset):
        return (
            queryset.order_by()
            .annotate(
                history_record_type=Value(
                    "MOVEMENT",
                    output_field=CharField(max_length=16),
                ),
                history_transaction_id=F("pk"),
                history_audit_id=Value(
                    None,
                    output_field=IntegerField(),
                ),
                history_product_id=F("product_id"),
                history_product_name=F("product__name"),
                history_transaction_type=F("transaction_type"),
                history_quantity=F("quantity"),
                history_previous_stock=F("previous_stock"),
                history_new_stock=F("new_stock"),
                history_actual_stock=Value(
                    None,
                    output_field=IntegerField(),
                ),
                history_difference=Value(
                    None,
                    output_field=IntegerField(),
                ),
                history_stock_unit=F("product__base_unit"),
                history_actor_type=F("actor_type"),
                history_actor_id=Case(
                    When(actor_type="ADMIN", then=F("actor_id")),
                    default=Value(None, output_field=IntegerField()),
                    output_field=IntegerField(),
                ),
                history_reason=F("reason"),
                history_timestamp=F("created_at"),
                history_verification_result=Value(
                    None,
                    output_field=CharField(max_length=20),
                ),
                history_source=F("source"),
                history_reference_type=Case(
                    When(order_id__isnull=False, then=Value("ORDER")),
                    default=Value(
                        None,
                        output_field=CharField(max_length=16),
                    ),
                    output_field=CharField(max_length=16),
                ),
                history_reference_id=F("order_id"),
            )
            .values(*_INVENTORY_HISTORY_ROW_FIELDS)
        )

    @staticmethod
    def _physical_count_rows(queryset):
        return (
            queryset.order_by()
            .annotate(
                history_record_type=Value(
                    "PHYSICAL_COUNT",
                    output_field=CharField(max_length=16),
                ),
                history_transaction_id=Value(
                    None,
                    output_field=IntegerField(),
                ),
                history_audit_id=F("pk"),
                history_product_id=F("product_id"),
                history_product_name=F("product__name"),
                history_transaction_type=Value(
                    None,
                    output_field=CharField(max_length=20),
                ),
                history_quantity=Value(
                    None,
                    output_field=IntegerField(),
                ),
                history_previous_stock=F("previous_stock"),
                history_new_stock=Value(
                    None,
                    output_field=IntegerField(),
                ),
                history_actual_stock=F("actual_stock"),
                history_difference=F("difference"),
                history_stock_unit=F("base_unit"),
                history_actor_type=Value(
                    "ADMIN",
                    output_field=CharField(max_length=10),
                ),
                history_actor_id=F("actor_id"),
                history_reason=F("reason"),
                history_timestamp=F("created_at"),
                history_verification_result=Case(
                    When(
                        verify_stock_units=True,
                        then=Value("VERIFIED"),
                    ),
                    default=Value("NOT_VERIFIED"),
                    output_field=CharField(max_length=20),
                ),
                history_source=Value(
                    None,
                    output_field=CharField(max_length=32),
                ),
                history_reference_type=Value(
                    None,
                    output_field=CharField(max_length=16),
                ),
                history_reference_id=Value(
                    None,
                    output_field=IntegerField(),
                ),
            )
            .values(*_INVENTORY_HISTORY_ROW_FIELDS)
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
        )

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import generics, serializers, status
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response

from .models import Product
from .serializers import ProductSerializer
from .services import create_product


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

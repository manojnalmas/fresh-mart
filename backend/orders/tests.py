from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from cart.serializers import CartSerializer
from cart.services import add_cart_item
from products.models import (
    Category,
    InventoryActorType,
    InventorySource,
    InventoryTransaction,
    InventoryTransactionType,
)
from products.services import (
    adjust_stock_for_admin,
    create_product,
    deduct_stock_for_order,
)

from .models import DeliveryAddress, Order, OrderAuditLog, OrderItem
from .serializers import (
    AdminOrderDetailSerializer,
    AdminOrderListSerializer,
    CheckoutOrderItemSerializer,
    CheckoutOrderResponseSerializer,
    CheckoutRequestSerializer,
    OrderDetailSerializer,
    OrderHistorySerializer,
)
from .services import (
    _create_checkout_fingerprint,
    _create_checkout_fingerprint_v2,
    cancel_order,
    create_order_from_cart,
    update_order_status,
)


class CheckoutSerializerTests(SimpleTestCase):
    def item_instance(self, **overrides):
        data = {
            "product_id": 17,
            "product_name": "Fresh Apples",
            "product_sku": "APPLE-017",
            "unit_price": Decimal("12.50"),
            "quantity": 2,
            "line_total": Decimal("25.00"),
            "measurement_type": None,
            "base_unit": None,
            "package_size_quantity": None,
            "package_size_unit": None,
        }
        data.update(overrides)
        return SimpleNamespace(**data)

    def order_instance(self, *, items=None, **overrides):
        data = {
            "id": 31,
            "order_number": "ORDER-00031",
            "order_status": "PENDING",
            "payment_method": "COD",
            "payment_status": "PENDING",
            "currency": None,
            "items": items if items is not None else [],
            "subtotal": Decimal("25.00"),
            "shipping_amount": Decimal("40.00"),
            "tax_amount": Decimal("0.00"),
            "discount_amount": Decimal("0.00"),
            "total_amount": Decimal("65.00"),
            "delivery_recipient_name": "Fresh Mart Customer",
            "delivery_phone_number": "9876543210",
            "delivery_address_line1": "12 Market Road",
            "delivery_address_line2": "",
            "delivery_city": "Bengaluru",
            "delivery_state": "Karnataka",
            "delivery_postal_code": "560001",
            "delivery_country": "India",
            "delivery_landmark": "",
        }
        data.update(overrides)
        return SimpleNamespace(**data)

    def test_request_accepts_positive_delivery_address_id(self):
        serializer = CheckoutRequestSerializer(
            data={"delivery_address_id": 12}
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["delivery_address_id"],
            12,
        )

    def test_request_rejects_missing_delivery_address_id(self):
        serializer = CheckoutRequestSerializer(data={})

        self.assertFalse(serializer.is_valid())
        self.assertIn("delivery_address_id", serializer.errors)

    def test_request_rejects_zero_and_negative_delivery_address_ids(self):
        for address_id in (0, -1):
            with self.subTest(address_id=address_id):
                serializer = CheckoutRequestSerializer(
                    data={"delivery_address_id": address_id}
                )

                self.assertFalse(serializer.is_valid())
                self.assertIn("delivery_address_id", serializer.errors)

    def test_request_rejects_unknown_fields(self):
        serializer = CheckoutRequestSerializer(
            data={
                "delivery_address_id": 12,
                "customer": 99,
            }
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("customer", serializer.errors)

    def test_order_item_serializer_exposes_requested_fields(self):
        serializer = CheckoutOrderItemSerializer()

        self.assertEqual(
            tuple(serializer.fields),
            (
                "product_id",
                "product_name",
                "product_sku",
                "unit_price",
                "quantity",
                "line_total",
                "measurement_type",
                "base_unit",
                "package_size_quantity",
                "package_size_unit",
            ),
        )

    def test_measured_item_serializer_preserves_unit_price_and_snapshots(self):
        item = self.item_instance(
            unit_price=Decimal("0.1800"),
            measurement_type="WEIGHT",
            base_unit="g",
        )

        data = CheckoutOrderItemSerializer(item).data

        self.assertEqual(data["unit_price"], "0.1800")
        self.assertEqual(data["measurement_type"], "WEIGHT")
        self.assertEqual(data["base_unit"], "g")
        self.assertIsNone(data["package_size_quantity"])
        self.assertIsNone(data["package_size_unit"])

    def test_legacy_item_serializer_preserves_two_decimal_unit_price(self):
        data = CheckoutOrderItemSerializer(self.item_instance()).data

        self.assertEqual(data["unit_price"], "12.50")

    def test_legacy_item_and_order_currency_serialize_as_null(self):
        order = self.order_instance(items=[self.item_instance()])

        data = CheckoutOrderResponseSerializer(order).data

        self.assertIsNone(data["currency"])
        self.assertIsNone(data["items"][0]["measurement_type"])
        self.assertIsNone(data["items"][0]["base_unit"])
        self.assertIsNone(data["items"][0]["package_size_quantity"])
        self.assertIsNone(data["items"][0]["package_size_unit"])

    def test_inr_currency_and_measured_snapshots_serialize_across_order_serializers(self):
        item = self.item_instance(
            unit_price=Decimal("0.1800"),
            measurement_type="WEIGHT",
            base_unit="g",
        )
        order = self.order_instance(
            items=[item],
            currency="INR",
            customer=SimpleNamespace(email="customer@example.com"),
        )

        history_data = OrderHistorySerializer(order).data
        detail_data = OrderDetailSerializer(order).data
        admin_list_data = AdminOrderListSerializer(order).data
        admin_detail_data = AdminOrderDetailSerializer(order).data

        for data in (
            history_data,
            detail_data,
            admin_list_data,
            admin_detail_data,
        ):
            self.assertEqual(data["currency"], "INR")

        self.assertEqual(detail_data["items"][0]["unit_price"], "0.1800")
        self.assertEqual(detail_data["items"][0]["measurement_type"], "WEIGHT")
        self.assertEqual(detail_data["items"][0]["base_unit"], "g")
        self.assertIsNone(detail_data["items"][0]["package_size_quantity"])
        self.assertIsNone(detail_data["items"][0]["package_size_unit"])
        self.assertEqual(admin_detail_data["items"][0]["unit_price"], "0.1800")
        self.assertEqual(admin_detail_data["items"][0]["measurement_type"], "WEIGHT")

    def test_order_item_serializer_fields_are_read_only(self):
        serializer = CheckoutOrderItemSerializer()

        self.assertTrue(
            all(field.read_only for field in serializer.fields.values())
        )

    def test_order_response_serializer_exposes_requested_fields(self):
        serializer = CheckoutOrderResponseSerializer()

        self.assertEqual(
            tuple(serializer.fields),
            (
                "id",
                "order_number",
                "order_status",
                "payment_method",
                "payment_status",
                "currency",
                "items",
                "subtotal",
                "shipping_amount",
                "tax_amount",
                "discount_amount",
                "total_amount",
            ),
        )

    def test_order_response_serializes_nested_items(self):
        order = self.order_instance(items=[self.item_instance()])

        data = CheckoutOrderResponseSerializer(order).data

        self.assertEqual(
            data["items"],
            [
                {
                    "product_id": 17,
                    "product_name": "Fresh Apples",
                    "product_sku": "APPLE-017",
                    "unit_price": "12.50",
                    "quantity": 2,
                    "line_total": "25.00",
                    "measurement_type": None,
                    "base_unit": None,
                    "package_size_quantity": None,
                    "package_size_unit": None,
                }
            ],
        )

    def test_order_response_fields_are_read_only(self):
        serializer = CheckoutOrderResponseSerializer()

        self.assertTrue(
            all(field.read_only for field in serializer.fields.values())
        )

    def test_monetary_values_are_serialized_with_two_decimal_places(self):
        order = self.order_instance(items=[self.item_instance()])

        data = CheckoutOrderResponseSerializer(order).data

        self.assertEqual(data["subtotal"], "25.00")
        self.assertEqual(data["shipping_amount"], "40.00")
        self.assertEqual(data["tax_amount"], "0.00")
        self.assertEqual(data["discount_amount"], "0.00")
        self.assertEqual(data["total_amount"], "65.00")
        self.assertEqual(data["items"][0]["unit_price"], "12.50")
        self.assertEqual(data["items"][0]["line_total"], "25.00")


class CheckoutFingerprintTests(SimpleTestCase):
    delivery_address_id = 7
    cart_items = (
        {"product_id": 9, "quantity": 2},
        {"product_id": 3, "quantity": 1},
    )

    def fingerprint(self, *, delivery_address_id=None, cart_items=None):
        if delivery_address_id is None:
            delivery_address_id = self.delivery_address_id
        if cart_items is None:
            cart_items = self.cart_items
        return _create_checkout_fingerprint(
            delivery_address_id=delivery_address_id,
            cart_items=cart_items,
        )

    def test_valid_inputs_return_lowercase_sha256_hex(self):
        fingerprint = self.fingerprint()

        self.assertEqual(len(fingerprint), 64)
        self.assertRegex(fingerprint, r"\A[0-9a-f]{64}\Z")

    def test_reordering_cart_items_preserves_fingerprint(self):
        original = self.fingerprint()
        reordered = self.fingerprint(
            cart_items=tuple(reversed(self.cart_items)),
        )

        self.assertEqual(original, reordered)

    def test_changing_delivery_address_changes_fingerprint(self):
        original = self.fingerprint()
        changed_address = self.fingerprint(delivery_address_id=8)

        self.assertNotEqual(original, changed_address)

    def test_changing_product_quantity_changes_fingerprint(self):
        original = self.fingerprint()
        changed_quantity = self.fingerprint(
            cart_items=(
                {"product_id": 9, "quantity": 3},
                {"product_id": 3, "quantity": 1},
            ),
        )

        self.assertNotEqual(original, changed_quantity)

    def test_changing_product_id_changes_fingerprint(self):
        original = self.fingerprint()
        changed_product = self.fingerprint(
            cart_items=(
                {"product_id": 8, "quantity": 2},
                {"product_id": 3, "quantity": 1},
            ),
        )

        self.assertNotEqual(original, changed_product)

    def test_zero_and_negative_ids_or_quantities_are_rejected(self):
        invalid_inputs = (
            (0, self.cart_items),
            (-1, self.cart_items),
            (self.delivery_address_id, ({"product_id": 0, "quantity": 1},)),
            (self.delivery_address_id, ({"product_id": -1, "quantity": 1},)),
            (self.delivery_address_id, ({"product_id": 1, "quantity": 0},)),
            (self.delivery_address_id, ({"product_id": 1, "quantity": -1},)),
        )

        for address_id, cart_items in invalid_inputs:
            with self.subTest(address_id=address_id, cart_items=cart_items):
                with self.assertRaises(ValidationError):
                    self.fingerprint(
                        delivery_address_id=address_id,
                        cart_items=cart_items,
                    )

    def test_boolean_ids_or_quantities_are_rejected(self):
        invalid_inputs = (
            (True, self.cart_items),
            (
                self.delivery_address_id,
                ({"product_id": True, "quantity": 1},),
            ),
            (
                self.delivery_address_id,
                ({"product_id": 1, "quantity": True},),
            ),
        )

        for address_id, cart_items in invalid_inputs:
            with self.subTest(address_id=address_id, cart_items=cart_items):
                with self.assertRaises(ValidationError):
                    self.fingerprint(
                        delivery_address_id=address_id,
                        cart_items=cart_items,
                    )

    def test_duplicate_product_ids_are_rejected(self):
        duplicate_items = (
            {"product_id": 3, "quantity": 1},
            {"product_id": 3, "quantity": 2},
        )

        with self.assertRaises(ValidationError):
            self.fingerprint(cart_items=duplicate_items)

    def test_invalid_cart_item_structures_are_rejected(self):
        invalid_cart_items = (
            None,
            [None],
            [(3, 1)],
            [{"quantity": 1}],
            [{"product_id": 3}],
        )

        for cart_items in invalid_cart_items:
            with self.subTest(cart_items=cart_items):
                with self.assertRaises(ValidationError):
                    _create_checkout_fingerprint(
                        delivery_address_id=self.delivery_address_id,
                        cart_items=cart_items,
                    )

    def test_repeated_identical_inputs_return_same_fingerprint(self):
        first = self.fingerprint()
        second = self.fingerprint()

        self.assertEqual(first, second)

    def test_v2_fingerprint_is_order_independent_and_excludes_price(self):
        cart_items = (
            {
                "product_id": 9,
                "quantity": 250,
                "measurement_type": "WEIGHT",
                "base_unit": "g",
                "package_size_quantity": None,
                "package_size_unit": None,
            },
            {
                "product_id": 3,
                "quantity": 500,
                "measurement_type": "VOLUME",
                "base_unit": "ml",
                "package_size_quantity": None,
                "package_size_unit": None,
            },
        )

        fingerprint = _create_checkout_fingerprint_v2(
            delivery_address_id=7,
            cart_items=tuple(reversed(cart_items)),
        )
        same_request = _create_checkout_fingerprint_v2(
            delivery_address_id=7,
            cart_items=(
                {**cart_items[0], "unit_price": "999.0000"},
                cart_items[1],
            ),
        )

        self.assertEqual(fingerprint, same_request)
        self.assertEqual(len(fingerprint), 64)
        self.assertRegex(fingerprint, r"\A[0-9a-f]{64}\Z")

    def test_v2_fingerprint_accepts_legacy_items_in_mixed_carts(self):
        measured_item = {
            "product_id": 9,
            "quantity": 250,
            "measurement_type": "WEIGHT",
            "base_unit": "g",
            "package_size_quantity": None,
            "package_size_unit": None,
        }
        legacy_item = {
            "product_id": 3,
            "quantity": 2,
            "measurement_type": None,
            "base_unit": None,
            "package_size_quantity": None,
            "package_size_unit": None,
        }

        fingerprint = _create_checkout_fingerprint_v2(
            delivery_address_id=7,
            cart_items=(measured_item, legacy_item),
        )
        reordered = _create_checkout_fingerprint_v2(
            delivery_address_id=7,
            cart_items=(legacy_item, measured_item),
        )

        self.assertEqual(fingerprint, reordered)


class CheckoutServiceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.customer = user_model.objects.create_user(
            email="checkout-customer@example.com",
            password="test-password",
        )
        self.other_customer = user_model.objects.create_user(
            email="other-checkout-customer@example.com",
            password="test-password",
        )
        self.stock_admin = user_model.objects.create_user(
            email="checkout-stock-admin@example.com",
            password="test-password",
        )
        self.stock_admin.is_staff = True
        self.stock_admin.save(update_fields=("is_staff",))
        stock_permissions = Permission.objects.filter(
            content_type__app_label="products",
            codename__in=("add_product", "adjust_product_stock"),
        )
        self.stock_admin.user_permissions.add(*stock_permissions)

        self.category = Category.objects.create(
            name="Checkout Produce",
            slug="checkout-produce",
        )
        self.apples = self.make_product(
            suffix="apples",
            name="Fresh Apples",
            sku="CHECKOUT-APPLE",
            price="100.00",
            initial_stock=20,
        )
        self.bananas = self.make_product(
            suffix="bananas",
            name="Fresh Bananas",
            sku="CHECKOUT-BANANA",
            price="399.00",
            initial_stock=20,
        )
        self.address = self.create_address(user=self.customer)

    def make_product(self, *, suffix, name, sku, price, initial_stock):
        product = create_product(
            actor=self.stock_admin,
            validated_data={
                "name": name,
                "slug": f"checkout-{suffix}",
                "sku": sku,
                "category": self.category,
                "price": Decimal(price),
                "initial_stock": initial_stock,
            },
        )
        product.measurement_type = "COUNT"
        product.base_unit = "pc"
        product.price_per_base_unit = Decimal(price)
        product.minimum_quantity = 1
        product.quantity_step = 1
        product.currency = "INR"
        product.stock_unit_verified = True
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
                "stock_unit_verified",
            )
        )
        return product

    def create_measured_product(
        self,
        *,
        suffix,
        measurement_type,
        base_unit,
        price_per_base_unit,
        initial_stock,
        minimum_quantity=1,
        quantity_step=1,
        package_size_quantity=None,
        package_size_unit=None,
        stock_unit_verified=True,
        price=None,
    ):
        product = create_product(
            actor=self.stock_admin,
            validated_data={
                "name": f"Measured {suffix}",
                "slug": f"checkout-measured-{suffix}",
                "sku": f"CHECKOUT-MEASURED-{suffix.upper()}",
                "category": self.category,
                "price": Decimal(price or "1.00"),
                "initial_stock": initial_stock,
            },
        )
        product.measurement_type = measurement_type
        product.base_unit = base_unit
        product.price_per_base_unit = Decimal(price_per_base_unit)
        product.minimum_quantity = minimum_quantity
        product.quantity_step = quantity_step
        product.package_size_quantity = package_size_quantity
        product.package_size_unit = package_size_unit
        product.currency = "INR"
        product.stock_unit_verified = stock_unit_verified
        product.save()
        return product

    def create_address(self, *, user, suffix="home"):
        return DeliveryAddress.objects.create(
            user=user,
            recipient_name=f"Recipient {suffix}",
            phone_number="9876543210",
            address_line1=f"{suffix} street",
            address_line2="",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560001",
            country="India",
            landmark="",
        )

    def add_to_cart(self, product=None, *, quantity=1):
        product = product or self.apples
        return add_cart_item(
            user=self.customer,
            product_id=product.pk,
            quantity=quantity,
        )

    def checkout(self, *, address=None, idempotency_key="checkout-test-key"):
        address = address or self.address
        return create_order_from_cart(
            customer=self.customer,
            delivery_address_id=address.pk,
            idempotency_key=idempotency_key,
        )

    def create_order_for_cancellation(
        self,
        *,
        customer=None,
        status=Order.Status.PENDING,
        items=None,
    ):
        customer = customer or self.customer
        if customer == self.customer:
            address = self.address
        else:
            address = self.create_address(
                user=customer,
                suffix=f"customer-{customer.pk}",
            )

        order_items = items or [(self.apples, 1)]
        for product, quantity in order_items:
            add_cart_item(
                user=customer,
                product_id=product.pk,
                quantity=quantity,
            )

        order = create_order_from_cart(
            customer=customer,
            delivery_address_id=address.pk,
            idempotency_key=(
                f"cancel-order-test-{customer.pk}-"
                f"{Order.objects.filter(customer=customer).count()}"
            ),
        )
        if status != Order.Status.PENDING:
            order.order_status = status
            order.save(update_fields=("order_status",))
        return order

    def grant_order_change_permission(self, user):
        permission = Permission.objects.get(
            codename="change_order",
            content_type__app_label="orders",
        )
        user.user_permissions.add(permission)
        return get_user_model().objects.get(pk=user.pk)

    def test_checkout_creates_pending_cod_order(self):
        self.add_to_cart()

        order = self.checkout()

        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertEqual(order.payment_method, Order.PaymentMethod.COD)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(order.customer, self.customer)

    def test_checkout_saves_order_item_snapshots(self):
        self.add_to_cart(quantity=2)

        order = self.checkout()

        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.product, self.apples)
        self.assertEqual(item.product_name, "Fresh Apples")
        self.assertEqual(item.product_sku, "CHECKOUT-APPLE")
        self.assertEqual(item.unit_price, Decimal("100.00"))
        self.assertEqual(item.quantity, 2)
        self.assertEqual(item.line_total, Decimal("200.00"))
        self.assertEqual(order.delivery_address, self.address)
        self.assertEqual(order.delivery_recipient_name, "Recipient home")
        self.assertEqual(order.delivery_address_line1, "home street")
        self.assertEqual(order.delivery_city, "Bengaluru")

    def test_checkout_succeeds_with_backfilled_measurement_snapshot(self):
        product = self.create_measured_product(
            suffix="backfilled-snapshot",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
            stock_unit_verified=True,
        )
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(
            cart=cart,
            product=product,
            quantity=250,
            measurement_type="WEIGHT",
            base_unit="g",
        )

        order = self.checkout()

        item = OrderItem.objects.get(order=order, product=product)
        self.assertEqual(item.measurement_type, "WEIGHT")
        self.assertEqual(item.base_unit, "g")
        self.assertEqual(item.quantity, 250)
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 750)

    def test_weight_checkout_uses_base_unit_price_and_snapshot(self):
        product = self.create_measured_product(
            suffix="weight",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        self.add_to_cart(product, quantity=250)

        order = self.checkout()

        item = OrderItem.objects.get(order=order)
        self.assertEqual(order.currency, "INR")
        self.assertEqual(order.fingerprint_version, 2)
        self.assertEqual(item.measurement_type, "WEIGHT")
        self.assertEqual(item.base_unit, "g")
        self.assertEqual(item.unit_price, Decimal("0.1800"))
        self.assertEqual(item.line_total, Decimal("45.00"))
        self.assertEqual(order.subtotal, Decimal("45.00"))
        self.assertEqual(order.shipping_amount, Decimal("40.00"))
        response_data = CheckoutOrderResponseSerializer(order).data
        self.assertEqual(response_data["currency"], "INR")
        self.assertEqual(response_data["items"][0]["unit_price"], "0.1800")
        self.assertEqual(response_data["items"][0]["measurement_type"], "WEIGHT")
        self.assertEqual(response_data["items"][0]["base_unit"], "g")
        self.assertIsNone(response_data["items"][0]["package_size_quantity"])
        self.assertIsNone(response_data["items"][0]["package_size_unit"])

    def test_volume_checkout_uses_base_unit_price(self):
        product = self.create_measured_product(
            suffix="volume",
            measurement_type="VOLUME",
            base_unit="ml",
            price_per_base_unit="0.0600",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        self.add_to_cart(product, quantity=500)

        order = self.checkout()

        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.measurement_type, "VOLUME")
        self.assertEqual(item.base_unit, "ml")
        self.assertEqual(item.line_total, Decimal("30.00"))
        self.assertEqual(order.subtotal, Decimal("30.00"))

    def test_count_checkout_uses_piece_quantity(self):
        product = self.create_measured_product(
            suffix="count",
            measurement_type="COUNT",
            base_unit="pc",
            price_per_base_unit="7.0000",
            initial_stock=10,
        )
        self.add_to_cart(product, quantity=2)

        order = self.checkout()

        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.measurement_type, "COUNT")
        self.assertEqual(item.base_unit, "pc")
        self.assertEqual(item.line_total, Decimal("14.00"))

    def test_package_checkout_snapshots_package_details(self):
        product = self.create_measured_product(
            suffix="package",
            measurement_type="PACKAGE",
            base_unit="pack",
            price_per_base_unit="180.0000",
            initial_stock=10,
            package_size_quantity=125,
            package_size_unit="g",
        )
        self.add_to_cart(product, quantity=2)

        order = self.checkout()

        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.measurement_type, "PACKAGE")
        self.assertEqual(item.base_unit, "pack")
        self.assertEqual(item.package_size_quantity, 125)
        self.assertEqual(item.package_size_unit, "g")
        self.assertEqual(item.line_total, Decimal("360.00"))
        response_data = CheckoutOrderResponseSerializer(order).data
        self.assertEqual(response_data["currency"], "INR")
        self.assertEqual(response_data["items"][0]["measurement_type"], "PACKAGE")
        self.assertEqual(response_data["items"][0]["base_unit"], "pack")
        self.assertEqual(response_data["items"][0]["package_size_quantity"], 125)
        self.assertEqual(response_data["items"][0]["package_size_unit"], "g")

    def test_measured_line_total_rounds_half_up(self):
        product = self.create_measured_product(
            suffix="half-up",
            measurement_type="COUNT",
            base_unit="pc",
            price_per_base_unit="0.0050",
            initial_stock=5,
        )
        self.add_to_cart(product, quantity=1)

        order = self.checkout()

        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.line_total, Decimal("0.01"))
        self.assertEqual(order.subtotal, Decimal("0.01"))
        item.full_clean()

    def test_measured_line_total_must_match_rounded_amount(self):
        product = self.create_measured_product(
            suffix="invalid-line-total",
            measurement_type="COUNT",
            base_unit="pc",
            price_per_base_unit="0.0050",
            initial_stock=5,
        )
        self.add_to_cart(product, quantity=1)
        order = self.checkout()
        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.line_total, Decimal("0.01"))

        item.line_total = Decimal("0.02")
        with self.assertRaises(ValidationError):
            item.full_clean()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                item.save(update_fields=("line_total",))

        item.refresh_from_db()
        self.assertEqual(item.line_total, Decimal("0.01"))

    def test_measured_quantity_below_minimum_or_off_step_is_rejected(self):
        for suffix, quantity in (("minimum", 200), ("step", 300)):
            with self.subTest(suffix=suffix):
                product = self.create_measured_product(
                    suffix=suffix,
                    measurement_type="WEIGHT",
                    base_unit="g",
                    price_per_base_unit="0.1800",
                    initial_stock=1000,
                    minimum_quantity=250,
                    quantity_step=250,
                )
                cart = Cart.objects.create(user=self.customer)
                CartItem.objects.create(
                    cart=cart,
                    product=product,
                    quantity=quantity,
                    measurement_type="WEIGHT",
                    base_unit="g",
                )

                with self.assertRaises(ValidationError):
                    self.checkout()

                self.assertFalse(Order.objects.filter(customer=self.customer).exists())
                product.refresh_from_db()
                self.assertEqual(product.stock_quantity, 1000)
                cart.delete()

    def test_checkout_revalidates_minimum_and_step_after_cart_add(self):
        for suffix, field, changed_value in (
            ("changed-minimum", "minimum_quantity", 750),
            ("changed-step", "quantity_step", 300),
        ):
            with self.subTest(field=field):
                product = self.create_measured_product(
                    suffix=suffix,
                    measurement_type="WEIGHT",
                    base_unit="g",
                    price_per_base_unit="0.1800",
                    initial_stock=1000,
                    minimum_quantity=250,
                    quantity_step=250,
                )
                self.add_to_cart(product, quantity=500)
                setattr(product, field, changed_value)
                product.save(update_fields=(field,))
                initial_ledger_count = InventoryTransaction.objects.filter(
                    product=product,
                ).count()

                with self.assertRaises(ValidationError):
                    self.checkout(idempotency_key=f"changed-{field}")

                self.assertFalse(
                    Order.objects.filter(customer=self.customer).exists()
                )
                product.refresh_from_db()
                self.assertEqual(product.stock_quantity, 1000)
                self.assertEqual(
                    InventoryTransaction.objects.filter(product=product).count(),
                    initial_ledger_count,
                )
                self.assertTrue(
                    CartItem.objects.filter(
                        cart__user=self.customer,
                        product=product,
                    ).exists()
                )
                Cart.objects.filter(user=self.customer).delete()

    def test_unverified_measured_stock_is_rejected(self):
        product = self.create_measured_product(
            suffix="unverified",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
            stock_unit_verified=False,
        )
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(
            cart=cart,
            product=product,
            quantity=250,
            measurement_type="WEIGHT",
            base_unit="g",
        )

        with self.assertRaises(ValidationError):
            self.checkout()

        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)

    def test_insufficient_verified_stock_is_rejected(self):
        product = self.create_measured_product(
            suffix="insufficient",
            measurement_type="VOLUME",
            base_unit="ml",
            price_per_base_unit="0.0600",
            initial_stock=499,
            minimum_quantity=250,
            quantity_step=250,
        )
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(
            cart=cart,
            product=product,
            quantity=500,
            measurement_type="VOLUME",
            base_unit="ml",
        )

        with self.assertRaises(ValidationError):
            self.checkout()

        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 499)

    def test_stale_cart_measurement_snapshot_is_rejected(self):
        product = self.create_measured_product(
            suffix="stale",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        self.add_to_cart(product, quantity=250)
        CartItem.objects.filter(cart__user=self.customer).update(
            measurement_type="VOLUME",
            base_unit="ml",
        )

        with self.assertRaises(ValidationError):
            self.checkout()

        self.assertFalse(Order.objects.filter(customer=self.customer).exists())

    def test_legacy_unconfigured_product_preserves_checkout_behavior(self):
        self.apples.measurement_type = None
        self.apples.base_unit = None
        self.apples.price_per_base_unit = None
        self.apples.minimum_quantity = None
        self.apples.quantity_step = None
        self.apples.currency = None
        self.apples.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
            )
        )
        self.add_to_cart(self.apples, quantity=2)

        order = self.checkout(idempotency_key="legacy-checkout")

        item = OrderItem.objects.get(order=order, product=self.apples)
        self.assertEqual(order.fingerprint_version, 1)
        self.assertEqual(order.subtotal, Decimal("200.00"))
        self.assertEqual(item.unit_price, Decimal("100.0000"))
        self.assertEqual(item.quantity, 2)
        self.assertEqual(item.line_total, Decimal("200.00"))
        self.assertIsNone(item.measurement_type)
        self.assertIsNone(item.base_unit)
        self.assertEqual(
            CheckoutOrderItemSerializer(item).data["unit_price"],
            "100.00",
        )
        self.apples.refresh_from_db()
        self.assertEqual(self.apples.stock_quantity, 18)

    def test_mixed_measured_and_legacy_cart_checks_out_and_retries(self):
        measured_product = self.create_measured_product(
            suffix="mixed-measured",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        self.apples.measurement_type = None
        self.apples.base_unit = None
        self.apples.price_per_base_unit = None
        self.apples.minimum_quantity = None
        self.apples.quantity_step = None
        self.apples.currency = None
        self.apples.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
            )
        )

        self.add_to_cart(measured_product, quantity=250)
        self.add_to_cart(self.apples, quantity=1)
        cart_data = CartSerializer(
            Cart.objects.get(user=self.customer),
        ).data
        self.assertEqual(cart_data["subtotal"], "145.00")
        cart_lines = {
            item["product_id"]: item["line_total"]
            for item in cart_data["items"]
        }
        original_stock = {
            measured_product.pk: measured_product.stock_quantity,
            self.apples.pk: self.apples.stock_quantity,
        }

        order = self.checkout(idempotency_key="checkout-mixed-cart")

        measured_product.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.fingerprint_version, 2)
        self.assertEqual(order.subtotal, Decimal("145.00"))
        measured_item = OrderItem.objects.get(
            order=order,
            product=measured_product,
        )
        legacy_item = OrderItem.objects.get(order=order, product=self.apples)
        self.assertEqual(measured_item.line_total, Decimal(cart_lines[measured_product.pk]))
        self.assertEqual(legacy_item.line_total, Decimal(cart_lines[self.apples.pk]))
        self.assertEqual(measured_item.measurement_type, "WEIGHT")
        self.assertEqual(measured_item.base_unit, "g")
        self.assertIsNone(legacy_item.measurement_type)
        self.assertIsNone(legacy_item.base_unit)
        self.assertEqual(
            measured_product.stock_quantity,
            original_stock[measured_product.pk] - 250,
        )
        self.assertEqual(
            self.apples.stock_quantity,
            original_stock[self.apples.pk] - 1,
        )

        stock_after_checkout = {
            measured_product.pk: measured_product.stock_quantity,
            self.apples.pk: self.apples.stock_quantity,
        }
        self.add_to_cart(measured_product, quantity=250)
        self.add_to_cart(self.apples, quantity=1)
        retried_order = self.checkout(idempotency_key="checkout-mixed-cart")

        measured_product.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(retried_order.pk, order.pk)
        self.assertEqual(
            measured_product.stock_quantity,
            stock_after_checkout[measured_product.pk],
        )
        self.assertEqual(
            self.apples.stock_quantity,
            stock_after_checkout[self.apples.pk],
        )
        self.assertEqual(
            Order.objects.filter(customer=self.customer).count(),
            1,
        )

    def test_historical_v1_retry_returns_original_order_without_rededuction(self):
        self.apples.measurement_type = None
        self.apples.base_unit = None
        self.apples.price_per_base_unit = None
        self.apples.minimum_quantity = None
        self.apples.quantity_step = None
        self.apples.currency = None
        self.apples.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
            )
        )

        quantity = 2
        self.add_to_cart(self.apples, quantity=quantity)
        idempotency_key = b"historical-v1-retry"
        request_fingerprint = _create_checkout_fingerprint(
            delivery_address_id=self.address.pk,
            cart_items=[
                {
                    "product_id": self.apples.pk,
                    "quantity": quantity,
                }
            ],
        )
        existing_order = Order.objects.create(
            order_number="HISTORICAL-V1-RETRY",
            customer=self.customer,
            delivery_address=self.address,
            delivery_recipient_name=self.address.recipient_name,
            delivery_phone_number=self.address.phone_number,
            delivery_address_line1=self.address.address_line1,
            delivery_address_line2=self.address.address_line2,
            delivery_city=self.address.city,
            delivery_state=self.address.state,
            delivery_postal_code=self.address.postal_code,
            delivery_country=self.address.country,
            delivery_landmark=self.address.landmark,
            subtotal=Decimal("200.00"),
            shipping_amount=Decimal("40.00"),
            tax_amount=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("240.00"),
            payment_method=Order.PaymentMethod.COD,
            payment_status=Order.PaymentStatus.PENDING,
            order_status=Order.Status.PENDING,
            idempotency_key=idempotency_key,
            fingerprint_version=1,
            request_fingerprint=request_fingerprint,
        )
        OrderItem.objects.create(
            order=existing_order,
            product=self.apples,
            product_name=self.apples.name,
            product_sku=self.apples.sku,
            unit_price=Decimal("100.00"),
            quantity=quantity,
            line_total=Decimal("200.00"),
        )
        original_stock = self.apples.stock_quantity
        original_order_count = Order.objects.filter(customer=self.customer).count()

        retried_order = create_order_from_cart(
            customer=self.customer,
            delivery_address_id=self.address.pk,
            idempotency_key="historical-v1-retry",
        )

        self.apples.refresh_from_db()
        self.assertEqual(retried_order.pk, existing_order.pk)
        self.assertEqual(self.apples.stock_quantity, original_stock)
        self.assertEqual(
            Order.objects.filter(customer=self.customer).count(),
            original_order_count,
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(order=existing_order).exists()
        )

    def test_checkout_charges_shipping_below_499(self):
        self.add_to_cart(quantity=1)

        order = self.checkout()

        self.assertEqual(order.subtotal, Decimal("100.00"))
        self.assertEqual(order.shipping_amount, Decimal("40.00"))
        self.assertEqual(order.total_amount, Decimal("140.00"))

    def test_checkout_has_free_shipping_at_499(self):
        self.add_to_cart(self.apples)
        self.add_to_cart(self.bananas)

        order = self.checkout()

        self.assertEqual(order.subtotal, Decimal("499.00"))
        self.assertEqual(order.shipping_amount, Decimal("0.00"))
        self.assertEqual(order.total_amount, Decimal("499.00"))

    def test_checkout_sets_tax_and_discount_to_zero(self):
        self.add_to_cart()

        order = self.checkout()

        self.assertEqual(order.tax_amount, Decimal("0.00"))
        self.assertEqual(order.discount_amount, Decimal("0.00"))

    def test_checkout_deducts_stock_and_creates_order_ledger_entry(self):
        self.add_to_cart(quantity=3)

        order = self.checkout()

        self.apples.refresh_from_db()
        self.assertEqual(self.apples.stock_quantity, 17)
        movement = InventoryTransaction.objects.get(
            order=order,
            product=self.apples,
            transaction_type=InventoryTransactionType.ORDER_DEDUCTED,
        )
        self.assertEqual(movement.quantity, 3)
        self.assertEqual(movement.previous_stock, 20)
        self.assertEqual(movement.new_stock, 17)
        self.assertEqual(movement.actor, self.customer)
        self.assertEqual(movement.actor_type, InventoryActorType.CUSTOMER)
        self.assertEqual(movement.source, InventorySource.ORDER_CHECKOUT)

    def test_successful_checkout_clears_the_cart(self):
        self.add_to_cart(quantity=2)

        order = self.checkout()

        self.assertFalse(
            CartItem.objects.filter(cart__user=self.customer).exists()
        )
        self.assertTrue(
            InventoryTransaction.objects.filter(
                order=order,
                transaction_type=InventoryTransactionType.ORDER_DEDUCTED,
            ).exists()
        )
        self.assertTrue(Cart.objects.filter(user=self.customer).exists())

    def test_empty_cart_is_rejected_for_a_new_checkout(self):
        with self.assertRaises(ValidationError):
            self.checkout()

        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.assertFalse(Cart.objects.filter(user=self.customer).exists())

    def test_another_customers_delivery_address_is_rejected(self):
        other_address = self.create_address(
            user=self.other_customer,
            suffix="other",
        )
        self.add_to_cart()

        with self.assertRaises(Http404):
            self.checkout(address=other_address)

        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.assertTrue(
            CartItem.objects.filter(cart__user=self.customer).exists()
        )

    def test_insufficient_stock_rolls_back_order_stock_ledger_and_cart(self):
        self.add_to_cart(quantity=4)
        adjust_stock_for_admin(
            product_id=self.apples.pk,
            transaction_type=InventoryTransactionType.STOCK_OUT,
            reason="Prepare insufficient-stock checkout test",
            actor=self.stock_admin,
            idempotency_token="checkout-insufficient-stock",
            quantity=17,
        )
        self.apples.refresh_from_db()
        transaction_count = InventoryTransaction.objects.count()

        with self.assertRaises(ValidationError):
            self.checkout()

        self.apples.refresh_from_db()
        self.assertEqual(self.apples.stock_quantity, 3)
        self.assertEqual(InventoryTransaction.objects.count(), transaction_count)
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.assertFalse(
            OrderItem.objects.filter(order__customer=self.customer).exists()
        )
        self.assertTrue(
            CartItem.objects.filter(cart__user=self.customer).exists()
        )

    def test_checkout_rolls_back_order_and_cart_when_stock_deduction_fails(self):
        self.add_to_cart(self.apples)
        self.add_to_cart(self.bananas)
        original_stock = {
            self.apples.pk: self.apples.stock_quantity,
            self.bananas.pk: self.bananas.stock_quantity,
        }
        transaction_count = InventoryTransaction.objects.count()
        attempted_order_ids = []

        def deduct_then_raise(*args, **kwargs):
            attempted_order_ids.append(kwargs["order_id"])
            deduct_stock_for_order(*args, **kwargs)
            raise RuntimeError("Failure after stock deduction")

        with patch(
            "products.services.deduct_stock_for_order",
            wraps=deduct_stock_for_order,
            side_effect=deduct_then_raise,
        ) as mocked_deduction:
            with self.assertRaisesRegex(
                RuntimeError,
                "Failure after stock deduction",
            ):
                self.checkout(
                    idempotency_key="checkout-fail-after-deduction"
                )

        mocked_deduction.assert_called_once()
        self.assertEqual(len(attempted_order_ids), 1)

        self.apples.refresh_from_db()
        self.bananas.refresh_from_db()
        self.assertEqual(
            self.apples.stock_quantity,
            original_stock[self.apples.pk],
        )
        self.assertEqual(
            self.bananas.stock_quantity,
            original_stock[self.bananas.pk],
        )
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.assertFalse(
            Order.objects.filter(pk=attempted_order_ids[0]).exists()
        )
        self.assertFalse(
            OrderItem.objects.filter(order_id=attempted_order_ids[0]).exists()
        )
        self.assertFalse(
            OrderItem.objects.filter(order__customer=self.customer).exists()
        )
        self.assertEqual(InventoryTransaction.objects.count(), transaction_count)
        self.assertEqual(
            CartItem.objects.filter(cart__user=self.customer).count(),
            2,
        )

    def test_same_key_and_cart_returns_existing_order_without_double_deduction(self):
        self.add_to_cart(quantity=2)
        original_order = self.checkout(idempotency_key="checkout-retry-same")
        self.add_to_cart(quantity=2)

        retried_order = self.checkout(idempotency_key="checkout-retry-same")

        self.apples.refresh_from_db()
        self.assertEqual(retried_order.pk, original_order.pk)
        self.assertEqual(self.apples.stock_quantity, 18)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order=original_order,
                transaction_type=InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)

    def test_v2_retry_replays_when_current_product_price_changes(self):
        product = self.create_measured_product(
            suffix="price-change",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        self.add_to_cart(product, quantity=250)
        original_order = self.checkout(
            idempotency_key="checkout-retry-price-change"
        )

        product.price_per_base_unit = Decimal("9.9999")
        product.save(update_fields=("price_per_base_unit",))
        product.refresh_from_db()
        self.add_to_cart(product, quantity=250)

        retried_order = self.checkout(
            idempotency_key="checkout-retry-price-change"
        )

        self.assertEqual(retried_order.pk, original_order.pk)
        original_item = OrderItem.objects.get(order=original_order)
        self.assertEqual(original_item.unit_price, Decimal("0.1800"))

    def test_same_key_with_different_nonempty_cart_is_rejected(self):
        self.add_to_cart(quantity=2)
        original_order = self.checkout(idempotency_key="checkout-retry-changed")
        self.add_to_cart(self.bananas)

        with self.assertRaises(ValidationError):
            self.checkout(idempotency_key="checkout-retry-changed")

        self.bananas.refresh_from_db()
        self.assertEqual(self.bananas.stock_quantity, 20)
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order=original_order,
                transaction_type=InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )
        self.assertTrue(
            CartItem.objects.filter(cart__user=self.customer).exists()
        )

    def test_same_key_with_empty_cart_returns_existing_order(self):
        original_order = self.checkout_with_items(
            idempotency_key="checkout-retry-empty"
        )
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity

        retried_order = self.checkout(idempotency_key="checkout-retry-empty")

        self.apples.refresh_from_db()
        self.assertEqual(retried_order.pk, original_order.pk)
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout)
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)
        self.assertFalse(
            CartItem.objects.filter(cart__user=self.customer).exists()
        )

    def test_same_key_with_different_address_is_rejected(self):
        self.checkout_with_items(idempotency_key="checkout-retry-address")
        other_address = self.create_address(user=self.customer, suffix="work")

        with self.assertRaises(ValidationError):
            self.checkout(
                address=other_address,
                idempotency_key="checkout-retry-address",
            )

        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)

    def test_customer_can_cancel_pending_order_and_create_audit_log(self):
        order = self.create_order_for_cancellation()

        cancelled_order = cancel_order(
            order_id=order.pk,
            customer=self.customer,
        )

        order.refresh_from_db()
        self.assertEqual(cancelled_order.pk, order.pk)
        self.assertEqual(order.order_status, Order.Status.CANCELLED)
        self.assertEqual(
            OrderAuditLog.objects.filter(order=order).count(),
            1,
        )
        audit_log = OrderAuditLog.objects.get(order=order)
        self.assertEqual(
            audit_log.change_type,
            OrderAuditLog.ChangeType.ORDER_STATUS,
        )
        self.assertEqual(
            audit_log.previous_value,
            Order.Status.PENDING,
        )
        self.assertEqual(audit_log.new_value, Order.Status.CANCELLED)
        self.assertEqual(audit_log.actor, self.customer)
        self.assertEqual(
            audit_log.actor_type,
            OrderAuditLog.ActorType.CUSTOMER,
        )
        self.assertEqual(audit_log.reason, "CUSTOMER_CANCELLATION")

    def test_customer_can_cancel_confirmed_order(self):
        order = self.create_order_for_cancellation(
            status=Order.Status.CONFIRMED,
        )

        cancelled_order = cancel_order(
            order_id=order.pk,
            customer=self.customer,
        )

        order.refresh_from_db()
        self.assertEqual(cancelled_order.order_status, Order.Status.CANCELLED)
        self.assertEqual(order.order_status, Order.Status.CANCELLED)
        audit_log = OrderAuditLog.objects.get(order=order)
        self.assertEqual(
            audit_log.previous_value,
            Order.Status.CONFIRMED,
        )
        self.assertEqual(audit_log.new_value, Order.Status.CANCELLED)

    def test_cancelling_another_customers_order_returns_not_found(self):
        other_order = self.create_order_for_cancellation(
            customer=self.other_customer,
        )

        with self.assertRaises(Http404):
            cancel_order(
                order_id=other_order.pk,
                customer=self.customer,
            )

        other_order.refresh_from_db()
        self.assertEqual(other_order.order_status, Order.Status.PENDING)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=other_order).exists()
        )

    def test_shipped_order_cannot_be_cancelled(self):
        order = self.create_order_for_cancellation(
            status=Order.Status.SHIPPED,
        )
        self.apples.refresh_from_db()
        stock_before_cancellation = self.apples.stock_quantity

        with self.assertRaises(ValidationError):
            cancel_order(order_id=order.pk, customer=self.customer)

        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.SHIPPED)
        self.assertEqual(self.apples.stock_quantity, stock_before_cancellation)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )

    def test_delivered_order_cannot_be_cancelled(self):
        order = self.create_order_for_cancellation(
            status=Order.Status.DELIVERED,
        )
        self.apples.refresh_from_db()
        stock_before_cancellation = self.apples.stock_quantity

        with self.assertRaises(ValidationError):
            cancel_order(order_id=order.pk, customer=self.customer)

        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.DELIVERED)
        self.assertEqual(self.apples.stock_quantity, stock_before_cancellation)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )

    def test_repeated_cancellation_does_not_restore_stock_twice(self):
        order = self.create_order_for_cancellation(
            items=[(self.apples, 2)],
        )

        cancel_order(order_id=order.pk, customer=self.customer)
        self.apples.refresh_from_db()
        stock_after_cancellation = self.apples.stock_quantity

        with self.assertRaises(ValidationError):
            cancel_order(order_id=order.pk, customer=self.customer)

        self.apples.refresh_from_db()
        self.assertEqual(
            self.apples.stock_quantity,
            stock_after_cancellation,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order=order,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            1,
        )
        self.assertEqual(
            OrderAuditLog.objects.filter(order=order).count(),
            1,
        )

    def test_measured_weight_cancellation_restores_250_base_units(self):
        product = self.create_measured_product(
            suffix="cancel-weight",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        order = self.create_order_for_cancellation(
            items=[(product, 250)],
        )
        item = order.items.get(product=product)
        self.assertEqual(item.quantity, 250)
        self.assertEqual(item.measurement_type, "WEIGHT")
        self.assertEqual(item.base_unit, "g")
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 750)

        cancel_order(order_id=order.pk, customer=self.customer)

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        restoration = InventoryTransaction.objects.get(
            order=order,
            product=product,
            transaction_type=InventoryTransactionType.ORDER_CANCELLED,
        )
        self.assertEqual(restoration.quantity, 250)
        self.assertEqual(restoration.previous_stock, 750)
        self.assertEqual(restoration.new_stock, 1000)

    def test_measured_volume_cancellation_restores_500_base_units(self):
        product = self.create_measured_product(
            suffix="cancel-volume",
            measurement_type="VOLUME",
            base_unit="ml",
            price_per_base_unit="0.0600",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        order = self.create_order_for_cancellation(
            items=[(product, 500)],
        )
        item = order.items.get(product=product)
        self.assertEqual(item.quantity, 500)
        self.assertEqual(item.measurement_type, "VOLUME")
        self.assertEqual(item.base_unit, "ml")
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 500)

        cancel_order(order_id=order.pk, customer=self.customer)

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        restoration = InventoryTransaction.objects.get(
            order=order,
            product=product,
            transaction_type=InventoryTransactionType.ORDER_CANCELLED,
        )
        self.assertEqual(restoration.quantity, 500)
        self.assertEqual(restoration.previous_stock, 500)
        self.assertEqual(restoration.new_stock, 1000)

    def test_measured_cancellation_uses_stored_item_quantity_after_reconfiguration(self):
        product = self.create_measured_product(
            suffix="cancel-reconfigured",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        order = self.create_order_for_cancellation(
            items=[(product, 250)],
        )

        product.measurement_type = "VOLUME"
        product.base_unit = "ml"
        product.price_per_base_unit = Decimal("0.0600")
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
            )
        )

        cancel_order(order_id=order.pk, customer=self.customer)

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        item = order.items.get(product=product)
        restoration = InventoryTransaction.objects.get(
            order=order,
            product=product,
            transaction_type=InventoryTransactionType.ORDER_CANCELLED,
        )
        self.assertEqual(item.quantity, 250)
        self.assertEqual(restoration.quantity, item.quantity)

    def test_measured_cancellation_restores_when_stock_unit_is_unverified(self):
        product = self.create_measured_product(
            suffix="cancel-unverified",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        order = self.create_order_for_cancellation(
            items=[(product, 250)],
        )
        product.stock_unit_verified = False
        product.save(update_fields=("stock_unit_verified",))

        cancel_order(order_id=order.pk, customer=self.customer)

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 1000)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order=order,
                product=product,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            1,
        )

    def test_measured_cancellation_retry_does_not_duplicate_restoration(self):
        product = self.create_measured_product(
            suffix="cancel-retry",
            measurement_type="WEIGHT",
            base_unit="g",
            price_per_base_unit="0.1800",
            initial_stock=1000,
            minimum_quantity=250,
            quantity_step=250,
        )
        order = self.create_order_for_cancellation(
            items=[(product, 250)],
        )

        cancel_order(order_id=order.pk, customer=self.customer)
        product.refresh_from_db()
        stock_after_cancellation = product.stock_quantity

        with self.assertRaises(ValidationError):
            cancel_order(order_id=order.pk, customer=self.customer)

        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, stock_after_cancellation)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order=order,
                product=product,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            1,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(order=order).count(),
            2,
        )

    def test_cancellation_restores_each_product_and_creates_one_ledger_entry(
        self,
    ):
        order = self.create_order_for_cancellation(
            items=[(self.apples, 3), (self.bananas, 2)],
        )

        cancel_order(order_id=order.pk, customer=self.customer)

        self.apples.refresh_from_db()
        self.bananas.refresh_from_db()
        self.assertEqual(self.apples.stock_quantity, 20)
        self.assertEqual(self.bananas.stock_quantity, 20)
        cancellation_entries = InventoryTransaction.objects.filter(
            order=order,
            transaction_type=InventoryTransactionType.ORDER_CANCELLED,
        )
        self.assertEqual(cancellation_entries.count(), 2)
        for item in order.items.all():
            entry = cancellation_entries.get(product=item.product)
            self.assertEqual(entry.quantity, item.quantity)
            self.assertEqual(
                entry.new_stock,
                entry.previous_stock + item.quantity,
            )

    def test_stock_restoration_failure_rolls_back_status_and_audit_log(self):
        order = self.create_order_for_cancellation(
            items=[(self.apples, 2)],
        )
        self.apples.refresh_from_db()
        stock_before_cancellation = self.apples.stock_quantity

        with patch(
            "products.services.restore_stock_for_cancelled_order",
            side_effect=RuntimeError("Stock restoration failed"),
        ) as mocked_restoration:
            with self.assertRaisesRegex(
                RuntimeError,
                "Stock restoration failed",
            ):
                cancel_order(
                    order_id=order.pk,
                    customer=self.customer,
                )

        mocked_restoration.assert_called_once_with(
            order_id=order.pk,
            customer=self.customer,
        )
        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertEqual(self.apples.stock_quantity, stock_before_cancellation)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                order=order,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).exists()
        )

    def test_audit_log_failure_rolls_back_status_and_preserves_stock(self):
        order = self.create_order_for_cancellation(
            items=[(self.apples, 2)],
        )
        self.apples.refresh_from_db()
        stock_before_cancellation = self.apples.stock_quantity

        with patch(
            "orders.models.OrderAuditLog.objects.create",
            side_effect=RuntimeError("Audit log creation failed"),
        ) as mocked_audit_creation:
            with self.assertRaisesRegex(
                RuntimeError,
                "Audit log creation failed",
            ):
                cancel_order(
                    order_id=order.pk,
                    customer=self.customer,
                )

        mocked_audit_creation.assert_called_once()
        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertEqual(self.apples.stock_quantity, stock_before_cancellation)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                order=order,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).exists()
        )

    def test_unauthenticated_customer_cannot_cancel_an_order(self):
        order = self.create_order_for_cancellation()

        with self.assertRaises(PermissionDenied):
            cancel_order(
                order_id=order.pk,
                customer=SimpleNamespace(is_authenticated=False),
            )

        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )

    def test_admin_can_make_each_allowed_order_status_transition(self):
        order = self.create_order_for_cancellation()
        admin = self.grant_order_change_permission(self.stock_admin)
        transitions = (
            (Order.Status.PENDING, Order.Status.CONFIRMED),
            (Order.Status.CONFIRMED, Order.Status.SHIPPED),
            (Order.Status.SHIPPED, Order.Status.DELIVERED),
        )
        self.apples.refresh_from_db()
        stock_before_updates = self.apples.stock_quantity
        inventory_entries_before_updates = InventoryTransaction.objects.filter(
            order=order,
        ).count()

        for previous_status, new_status in transitions:
            order = update_order_status(
                order_id=order.pk,
                admin=admin,
                new_status=new_status,
            )
            self.assertEqual(order.order_status, new_status)

        audit_logs = OrderAuditLog.objects.filter(order=order).order_by("pk")
        self.assertEqual(audit_logs.count(), len(transitions))
        for audit_log, (previous_status, new_status) in zip(
            audit_logs,
            transitions,
        ):
            self.assertEqual(
                audit_log.change_type,
                OrderAuditLog.ChangeType.ORDER_STATUS,
            )
            self.assertEqual(audit_log.previous_value, previous_status)
            self.assertEqual(audit_log.new_value, new_status)
            self.assertEqual(audit_log.actor, admin)
            self.assertEqual(
                audit_log.actor_type,
                OrderAuditLog.ActorType.ADMIN,
            )
            self.assertEqual(audit_log.reason, "ADMIN_STATUS_UPDATE")

        self.apples.refresh_from_db()
        self.assertEqual(self.apples.stock_quantity, stock_before_updates)
        self.assertEqual(
            InventoryTransaction.objects.filter(order=order).count(),
            inventory_entries_before_updates,
        )

    def test_admin_cannot_make_invalid_order_status_transitions(self):
        admin = self.grant_order_change_permission(self.stock_admin)
        invalid_transitions = (
            (Order.Status.PENDING, Order.Status.SHIPPED),
            (Order.Status.PENDING, Order.Status.CANCELLED),
            (Order.Status.CONFIRMED, Order.Status.DELIVERED),
            (Order.Status.SHIPPED, Order.Status.CONFIRMED),
            (Order.Status.DELIVERED, Order.Status.CONFIRMED),
            (Order.Status.CANCELLED, Order.Status.CONFIRMED),
        )

        for current_status, new_status in invalid_transitions:
            with self.subTest(
                current_status=current_status,
                new_status=new_status,
            ):
                order = self.create_order_for_cancellation(
                    status=current_status,
                )
                with self.assertRaises(ValidationError):
                    update_order_status(
                        order_id=order.pk,
                        admin=admin,
                        new_status=new_status,
                    )

                order.refresh_from_db()
                self.assertEqual(order.order_status, current_status)
                self.assertFalse(
                    OrderAuditLog.objects.filter(order=order).exists()
                )

    def test_order_status_update_requires_authenticated_staff_permission(self):
        order = self.create_order_for_cancellation()
        nonstaff_with_permission = self.grant_order_change_permission(
            self.customer,
        )
        unauthorized_admin = self.stock_admin
        unauthenticated_user = SimpleNamespace(
            is_authenticated=False,
            is_staff=False,
        )
        unauthorized_users = (
            unauthenticated_user,
            nonstaff_with_permission,
            unauthorized_admin,
        )

        for admin in unauthorized_users:
            with self.subTest(admin=admin):
                with self.assertRaises(PermissionDenied):
                    update_order_status(
                        order_id=order.pk,
                        admin=admin,
                        new_status=Order.Status.CONFIRMED,
                    )

        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )

    def test_order_status_update_returns_not_found_for_missing_order(self):
        admin = self.grant_order_change_permission(self.stock_admin)
        largest_order_id = (
            Order.objects.order_by("-pk")
            .values_list("pk", flat=True)
            .first()
            or 0
        )

        with self.assertRaises(Http404):
            update_order_status(
                order_id=largest_order_id + 1,
                admin=admin,
                new_status=Order.Status.CONFIRMED,
            )

    def test_audit_log_failure_rolls_back_order_status_update(self):
        order = self.create_order_for_cancellation()
        admin = self.grant_order_change_permission(self.stock_admin)
        self.apples.refresh_from_db()
        stock_before_update = self.apples.stock_quantity
        inventory_entries_before_update = InventoryTransaction.objects.filter(
            order=order,
        ).count()

        with patch(
            "orders.models.OrderAuditLog.objects.create",
            side_effect=RuntimeError("Audit log creation failed"),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Audit log creation failed",
            ):
                update_order_status(
                    order_id=order.pk,
                    admin=admin,
                    new_status=Order.Status.CONFIRMED,
                )

        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )
        self.assertEqual(self.apples.stock_quantity, stock_before_update)
        self.assertEqual(
            InventoryTransaction.objects.filter(order=order).count(),
            inventory_entries_before_update,
        )

    def checkout_with_items(self, *, idempotency_key):
        self.add_to_cart(quantity=2)
        return self.checkout(idempotency_key=idempotency_key)


class CheckoutAPITests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.customer = user_model.objects.create_user(
            email="checkout-api-customer@example.com",
            password="test-password",
        )
        self.other_customer = user_model.objects.create_user(
            email="other-checkout-api-customer@example.com",
            password="test-password",
        )
        self.stock_admin = user_model.objects.create_user(
            email="checkout-api-stock-admin@example.com",
            password="test-password",
        )
        self.stock_admin.is_staff = True
        self.stock_admin.save(update_fields=("is_staff",))
        add_product_permission = Permission.objects.get(
            codename="add_product",
            content_type__app_label="products",
        )
        self.stock_admin.user_permissions.add(add_product_permission)

        self.category = Category.objects.create(
            name="Checkout API Produce",
            slug="checkout-api-produce",
        )
        self.apples = self.make_product(
            suffix="apples",
            name="Fresh Apples",
            sku="CHECKOUT-API-APPLE",
            price="100.00",
        )
        self.bananas = self.make_product(
            suffix="bananas",
            name="Fresh Bananas",
            sku="CHECKOUT-API-BANANA",
            price="399.00",
        )
        self.address = self.create_address(user=self.customer)
        self.client = self.authenticated_client(self.customer)

    def make_product(self, *, suffix, name, sku, price):
        product = create_product(
            actor=self.stock_admin,
            validated_data={
                "name": name,
                "slug": f"checkout-api-{suffix}",
                "sku": sku,
                "category": self.category,
                "price": Decimal(price),
                "initial_stock": 20,
            },
        )
        product.measurement_type = "COUNT"
        product.base_unit = "pc"
        product.price_per_base_unit = Decimal(price)
        product.minimum_quantity = 1
        product.quantity_step = 1
        product.currency = "INR"
        product.stock_unit_verified = True
        product.save(
            update_fields=(
                "measurement_type",
                "base_unit",
                "price_per_base_unit",
                "minimum_quantity",
                "quantity_step",
                "currency",
                "stock_unit_verified",
            )
        )
        return product

    def create_address(self, *, user, suffix="home"):
        return DeliveryAddress.objects.create(
            user=user,
            recipient_name=f"Recipient {suffix}",
            phone_number="9876543210",
            address_line1=f"{suffix} street",
            address_line2="",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560001",
            country="India",
            landmark="",
        )

    def authenticated_client(self, user, *, enforce_csrf_checks=False):
        client = APIClient(enforce_csrf_checks=enforce_csrf_checks)
        self.assertTrue(
            client.login(email=user.email, password="test-password")
        )
        client.get("/api/v1/auth/csrf/")
        return client

    def checkout_url(self):
        return reverse("orders_checkout:checkout")

    def add_to_cart(self, product=None, *, quantity=1):
        product = product or self.apples
        return add_cart_item(
            user=self.customer,
            product_id=product.pk,
            quantity=quantity,
        )

    def post_checkout(
        self,
        *,
        client=None,
        payload=None,
        address=None,
        idempotency_key="checkout-api-key",
        send_idempotency_key=True,
        send_csrf_token=True,
    ):
        client = client or self.client
        if payload is None:
            address = address or self.address
            payload = {"delivery_address_id": address.pk}

        headers = {}
        if send_idempotency_key:
            headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
        if send_csrf_token:
            csrf_cookie = client.cookies.get("csrftoken")
            if csrf_cookie is not None:
                headers["HTTP_X_CSRFTOKEN"] = csrf_cookie.value

        return client.post(
            self.checkout_url(),
            payload,
            format="json",
            **headers,
        )

    def create_order_for_customer(
        self,
        customer=None,
        *,
        address=None,
        product=None,
        quantity=1,
    ):
        customer = customer or self.customer
        product = product or self.apples
        if address is None:
            if customer == self.customer:
                address = self.address
            else:
                address = self.create_address(
                    user=customer,
                    suffix=f"customer-{customer.pk}",
                )

        add_cart_item(
            user=customer,
            product_id=product.pk,
            quantity=quantity,
        )
        client = (
            self.client
            if customer == self.customer
            else self.authenticated_client(customer)
        )
        response = self.post_checkout(
            client=client,
            address=address,
            idempotency_key=(
                f"order-history-test-{customer.pk}-{Order.objects.count()}"
            ),
        )
        self.assertEqual(response.status_code, 201, response.data)
        return Order.objects.get(pk=response.data["id"])

    def order_history_url(self):
        return reverse("orders_checkout:order-history")

    def admin_order_list_url(self):
        return reverse("orders_checkout:admin-order-list")

    def admin_order_detail_url(self, order_id):
        return reverse(
            "orders_checkout:admin-order-detail",
            kwargs={"pk": order_id},
        )

    def admin_order_status_url(self, order_id):
        return reverse(
            "orders_checkout:admin-order-status-update",
            kwargs={"pk": order_id},
        )

    def grant_order_view_permission(self, user):
        permission = Permission.objects.get(
            codename="view_order",
            content_type__app_label="orders",
        )
        user.user_permissions.add(permission)

    def grant_order_change_permission(self, user):
        permission = Permission.objects.get(
            codename="change_order",
            content_type__app_label="orders",
        )
        user.user_permissions.add(permission)

    def patch_admin_order_status(
        self,
        order_id,
        payload,
        *,
        client=None,
        send_csrf_token=True,
    ):
        client = client or self.client
        headers = {}
        if send_csrf_token:
            csrf_cookie = client.cookies.get("csrftoken")
            if csrf_cookie is not None:
                headers["HTTP_X_CSRFTOKEN"] = csrf_cookie.value

        return client.patch(
            self.admin_order_status_url(order_id),
            payload,
            format="json",
            **headers,
        )

    def order_detail_url(self, order_id):
        return reverse(
            "orders_checkout:order-detail",
            kwargs={"pk": order_id},
        )

    def order_cancel_url(self, order_id):
        return reverse(
            "orders_checkout:order-cancel",
            kwargs={"pk": order_id},
        )

    def post_cancel_order(
        self,
        order_id,
        *,
        client=None,
        send_csrf_token=True,
    ):
        client = client or self.client
        headers = {}
        if send_csrf_token:
            csrf_cookie = client.cookies.get("csrftoken")
            if csrf_cookie is not None:
                headers["HTTP_X_CSRFTOKEN"] = csrf_cookie.value

        return client.post(
            self.order_cancel_url(order_id),
            {},
            format="json",
            **headers,
        )

    def create_order_with_items(self, items, *, idempotency_key):
        for product, quantity in items:
            self.add_to_cart(product, quantity=quantity)

        response = self.post_checkout(idempotency_key=idempotency_key)

        self.assertEqual(response.status_code, 201, response.data)
        return Order.objects.get(pk=response.data["id"])

    def test_checkout_requires_authentication(self):
        client = APIClient()
        client.get("/api/v1/auth/csrf/")

        response = self.post_checkout(client=client)

        self.assertEqual(response.status_code, 403)

    def test_checkout_requires_csrf_token(self):
        client = self.authenticated_client(
            self.customer,
            enforce_csrf_checks=True,
        )

        response = self.post_checkout(
            client=client,
            send_csrf_token=False,
        )

        self.assertEqual(response.status_code, 403)

    def test_checkout_requires_idempotency_key_header(self):
        response = self.post_checkout(send_idempotency_key=False)

        self.assertEqual(response.status_code, 400)

    def test_checkout_rejects_empty_idempotency_key_header(self):
        response = self.post_checkout(idempotency_key="")

        self.assertEqual(response.status_code, 400)

    def test_checkout_requires_delivery_address_id(self):
        response = self.post_checkout(payload={})

        self.assertEqual(response.status_code, 400)
        self.assertIn("delivery_address_id", response.data)

    def test_checkout_rejects_invalid_and_unknown_request_fields(self):
        invalid_payloads = (
            {"delivery_address_id": 0},
            {
                "delivery_address_id": self.address.pk,
                "customer_id": self.other_customer.pk,
            },
        )

        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.post_checkout(payload=payload)

                self.assertEqual(response.status_code, 400)

    def test_checkout_rejects_another_customers_delivery_address(self):
        other_address = self.create_address(
            user=self.other_customer,
            suffix="other",
        )
        self.add_to_cart()

        response = self.post_checkout(address=other_address)

        self.assertEqual(response.status_code, 404)

    def test_checkout_rejects_an_empty_cart(self):
        response = self.post_checkout()

        self.assertEqual(response.status_code, 400)

    def test_valid_checkout_returns_created_order_details(self):
        self.add_to_cart(quantity=2)

        response = self.post_checkout()

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["currency"], "INR")
        self.assertEqual(response.data["order_status"], Order.Status.PENDING)
        self.assertEqual(
            response.data["payment_method"],
            Order.PaymentMethod.COD,
        )
        self.assertEqual(
            response.data["payment_status"],
            Order.PaymentStatus.PENDING,
        )
        self.assertTrue(
            Order.objects.filter(
                pk=response.data["id"],
                customer=self.customer,
                order_number=response.data["order_number"],
            ).exists()
        )

    def test_checkout_response_contains_items_and_decimal_totals(self):
        self.add_to_cart(quantity=2)

        response = self.post_checkout()

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.data["items"],
            [
                {
                    "product_id": self.apples.pk,
                    "product_name": "Fresh Apples",
                    "product_sku": "CHECKOUT-API-APPLE",
                    "unit_price": "100.0000",
                    "quantity": 2,
                    "line_total": "200.00",
                    "measurement_type": "COUNT",
                    "base_unit": "pc",
                    "package_size_quantity": None,
                    "package_size_unit": None,
                }
            ],
        )
        for field in (
            "subtotal",
            "shipping_amount",
            "tax_amount",
            "discount_amount",
            "total_amount",
        ):
            with self.subTest(field=field):
                self.assertIsInstance(response.data[field], str)
                self.assertRegex(response.data[field], r"\A\d+\.\d{2}\Z")

        self.assertEqual(response.data["subtotal"], "200.00")
        self.assertEqual(response.data["shipping_amount"], "40.00")
        self.assertEqual(response.data["tax_amount"], "0.00")
        self.assertEqual(response.data["discount_amount"], "0.00")
        self.assertEqual(response.data["total_amount"], "240.00")

    def test_same_key_and_cart_retry_returns_existing_order(self):
        self.add_to_cart(quantity=2)
        first_response = self.post_checkout(
            idempotency_key="checkout-api-retry-same"
        )
        self.assertEqual(first_response.status_code, 201)
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity

        self.add_to_cart(quantity=2)
        retry_response = self.post_checkout(
            idempotency_key="checkout-api-retry-same"
        )

        self.apples.refresh_from_db()
        self.assertEqual(retry_response.status_code, 201)
        self.assertEqual(retry_response.data["id"], first_response.data["id"])
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order_id=first_response.data["id"],
                transaction_type=InventoryTransactionType.ORDER_DEDUCTED,
            ).count(),
            1,
        )

    def test_same_key_with_different_cart_returns_bad_request(self):
        self.add_to_cart(quantity=2)
        first_response = self.post_checkout(
            idempotency_key="checkout-api-retry-cart"
        )
        self.assertEqual(first_response.status_code, 201)
        self.add_to_cart(self.bananas)

        response = self.post_checkout(
            idempotency_key="checkout-api-retry-cart"
        )

        self.assertEqual(response.status_code, 400)

    def test_same_key_with_empty_cart_returns_existing_order(self):
        self.add_to_cart(quantity=2)
        first_response = self.post_checkout(
            idempotency_key="checkout-api-retry-empty"
        )
        self.assertEqual(first_response.status_code, 201)
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity

        retry_response = self.post_checkout(
            idempotency_key="checkout-api-retry-empty"
        )

        self.apples.refresh_from_db()
        self.assertEqual(retry_response.status_code, 201)
        self.assertEqual(retry_response.data["id"], first_response.data["id"])
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout)

    def test_same_key_with_different_address_returns_bad_request(self):
        self.add_to_cart(quantity=2)
        first_response = self.post_checkout(
            idempotency_key="checkout-api-retry-address"
        )
        self.assertEqual(first_response.status_code, 201)
        other_address = self.create_address(
            user=self.customer,
            suffix="work",
        )

        response = self.post_checkout(
            address=other_address,
            idempotency_key="checkout-api-retry-address",
        )

        self.assertEqual(response.status_code, 400)

    def test_successful_checkout_clears_the_customer_cart(self):
        self.add_to_cart(quantity=2)

        response = self.post_checkout()

        self.assertEqual(response.status_code, 201)
        self.assertFalse(
            CartItem.objects.filter(cart__user=self.customer).exists()
        )

    def test_order_history_requires_authentication(self):
        client = APIClient()
        client.get("/api/v1/auth/csrf/")

        response = client.get(self.order_history_url())

        self.assertEqual(response.status_code, 403)

    def test_order_detail_requires_authentication(self):
        order = self.create_order_for_customer()
        client = APIClient()
        client.get("/api/v1/auth/csrf/")

        response = client.get(self.order_detail_url(order.pk))

        self.assertEqual(response.status_code, 403)

    def test_authenticated_customer_can_get_order_history(self):
        self.create_order_for_customer()

        response = self.client.get(self.order_history_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["currency"], "INR")

    def test_empty_order_history_returns_an_empty_list(self):
        response = self.client.get(self.order_history_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_order_history_contains_only_the_customers_orders(self):
        own_order = self.create_order_for_customer()
        self.create_order_for_customer(self.other_customer)

        response = self.client.get(self.order_history_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [order["id"] for order in response.data],
            [own_order.pk],
        )

    def test_order_history_is_newest_first(self):
        older_order = self.create_order_for_customer()
        newer_order = self.create_order_for_customer()
        older_time = timezone.now() - timedelta(days=2)
        newer_time = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=older_order.pk).update(
            created_at=older_time,
        )
        Order.objects.filter(pk=newer_order.pk).update(
            created_at=newer_time,
        )

        response = self.client.get(self.order_history_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [order["id"] for order in response.data],
            [newer_order.pk, older_order.pk],
        )

    def test_order_history_uses_descending_primary_key_for_timestamp_ties(self):
        first_order = self.create_order_for_customer()
        second_order = self.create_order_for_customer()
        same_time = timezone.now() - timedelta(days=1)
        Order.objects.filter(
            pk__in=(first_order.pk, second_order.pk),
        ).update(created_at=same_time)

        response = self.client.get(self.order_history_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [order["id"] for order in response.data],
            sorted(
                (first_order.pk, second_order.pk),
                reverse=True,
            ),
        )

    def test_customer_can_retrieve_their_order_details(self):
        order = self.create_order_for_customer()

        response = self.client.get(self.order_detail_url(order.pk))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], order.pk)
        self.assertEqual(response.data["order_number"], order.order_number)

    def test_customer_gets_not_found_for_another_customers_order(self):
        other_order = self.create_order_for_customer(self.other_customer)

        response = self.client.get(self.order_detail_url(other_order.pk))

        self.assertEqual(response.status_code, 404)

    def test_customer_gets_not_found_for_a_nonexistent_order(self):
        largest_order_id = (
            Order.objects.order_by("-pk")
            .values_list("pk", flat=True)
            .first()
            or 0
        )

        response = self.client.get(
            self.order_detail_url(largest_order_id + 1)
        )

        self.assertEqual(response.status_code, 404)

    def test_order_detail_contains_item_snapshots_and_monetary_totals(self):
        order = self.create_order_for_customer(quantity=2)

        response = self.client.get(self.order_detail_url(order.pk))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["items"],
            [
                {
                    "product_id": self.apples.pk,
                    "product_name": "Fresh Apples",
                    "product_sku": "CHECKOUT-API-APPLE",
                    "unit_price": "100.0000",
                    "quantity": 2,
                    "line_total": "200.00",
                    "measurement_type": "COUNT",
                    "base_unit": "pc",
                    "package_size_quantity": None,
                    "package_size_unit": None,
                }
            ],
        )
        self.assertEqual(response.data["subtotal"], "200.00")
        self.assertEqual(response.data["shipping_amount"], "40.00")
        self.assertEqual(response.data["tax_amount"], "0.00")
        self.assertEqual(response.data["discount_amount"], "0.00")
        self.assertEqual(response.data["total_amount"], "240.00")
        self.assertEqual(response.data["currency"], "INR")

    def test_order_detail_contains_saved_delivery_address_snapshot(self):
        order = self.create_order_for_customer()

        response = self.client.get(self.order_detail_url(order.pk))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["delivery_recipient_name"], "Recipient home")
        self.assertEqual(response.data["delivery_phone_number"], "9876543210")
        self.assertEqual(response.data["delivery_address_line1"], "home street")
        self.assertEqual(response.data["delivery_address_line2"], "")
        self.assertEqual(response.data["delivery_city"], "Bengaluru")
        self.assertEqual(response.data["delivery_state"], "Karnataka")
        self.assertEqual(response.data["delivery_postal_code"], "560001")
        self.assertEqual(response.data["delivery_country"], "India")
        self.assertEqual(response.data["delivery_landmark"], "")

    def test_order_address_snapshot_is_unchanged_after_address_edit_and_delete(
        self,
    ):
        order = self.create_order_for_customer()
        original_snapshot = {
            "delivery_recipient_name": order.delivery_recipient_name,
            "delivery_phone_number": order.delivery_phone_number,
            "delivery_address_line1": order.delivery_address_line1,
            "delivery_address_line2": order.delivery_address_line2,
            "delivery_city": order.delivery_city,
            "delivery_state": order.delivery_state,
            "delivery_postal_code": order.delivery_postal_code,
            "delivery_country": order.delivery_country,
            "delivery_landmark": order.delivery_landmark,
        }
        self.address.recipient_name = "Updated Recipient"
        self.address.address_line1 = "Updated Street"
        self.address.save(update_fields=("recipient_name", "address_line1"))

        edited_response = self.client.get(self.order_detail_url(order.pk))

        self.assertEqual(edited_response.status_code, 200)
        self.assertEqual(
            {field: edited_response.data[field] for field in original_snapshot},
            original_snapshot,
        )

        self.address.delete()
        deleted_response = self.client.get(self.order_detail_url(order.pk))

        self.assertEqual(deleted_response.status_code, 200)
        self.assertEqual(
            {field: deleted_response.data[field] for field in original_snapshot},
            original_snapshot,
        )

    def test_order_history_does_not_expose_internal_fingerprint_fields(self):
        self.create_order_for_customer()

        response = self.client.get(self.order_history_url())

        self.assertEqual(response.status_code, 200)
        fields = response.data[0].keys()
        for field in (
            "idempotency_key",
            "fingerprint_version",
            "request_fingerprint",
        ):
            with self.subTest(field=field):
                self.assertNotIn(field, fields)

    def test_order_detail_does_not_expose_internal_fields(self):
        order = self.create_order_for_customer()

        response = self.client.get(self.order_detail_url(order.pk))

        self.assertEqual(response.status_code, 200)
        for field in (
            "customer",
            "customer_id",
            "idempotency_key",
            "fingerprint_version",
            "request_fingerprint",
            "inventory_transactions",
            "audit_logs",
        ):
            with self.subTest(field=field):
                self.assertNotIn(field, response.data)

    def test_order_cancellation_requires_authentication(self):
        order = self.create_order_for_customer()
        client = APIClient()
        client.get("/api/v1/auth/csrf/")

        response = self.post_cancel_order(
            order.pk,
            client=client,
            send_csrf_token=False,
        )

        self.assertEqual(response.status_code, 403)

    def test_order_cancellation_requires_csrf_token(self):
        order = self.create_order_for_customer()
        client = self.authenticated_client(
            self.customer,
            enforce_csrf_checks=True,
        )

        response = self.post_cancel_order(
            order.pk,
            client=client,
            send_csrf_token=False,
        )

        self.assertEqual(response.status_code, 403)

    def test_customer_can_cancel_own_pending_order_through_the_api(self):
        order = self.create_order_for_customer(quantity=2)
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity

        response = self.post_cancel_order(order.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], order.pk)
        self.assertEqual(response.data["order_number"], order.order_number)
        self.assertEqual(
            response.data["order_status"],
            Order.Status.CANCELLED,
        )
        self.assertEqual(len(response.data["items"]), 1)
        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.CANCELLED)
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout + 2)

    def test_customer_can_cancel_own_confirmed_order_through_the_api(self):
        order = self.create_order_for_customer()
        order.order_status = Order.Status.CONFIRMED
        order.save(update_fields=("order_status",))

        response = self.post_cancel_order(order.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["order_status"],
            Order.Status.CANCELLED,
        )

    def test_customer_cannot_cancel_another_customers_order(self):
        other_order = self.create_order_for_customer(self.other_customer)

        response = self.post_cancel_order(other_order.pk)

        self.assertEqual(response.status_code, 404)
        other_order.refresh_from_db()
        self.assertEqual(other_order.order_status, Order.Status.PENDING)

    def test_cancelling_a_nonexistent_order_returns_not_found(self):
        largest_order_id = (
            Order.objects.order_by("-pk")
            .values_list("pk", flat=True)
            .first()
            or 0
        )

        response = self.post_cancel_order(largest_order_id + 1)

        self.assertEqual(response.status_code, 404)

    def test_shipped_order_cannot_be_cancelled_through_the_api(self):
        order = self.create_order_for_customer()
        order.order_status = Order.Status.SHIPPED
        order.save(update_fields=("order_status",))
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity

        response = self.post_cancel_order(order.pk)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.SHIPPED)
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout)

    def test_delivered_order_cannot_be_cancelled_through_the_api(self):
        order = self.create_order_for_customer()
        order.order_status = Order.Status.DELIVERED
        order.save(update_fields=("order_status",))
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity

        response = self.post_cancel_order(order.pk)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.DELIVERED)
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout)

    def test_repeated_api_cancellation_does_not_restore_or_audit_twice(self):
        order = self.create_order_for_customer(quantity=2)

        first_response = self.post_cancel_order(order.pk)
        self.assertEqual(first_response.status_code, 200)
        self.apples.refresh_from_db()
        stock_after_cancellation = self.apples.stock_quantity

        second_response = self.post_cancel_order(order.pk)

        self.assertEqual(second_response.status_code, 400)
        self.apples.refresh_from_db()
        self.assertEqual(
            self.apples.stock_quantity,
            stock_after_cancellation,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(
                order=order,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).count(),
            1,
        )
        self.assertEqual(
            OrderAuditLog.objects.filter(order=order).count(),
            1,
        )

    def test_api_cancellation_creates_one_ledger_entry_per_order_item(self):
        order = self.create_order_with_items(
            [(self.apples, 2), (self.bananas, 3)],
            idempotency_key="cancel-api-multiple-items",
        )

        response = self.post_cancel_order(order.pk)

        self.assertEqual(response.status_code, 200)
        cancellation_entries = InventoryTransaction.objects.filter(
            order=order,
            transaction_type=InventoryTransactionType.ORDER_CANCELLED,
        )
        self.assertEqual(
            cancellation_entries.count(),
            order.items.count(),
        )
        for item in order.items.all():
            entry = cancellation_entries.get(product=item.product)
            self.assertEqual(entry.quantity, item.quantity)

    def test_api_cancellation_creates_one_customer_status_audit_log(self):
        order = self.create_order_for_customer()

        response = self.post_cancel_order(order.pk)

        self.assertEqual(response.status_code, 200)
        audit_logs = OrderAuditLog.objects.filter(order=order)
        self.assertEqual(audit_logs.count(), 1)
        audit_log = audit_logs.get()
        self.assertEqual(
            audit_log.change_type,
            OrderAuditLog.ChangeType.ORDER_STATUS,
        )
        self.assertEqual(
            audit_log.previous_value,
            Order.Status.PENDING,
        )
        self.assertEqual(audit_log.new_value, Order.Status.CANCELLED)
        self.assertEqual(audit_log.actor, self.customer)
        self.assertEqual(
            audit_log.actor_type,
            OrderAuditLog.ActorType.CUSTOMER,
        )
        self.assertEqual(audit_log.reason, "CUSTOMER_CANCELLATION")

    def test_stock_restoration_failure_returns_server_error_and_rolls_back(
        self,
    ):
        order = self.create_order_for_customer(quantity=2)
        self.apples.refresh_from_db()
        stock_after_checkout = self.apples.stock_quantity
        client = self.authenticated_client(self.customer)
        client.raise_request_exception = False

        with patch(
            "products.services.restore_stock_for_cancelled_order",
            side_effect=RuntimeError("Stock restoration failed"),
        ) as mocked_restoration:
            response = self.post_cancel_order(
                order.pk,
                client=client,
            )

        self.assertEqual(response.status_code, 500)
        mocked_restoration.assert_called_once_with(
            order_id=order.pk,
            customer=self.customer,
        )
        order.refresh_from_db()
        self.apples.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertEqual(self.apples.stock_quantity, stock_after_checkout)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )
        self.assertFalse(
            InventoryTransaction.objects.filter(
                order=order,
                transaction_type=InventoryTransactionType.ORDER_CANCELLED,
            ).exists()
        )

    def test_admin_order_list_requires_authentication(self):
        response = APIClient().get(self.admin_order_list_url())

        self.assertEqual(response.status_code, 403)

    def test_nonstaff_user_cannot_access_admin_order_list(self):
        self.grant_order_view_permission(self.customer)
        client = self.authenticated_client(self.customer)

        response = client.get(self.admin_order_list_url())

        self.assertEqual(response.status_code, 403)

    def test_staff_without_order_view_permission_cannot_access_admin_list(self):
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_list_url())

        self.assertEqual(response.status_code, 403)

    def test_staff_with_order_view_permission_can_list_orders(self):
        order = self.create_order_for_customer()
        self.grant_order_view_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], order.pk)
        self.assertEqual(
            response.data[0]["customer_email"],
            self.customer.email,
        )
        self.assertEqual(response.data[0]["order_number"], order.order_number)
        self.assertEqual(
            response.data[0]["order_status"],
            Order.Status.PENDING,
        )
        self.assertEqual(response.data[0]["payment_method"], "COD")
        self.assertEqual(response.data[0]["payment_status"], "PENDING")
        self.assertEqual(response.data[0]["subtotal"], "100.00")
        self.assertEqual(response.data[0]["shipping_amount"], "40.00")
        self.assertEqual(response.data[0]["tax_amount"], "0.00")
        self.assertEqual(response.data[0]["discount_amount"], "0.00")
        self.assertEqual(response.data[0]["total_amount"], "140.00")
        self.assertEqual(response.data[0]["currency"], "INR")
        self.assertIn("created_at", response.data[0])

    def test_admin_order_list_returns_newest_orders_first(self):
        older_order = self.create_order_for_customer()
        newer_order = self.create_order_for_customer()
        Order.objects.filter(pk=older_order.pk).update(
            created_at=timezone.now() - timedelta(days=2),
        )
        Order.objects.filter(pk=newer_order.pk).update(
            created_at=timezone.now() - timedelta(days=1),
        )
        self.grant_order_view_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data],
            [newer_order.pk, older_order.pk],
        )

    def test_admin_order_list_returns_an_empty_list_when_no_orders_exist(self):
        self.grant_order_view_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_admin_order_detail_requires_authentication(self):
        order = self.create_order_for_customer()

        response = APIClient().get(self.admin_order_detail_url(order.pk))

        self.assertEqual(response.status_code, 403)

    def test_nonstaff_user_cannot_access_admin_order_detail(self):
        order = self.create_order_for_customer()
        self.grant_order_view_permission(self.customer)
        client = self.authenticated_client(self.customer)

        response = client.get(self.admin_order_detail_url(order.pk))

        self.assertEqual(response.status_code, 403)

    def test_staff_without_order_view_permission_cannot_access_admin_detail(
        self,
    ):
        order = self.create_order_for_customer()
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_detail_url(order.pk))

        self.assertEqual(response.status_code, 403)

    def test_staff_with_permission_can_retrieve_admin_order_details(self):
        order = self.create_order_for_customer(quantity=2)
        self.grant_order_view_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_detail_url(order.pk))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], order.pk)
        self.assertEqual(response.data["order_number"], order.order_number)
        self.assertEqual(
            response.data["customer_email"],
            self.customer.email,
        )
        self.assertEqual(
            response.data["order_status"],
            Order.Status.PENDING,
        )
        self.assertEqual(response.data["payment_method"], "COD")
        self.assertEqual(response.data["payment_status"], "PENDING")
        self.assertEqual(response.data["subtotal"], "200.00")
        self.assertEqual(response.data["shipping_amount"], "40.00")
        self.assertEqual(response.data["tax_amount"], "0.00")
        self.assertEqual(response.data["discount_amount"], "0.00")
        self.assertEqual(response.data["total_amount"], "240.00")
        self.assertEqual(response.data["currency"], "INR")
        self.assertIn("created_at", response.data)

    def test_admin_order_detail_returns_not_found_for_invalid_id(self):
        self.grant_order_view_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)
        largest_order_id = (
            Order.objects.order_by("-pk")
            .values_list("pk", flat=True)
            .first()
            or 0
        )

        response = client.get(
            self.admin_order_detail_url(largest_order_id + 1)
        )

        self.assertEqual(response.status_code, 404)

    def test_admin_order_detail_includes_item_and_delivery_snapshots(self):
        order = self.create_order_for_customer(quantity=2)
        self.address.recipient_name = "Changed Recipient"
        self.address.address_line1 = "Changed Street"
        self.address.save(update_fields=("recipient_name", "address_line1"))
        self.address.delete()
        self.grant_order_view_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)

        response = client.get(self.admin_order_detail_url(order.pk))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["items"],
            [
                {
                    "product_id": self.apples.pk,
                    "product_name": "Fresh Apples",
                    "product_sku": "CHECKOUT-API-APPLE",
                    "unit_price": "100.0000",
                    "quantity": 2,
                    "line_total": "200.00",
                    "measurement_type": "COUNT",
                    "base_unit": "pc",
                    "package_size_quantity": None,
                    "package_size_unit": None,
                }
            ],
        )
        self.assertEqual(
            response.data["delivery_recipient_name"],
            "Recipient home",
        )
        self.assertEqual(
            response.data["delivery_phone_number"],
            "9876543210",
        )
        self.assertEqual(
            response.data["delivery_address_line1"],
            "home street",
        )
        self.assertEqual(response.data["delivery_address_line2"], "")
        self.assertEqual(response.data["delivery_city"], "Bengaluru")
        self.assertEqual(response.data["delivery_state"], "Karnataka")
        self.assertEqual(response.data["delivery_postal_code"], "560001")
        self.assertEqual(response.data["delivery_country"], "India")
        self.assertEqual(response.data["delivery_landmark"], "")

    def test_admin_order_status_update_requires_authentication(self):
        response = APIClient().patch(
            self.admin_order_status_url(1),
            {"order_status": Order.Status.CONFIRMED},
            format="json",
        )

        self.assertEqual(response.status_code, 403)

    def test_nonstaff_user_cannot_update_admin_order_status(self):
        order = self.create_order_for_customer()
        self.grant_order_change_permission(self.customer)
        client = self.authenticated_client(self.customer)

        response = self.patch_admin_order_status(
            order.pk,
            {"order_status": Order.Status.CONFIRMED},
            client=client,
        )

        self.assertEqual(response.status_code, 403)

    def test_staff_without_order_change_permission_cannot_update_status(self):
        order = self.create_order_for_customer()
        client = self.authenticated_client(self.stock_admin)

        response = self.patch_admin_order_status(
            order.pk,
            {"order_status": Order.Status.CONFIRMED},
            client=client,
        )

        self.assertEqual(response.status_code, 403)

    def test_admin_order_status_update_requires_csrf_token(self):
        order = self.create_order_for_customer()
        self.grant_order_change_permission(self.stock_admin)
        client = self.authenticated_client(
            self.stock_admin,
            enforce_csrf_checks=True,
        )

        response = self.patch_admin_order_status(
            order.pk,
            {"order_status": Order.Status.CONFIRMED},
            client=client,
            send_csrf_token=False,
        )

        self.assertEqual(response.status_code, 403)

    def test_staff_with_permission_can_update_valid_statuses(self):
        order = self.create_order_for_customer(quantity=2)
        self.grant_order_change_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)
        transitions = (
            Order.Status.CONFIRMED,
            Order.Status.SHIPPED,
            Order.Status.DELIVERED,
        )
        self.apples.refresh_from_db()
        stock_before_updates = self.apples.stock_quantity
        inventory_entries_before_updates = InventoryTransaction.objects.filter(
            order=order,
        ).count()

        for expected_status in transitions:
            response = self.patch_admin_order_status(
                order.pk,
                {"order_status": expected_status},
                client=client,
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["id"], order.pk)
            self.assertEqual(response.data["order_status"], expected_status)
            self.assertEqual(
                response.data["customer_email"],
                self.customer.email,
            )
            self.assertEqual(len(response.data["items"]), 1)
            self.assertEqual(response.data["currency"], "INR")

        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.DELIVERED)
        audit_logs = OrderAuditLog.objects.filter(order=order).order_by("pk")
        self.assertEqual(audit_logs.count(), 3)
        expected_audit_values = (
            (Order.Status.PENDING, Order.Status.CONFIRMED),
            (Order.Status.CONFIRMED, Order.Status.SHIPPED),
            (Order.Status.SHIPPED, Order.Status.DELIVERED),
        )
        for audit_log, (previous_status, new_status) in zip(
            audit_logs,
            expected_audit_values,
        ):
            self.assertEqual(
                audit_log.change_type,
                OrderAuditLog.ChangeType.ORDER_STATUS,
            )
            self.assertEqual(audit_log.previous_value, previous_status)
            self.assertEqual(audit_log.new_value, new_status)
            self.assertEqual(audit_log.actor, self.stock_admin)
            self.assertEqual(
                audit_log.actor_type,
                OrderAuditLog.ActorType.ADMIN,
            )
            self.assertEqual(audit_log.reason, "ADMIN_STATUS_UPDATE")

        self.apples.refresh_from_db()
        self.assertEqual(self.apples.stock_quantity, stock_before_updates)
        self.assertEqual(
            InventoryTransaction.objects.filter(order=order).count(),
            inventory_entries_before_updates,
        )

    def test_admin_order_status_update_rejects_invalid_transition(self):
        order = self.create_order_for_customer()
        self.grant_order_change_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)

        response = self.patch_admin_order_status(
            order.pk,
            {"order_status": Order.Status.SHIPPED},
            client=client,
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )

    def test_admin_order_status_update_rejects_invalid_request_fields(self):
        order = self.create_order_for_customer()
        self.grant_order_change_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)
        invalid_payloads = (
            {},
            {
                "order_status": Order.Status.CONFIRMED,
                "unexpected": "value",
            },
            {"order_status": "UNKNOWN"},
        )

        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.patch_admin_order_status(
                    order.pk,
                    payload,
                    client=client,
                )
                self.assertEqual(response.status_code, 400)

        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.Status.PENDING)
        self.assertFalse(
            OrderAuditLog.objects.filter(order=order).exists()
        )

    def test_admin_order_status_update_returns_not_found_for_missing_order(
        self,
    ):
        self.grant_order_change_permission(self.stock_admin)
        client = self.authenticated_client(self.stock_admin)
        largest_order_id = (
            Order.objects.order_by("-pk")
            .values_list("pk", flat=True)
            .first()
            or 0
        )

        response = self.patch_admin_order_status(
            largest_order_id + 1,
            {"order_status": Order.Status.CONFIRMED},
            client=client,
        )

        self.assertEqual(response.status_code, 404)


class DeliveryAddressAPITests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.customer = user_model.objects.create_user(
            email="address-customer@example.com",
            password="test-password",
        )
        self.other_customer = user_model.objects.create_user(
            email="other-address-customer@example.com",
            password="test-password",
        )
        self.client = self.authenticated_client(self.customer)

    def authenticated_client(self, user, *, enforce_csrf_checks=False):
        client = APIClient(enforce_csrf_checks=enforce_csrf_checks)
        self.assertTrue(
            client.login(email=user.email, password="test-password")
        )
        client.get("/api/v1/auth/csrf/")
        return client

    def address_list_url(self):
        return reverse("orders:delivery-address-list")

    def address_detail_url(self, address_id):
        return reverse(
            "orders:delivery-address-detail",
            kwargs={"pk": address_id},
        )

    def address_default_url(self, address_id):
        return reverse(
            "orders:delivery-address-default",
            kwargs={"pk": address_id},
        )

    def address_payload(self, **overrides):
        payload = {
            "recipient_name": "Fresh Mart Customer",
            "phone_number": "9876543210",
            "address_line1": "12 Market Road",
            "address_line2": "",
            "city": "Bengaluru",
            "state": "Karnataka",
            "postal_code": "560001",
            "country": "India",
            "landmark": "Near the clock tower",
        }
        payload.update(overrides)
        return payload

    def create_address(
        self,
        *,
        user=None,
        suffix="home",
        is_default=False,
    ):
        user = user or self.customer
        return DeliveryAddress.objects.create(
            user=user,
            recipient_name=f"Recipient {suffix}",
            phone_number="9876543210",
            address_line1=f"{suffix} street",
            address_line2="",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560001",
            country="India",
            landmark="",
            is_default=is_default,
        )

    def test_all_address_endpoints_require_authentication(self):
        address = self.create_address()
        anonymous_client = APIClient()

        self.assertEqual(
            anonymous_client.get(self.address_list_url()).status_code,
            403,
        )
        self.assertEqual(
            anonymous_client.post(
                self.address_list_url(),
                self.address_payload(),
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            anonymous_client.get(
                self.address_detail_url(address.pk)
            ).status_code,
            403,
        )
        self.assertEqual(
            anonymous_client.patch(
                self.address_detail_url(address.pk),
                {"city": "Mysuru"},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            anonymous_client.delete(
                self.address_detail_url(address.pk)
            ).status_code,
            403,
        )
        self.assertEqual(
            anonymous_client.post(
                self.address_default_url(address.pk),
                {},
                format="json",
            ).status_code,
            403,
        )

    def test_list_returns_only_the_authenticated_customers_addresses(self):
        own_addresses = [
            self.create_address(suffix="home"),
            self.create_address(suffix="work"),
        ]
        self.create_address(user=self.other_customer, suffix="other")

        response = self.client.get(self.address_list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {item["id"] for item in response.data},
            {address.pk for address in own_addresses},
        )
        self.assertTrue(
            all(item["user"] == self.customer.pk for item in response.data)
        )

    def test_customer_cannot_access_another_customers_address(self):
        other_address = self.create_address(
            user=self.other_customer,
            suffix="private",
            is_default=True,
        )
        other_client = self.authenticated_client(self.other_customer)

        responses = (
            self.client.get(self.address_detail_url(other_address.pk)),
            self.client.patch(
                self.address_detail_url(other_address.pk),
                {"city": "Mysuru"},
                format="json",
            ),
            self.client.delete(self.address_detail_url(other_address.pk)),
            self.client.post(
                self.address_default_url(other_address.pk),
                {},
                format="json",
            ),
        )

        self.assertEqual(
            [response.status_code for response in responses],
            [404] * 4,
        )
        other_address.refresh_from_db()
        self.assertEqual(other_address.city, "Bengaluru")
        self.assertTrue(other_address.is_default)
        self.assertEqual(
            other_client.get(
                self.address_detail_url(other_address.pk)
            ).status_code,
            200,
        )

    def test_customer_can_create_an_address(self):
        response = self.client.post(
            self.address_list_url(),
            self.address_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        address = DeliveryAddress.objects.get(pk=response.data["id"])
        self.assertEqual(address.user, self.customer)
        self.assertEqual(address.recipient_name, "Fresh Mart Customer")
        self.assertEqual(response.data["user"], self.customer.pk)
        self.assertFalse(address.is_default)

    def test_unknown_and_read_only_fields_are_rejected(self):
        supplied_fields = (
            ("unexpected", "value"),
            ("user", self.other_customer.pk),
            ("id", 100),
            ("default_address_user_id", self.customer.pk),
            ("created_at", "2026-01-01T00:00:00Z"),
            ("updated_at", "2026-01-01T00:00:00Z"),
        )
        for field, value in supplied_fields:
            with self.subTest(field=field):
                payload = self.address_payload(**{field: value})
                response = self.client.post(
                    self.address_list_url(),
                    payload,
                    format="json",
                )

                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)

        self.assertFalse(
            DeliveryAddress.objects.filter(user=self.customer).exists()
        )

    def test_partial_update_changes_only_submitted_fields(self):
        address = self.create_address()

        response = self.client.patch(
            self.address_detail_url(address.pk),
            {"city": "Mysuru"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["city"], "Mysuru")
        address.refresh_from_db()
        self.assertEqual(address.city, "Mysuru")
        self.assertEqual(address.address_line1, "home street")

    def test_setting_new_default_clears_previous_default(self):
        previous_default = self.create_address(
            suffix="previous",
            is_default=True,
        )
        new_default = self.create_address(suffix="new")

        response = self.client.post(
            self.address_default_url(new_default.pk),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        previous_default.refresh_from_db()
        new_default.refresh_from_db()
        self.assertFalse(previous_default.is_default)
        self.assertTrue(new_default.is_default)
        self.assertEqual(
            DeliveryAddress.objects.filter(
                user=self.customer,
                is_default=True,
            ).count(),
            1,
        )

    def test_deleting_default_promotes_oldest_remaining_address(self):
        default_address = self.create_address(
            suffix="default",
            is_default=True,
        )
        oldest = self.create_address(suffix="oldest")
        newer = self.create_address(suffix="newer")
        now = timezone.now()
        DeliveryAddress.objects.filter(pk=oldest.pk).update(
            created_at=now - timedelta(days=2)
        )
        DeliveryAddress.objects.filter(pk=newer.pk).update(
            created_at=now - timedelta(days=1)
        )

        response = self.client.delete(
            self.address_detail_url(default_address.pk)
        )

        self.assertEqual(response.status_code, 204)
        oldest.refresh_from_db()
        newer.refresh_from_db()
        self.assertTrue(oldest.is_default)
        self.assertFalse(newer.is_default)

    def test_deleting_non_default_preserves_current_default(self):
        default_address = self.create_address(
            suffix="default",
            is_default=True,
        )
        non_default = self.create_address(suffix="other")

        response = self.client.delete(
            self.address_detail_url(non_default.pk)
        )

        self.assertEqual(response.status_code, 204)
        default_address.refresh_from_db()
        self.assertTrue(default_address.is_default)
        self.assertEqual(
            DeliveryAddress.objects.filter(
                user=self.customer,
                is_default=True,
            ).count(),
            1,
        )

    def test_deleting_last_address_leaves_no_default(self):
        only_address = self.create_address(
            suffix="only",
            is_default=True,
        )

        response = self.client.delete(
            self.address_detail_url(only_address.pk)
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(
            DeliveryAddress.objects.filter(user=self.customer).exists()
        )
        self.assertFalse(
            DeliveryAddress.objects.filter(
                user=self.customer,
                is_default=True,
            ).exists()
        )

    def test_csrf_is_required_for_post_patch_and_delete(self):
        client = self.authenticated_client(
            self.customer,
            enforce_csrf_checks=True,
        )
        csrf_token = client.cookies["csrftoken"].value
        payload = self.address_payload()

        self.assertEqual(
            client.post(
                self.address_list_url(),
                payload,
                format="json",
            ).status_code,
            403,
        )
        created = client.post(
            self.address_list_url(),
            payload,
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(created.status_code, 201)
        address_url = self.address_detail_url(created.data["id"])
        default_url = self.address_default_url(created.data["id"])

        self.assertEqual(
            client.patch(
                address_url,
                {"city": "Mysuru"},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            client.patch(
                address_url,
                {"city": "Mysuru"},
                format="json",
                HTTP_X_CSRFTOKEN=csrf_token,
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                default_url,
                {},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            client.post(
                default_url,
                {},
                format="json",
                HTTP_X_CSRFTOKEN=csrf_token,
            ).status_code,
            200,
        )
        self.assertEqual(client.delete(address_url).status_code, 403)
        self.assertEqual(
            client.delete(
                address_url,
                HTTP_X_CSRFTOKEN=csrf_token,
            ).status_code,
            204,
        )

    def test_deleting_address_preserves_order_delivery_snapshot(self):
        address = self.create_address(suffix="snapshot")
        snapshot = {
            "delivery_recipient_name": "Historical Recipient",
            "delivery_phone_number": "1234567890",
            "delivery_address_line1": "44 Old Market Road",
            "delivery_address_line2": "Suite 3",
            "delivery_city": "Pune",
            "delivery_state": "Maharashtra",
            "delivery_postal_code": "411001",
            "delivery_country": "India",
            "delivery_landmark": "Opposite the old post office",
        }
        order = Order.objects.create(
            order_number="ADDRESS-SNAPSHOT-1",
            customer=self.customer,
            delivery_address=address,
            **snapshot,
            subtotal=Decimal("100.00"),
            shipping_amount=Decimal("40.00"),
            tax_amount=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_amount=Decimal("140.00"),
            idempotency_key=b"address-snapshot",
            fingerprint_version=1,
            request_fingerprint="a" * 64,
        )

        response = self.client.delete(
            self.address_detail_url(address.pk)
        )

        self.assertEqual(response.status_code, 204)
        order.refresh_from_db()
        self.assertIsNone(order.delivery_address_id)
        for field, expected_value in snapshot.items():
            with self.subTest(field=field):
                self.assertEqual(getattr(order, field), expected_value)

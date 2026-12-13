from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import DeliveryAddress, Order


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

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from products.models import Category, Product
from products.services import create_product


CATEGORIES = (
    ("Fruits", "fruits"),
    ("Vegetables", "vegetables"),
    ("Dairy", "dairy"),
    ("Pantry", "pantry"),
)

PRODUCTS = (
    ("Fresh Apples", "3.99", "fruits"),
    ("Fresh Oranges", "4.49", "fruits"),
    ("Bananas", "2.49", "fruits"),
    ("Strawberries", "5.99", "fruits"),
    ("Blueberries", "6.99", "fruits"),
    ("Watermelon", "7.99", "fruits"),
    ("Organic Lettuce", "2.49", "vegetables"),
    ("Carrots", "1.99", "vegetables"),
    ("Broccoli", "2.99", "vegetables"),
    ("Bell Peppers", "3.49", "vegetables"),
    ("Tomatoes", "2.79", "vegetables"),
    ("Potatoes", "1.79", "vegetables"),
    ("Milk (1L)", "3.49", "dairy"),
    ("Cheddar Cheese", "5.99", "dairy"),
    ("Yogurt", "2.49", "dairy"),
    ("Butter", "4.99", "dairy"),
    ("Eggs (12pc)", "3.99", "dairy"),
    ("Cream", "3.79", "dairy"),
    ("Bread", "2.49", "pantry"),
    ("Pasta", "1.99", "pantry"),
    ("Rice", "2.99", "pantry"),
    ("Olive Oil", "8.99", "pantry"),
    ("Cereal", "3.49", "pantry"),
    ("Coffee", "9.99", "pantry"),
)


class Command(BaseCommand):
    help = "Seed the existing Fresh Mart frontend sample products."

    def add_arguments(self, parser):
        parser.add_argument(
            "--actor-email",
            required=True,
            help="Email of an existing active staff user with products.add_product.",
        )

    def handle(self, *args, **options):
        actor = self._get_authorized_actor(options["actor_email"])
        categories_created = 0
        categories_reused = 0
        products_created = 0
        products_skipped = 0

        try:
            with transaction.atomic():
                categories = {}
                for name, slug in CATEGORIES:
                    category, created = self._get_or_create_category(name, slug)
                    categories[slug] = category
                    if created:
                        categories_created += 1
                    else:
                        categories_reused += 1

                for name, price, category_slug in PRODUCTS:
                    category = categories[category_slug]
                    product_slug = f"{category_slug}-{slugify(name)}"
                    sku = f"FM-{product_slug.upper()}"

                    if self._existing_product_matches(
                        name=name,
                        category=category,
                        slug=product_slug,
                        sku=sku,
                    ):
                        products_skipped += 1
                        continue

                    create_product(
                        validated_data={
                            "name": name,
                            "slug": product_slug,
                            "sku": sku,
                            "category": category,
                            "price": Decimal(price),
                            "initial_stock": 0,
                        },
                        actor=actor,
                    )
                    products_created += 1
        except CommandError as exc:
            raise CommandError(
                f"{exc} All records created by this run were rolled back."
            ) from exc
        except (IntegrityError, PermissionDenied, ValidationError) as exc:
            raise CommandError(
                f"Seeding failed: {exc} All records created by this run "
                "were rolled back."
            ) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Categories: {categories_created} created, "
                f"{categories_reused} reused; products: {products_created} "
                f"created, {products_skipped} skipped."
            )
        )

    @staticmethod
    def _get_authorized_actor(email):
        user_model = get_user_model()
        try:
            actor = user_model._default_manager.get(email=email.strip())
        except user_model.DoesNotExist as exc:
            raise CommandError(
                "No user exists with the supplied actor email."
            ) from exc

        if (
            not actor.is_active
            or not actor.is_staff
            or not actor.has_perm("products.add_product")
        ):
            raise CommandError(
                "The actor must be active, staff, and have products.add_product."
            )
        return actor

    @staticmethod
    def _get_or_create_category(name, slug):
        category_by_name = Category.objects.filter(name=name).first()
        category_by_slug = Category.objects.filter(slug=slug).first()

        if category_by_name is None and category_by_slug is None:
            return Category.objects.create(name=name, slug=slug), True

        if (
            category_by_name is not None
            and category_by_name == category_by_slug
            and category_by_name.name == name
            and category_by_name.slug == slug
        ):
            if not category_by_name.is_active:
                raise CommandError(
                    f"Category {name!r} exists but is inactive; it was not changed."
                )
            return category_by_name, False

        raise CommandError(
            f"Category name/slug conflict for {name!r} ({slug!r}); "
            "existing category data was not changed."
        )

    @staticmethod
    def _existing_product_matches(*, name, category, slug, sku):
        named_products = list(
            Product.objects.filter(name=name, category=category)[:2]
        )
        product_by_slug = Product.objects.filter(slug=slug).first()
        product_by_sku = Product.objects.filter(sku=sku).first()

        matches = {
            product.pk: product
            for product in named_products + [product_by_slug, product_by_sku]
            if product is not None
        }
        if not matches:
            return False

        if (
            len(named_products) == 1
            and product_by_slug is not None
            and product_by_sku is not None
            and len(matches) == 1
            and product_by_slug.pk == product_by_sku.pk
            and product_by_slug.pk == named_products[0].pk
        ):
            return True

        raise CommandError(
            f"Product name/slug/SKU conflict for {name!r}; "
            "existing product data was not changed."
        )

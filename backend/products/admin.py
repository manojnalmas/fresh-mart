from django.contrib import admin

from .models import Category, Product


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "is_active", "created_at")
    search_fields = ("name", "slug")
    list_filter = ("is_active",)
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("name",)


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "sku",
        "category",
        "price",
        "stock_quantity",
        "low_stock_threshold",
        "is_active",
    )
    search_fields = ("name", "sku", "slug")
    list_filter = ("category", "is_active")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("stock_quantity", "created_at", "updated_at")
    ordering = ("name",)
    list_select_related = ("category",)

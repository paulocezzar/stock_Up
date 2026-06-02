from django import forms
from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.shortcuts import render
from .models import (
    Department, Supplier, Product, SupplierPrice, Stocktake, StockLine,
    SuppressedRecipe, Customer, TrayDelivery, SaleProduct, Category,
)


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("name", "customer_type", "is_internal",
                    "department", "active")
    list_filter = ("customer_type", "is_internal", "department", "active")
    list_editable = ("is_internal",)
    search_fields = ("name", "location", "ordered_by")


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ("name",)
    filter_horizontal = ("members",)


class SupplierPriceInline(admin.TabularInline):
    model = SupplierPrice
    extra = 1
    readonly_fields = ("per_1000",)


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "department", "unit", "minimum")
    list_filter = ("department",)
    search_fields = ("code", "name")
    inlines = [SupplierPriceInline]


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name",)


class StockLineInline(admin.TabularInline):
    model = StockLine
    extra = 0
    autocomplete_fields = ("product",)


@admin.register(Stocktake)
class StocktakeAdmin(admin.ModelAdmin):
    list_display = ("__str__", "department", "date", "completed_by")
    list_filter = ("department",)
    inlines = [StockLineInline]


@admin.register(SupplierPrice)
class SupplierPriceAdmin(admin.ModelAdmin):
    list_display = ("product", "supplier", "pack_weight", "pack_price", "per_1000")
    search_fields = ("product__name", "supplier__name")
    list_filter = ("supplier",)


@admin.register(SuppressedRecipe)
class SuppressedRecipeAdmin(admin.ModelAdmin):
    """Recipe codes the UI has deleted. Delete a row here to un-suppress
    (the next bulk re-import will then re-create the recipe)."""
    list_display = ("code", "reason", "suppressed_at")
    search_fields = ("code", "reason")


@admin.register(TrayDelivery)
class TrayDeliveryAdmin(admin.ModelAdmin):
    """The tray ledger — trays out (and, later, collected) per customer-day.
    A read-window until the driver/return page exists."""
    list_display = ("customer", "order_date", "department", "trays_delivered",
                    "trays_collected", "packed_by", "updated_at")
    list_filter = ("department", "order_date")
    search_fields = ("customer__name",)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "parent", "sort_order", "active")
    list_filter = ("parent",)
    list_editable = ("sort_order", "active")
    ordering = ("sort_order", "name")
    search_fields = ("name",)
    # Explicit change-form fields so `parent` always appears on the add AND
    # edit pages (don't rely on the auto-generated field list). The dropdown is
    # limited to top-level categories in formfield_for_foreignkey below.
    fields = ("name", "parent", "sort_order", "active")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # The parent dropdown only offers top-level categories — a subcategory
        # can't be a parent — enforcing the two-level rule at the point of
        # entry. Category.clean() is the backstop (self-parent / has-children).
        if db_field.name == "parent":
            kwargs["queryset"] = Category.objects.filter(parent__isnull=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class CategoryAssignForm(forms.Form):
    """The intermediate-page form for the bulk 'assign to category' action.
    Carries the selected product ids through the round-trip and lets the
    operator pick one category to apply to all of them."""
    _selected_action = forms.CharField(widget=forms.MultipleHiddenInput)
    category = forms.ModelChoiceField(
        queryset=Category.objects.filter(active=True),
        required=False,
        help_text="Leave blank to clear the category (set Uncategorised).")


@admin.register(SaleProduct)
class SaleProductAdmin(admin.ModelAdmin):
    # Three bulk layers, cheapest first: (1) list_editable category dropdown
    # for grid-style inline assignment, (2) list_filter/search to work in
    # batches of like products, (3) the assign_to_category action to set a
    # whole filtered/searched selection in one POST. They compose — filter to
    # a family, select all, apply.
    list_display = ("name", "category", "department", "price", "active")
    list_filter = ("category", "department", "active")
    list_editable = ("category",)
    search_fields = ("name", "sage_number")
    actions = ("assign_to_category",)

    @admin.action(description="Assign selected products to a category…")
    def assign_to_category(self, request, queryset):
        if "apply" in request.POST:
            form = CategoryAssignForm(request.POST)
            if form.is_valid():
                category = form.cleaned_data["category"]
                n = queryset.update(category=category)
                label = category.name if category else "Uncategorised"
                self.message_user(request, f"{n} product(s) set to {label}.")
                return None  # fall through to the changelist
        else:
            form = CategoryAssignForm(initial={
                "_selected_action": request.POST.getlist(
                    ACTION_CHECKBOX_NAME),
            })
        return render(request, "admin/assign_category_action.html", {
            "products": queryset,
            "form": form,
            "title": "Assign category",
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
            "opts": self.model._meta,
        })

from django.contrib import admin, messages
from django.db import transaction

from app_kibershop.models import (
    Category, Product, OrderItem, Order, OrderOutbox, Cart, OrderAvailabilitySettings, RunningLine,
)
from app_kibershop.platform_orders import (
    OrderNotReady, confirm_payment, enqueue_cancellation, enqueue_order, requeue, schedule_resend,
)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name",)


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "price", "in_stock", "quantity_in_stock", "category")
    search_fields = ("name",)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 1
    fields = ["product", "product_name", "quantity", "price"]
    readonly_fields = ["product_name", "price"]


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    inlines = [OrderItemInline]
    list_display = ["id", "created_at", "child_name", "order_sum", "payment_status", "platform_status"]
    list_filter = ["payment_status", "created_at"]
    list_select_related = ["user", "outbox"]
    fields = ["user", "created_at", "payment_status", "platform_status"]
    readonly_fields = ["payment_status", "platform_status"]
    actions = ["confirm_payment", "resend_to_platform"]
    # search_fields = ['user__phone_number']

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("items__product")

    def child_name(self, obj):
        return obj.user.name

    child_name.short_description = "Ребёнок"
    child_name.admin_order_field = "user__name"

    def order_sum(self, obj):
        return obj.total_sum()

    order_sum.short_description = "Сумма"

    def platform_status(self, obj):
        return obj.outbox.status_text() if obj.outbox else "Не в очереди"

    platform_status.short_description = "Отправка на платформу"

    def save_model(self, request, obj, form, change):
        if not change:
            # Заказ вручную менеджер заводит, когда вопрос с кликоинами уже решён
            obj.payment_status = Order.PaymentStatus.PAID
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        # Именно здесь, а не в save_model: к этому моменту сохранены и позиции заказа
        super().save_related(request, form, formsets, change)
        try:
            enqueue_order(form.instance)
        except OrderNotReady as e:
            messages.warning(request, f"Заказ сохранён, но не отправлен на платформу: {e}.")

    def delete_model(self, request, obj):
        with transaction.atomic():
            outbox_id = obj.outbox_id
            super().delete_model(request, obj)
            enqueue_cancellation([outbox_id] if outbox_id else [])

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            outbox_ids = list(queryset.filter(outbox__isnull=False).values_list("outbox_id", flat=True))
            super().delete_queryset(request, queryset)
            enqueue_cancellation(outbox_ids)

    @admin.action(description="Подтвердить оплату и отправить на платформу", permissions=["change"])
    def confirm_payment(self, request, queryset):
        self._send_selected(request, queryset, confirm_payment)

    @admin.action(description="Отправить на платформу повторно", permissions=["change"])
    def resend_to_platform(self, request, queryset):
        self._send_selected(request, queryset, enqueue_order)

    @staticmethod
    def _send_selected(request, queryset, send):
        queued, skipped = 0, []
        for order in queryset:
            try:
                send(order, schedule=False)
                queued += 1
            except OrderNotReady as e:
                skipped.append(f"№{order.pk} ({e})")

        if queued:
            schedule_resend()
            messages.success(request, f"Поставлено в очередь на отправку: {queued}")
        if skipped:
            messages.warning(request, f"Не отправлены: {', '.join(skipped)}")


@admin.register(OrderOutbox)
class OrderOutboxAdmin(admin.ModelAdmin):
    """
    Очередь отправки, только для чтения. Здесь видны и отмены удалённых заказов.
    Удалять строки нельзя: заказ получил бы новый external_id и задвоился на платформе.
    """

    list_display = ("bot_order_id", "revision", "is_cancelled", "is_sent", "attempts", "last_error", "updated_at")
    list_filter = ("is_sent", "is_cancelled")
    search_fields = ("bot_order_id", "external_id")
    actions = ["resend"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Отправить на платформу повторно")
    def resend(self, request, queryset):
        outbox_ids = list(queryset.values_list("pk", flat=True))
        requeue(outbox_ids)
        messages.success(request, f"Поставлено в очередь на отправку: {len(outbox_ids)}")


@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    model = Cart


@admin.register(OrderAvailabilitySettings)
class OrderAvailabilitySettingsAdmin(admin.ModelAdmin):
    list_display = ("is_available", "unavailable_message")
    list_editable = ("is_available",)
    list_display_links = ("unavailable_message",)
    fields = ("is_available", "unavailable_message")


@admin.register(RunningLine)
class RunningLineAdmin(admin.ModelAdmin):
    list_display = ('id', 'text', 'is_active')
    list_editable = ('is_active',)
    list_filter = ('is_active',)
    search_fields = ('text',)
    list_per_page = 20

    def has_add_permission(self, request):
        # Allow only one instance of RunningLine
        count = RunningLine.objects.count()
        if count == 0:
            return True
        return False

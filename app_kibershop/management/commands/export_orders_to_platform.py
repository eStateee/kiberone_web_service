from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date

from app_kibershop.models import Order
from app_kibershop.platform_orders import OrderNotReady, confirm_payment, schedule_resend


class Command(BaseCommand):
    help = (
        "Переносит на платформу старые заказы. Среди них есть неоплаченные, поэтому сначала "
        "сверьте список (--dry-run) с CRM, затем перечислите оплаченные в --orders"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--orders", help="Номера оплаченных заказов через запятую: 12,15,18. Они помечаются оплаченными"
        )
        parser.add_argument("--date", help="Дата оформления для заказов без даты, ГГГГ-ММ-ДД")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Только показать, ничего не менять. Без --orders показывает все непроверенные заказы",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        fallback_date = self._parse_date(options["date"])
        numbers = self._parse_orders(options["orders"])

        orders = Order.objects.select_related("user").prefetch_related("items__product").order_by("pk")
        if numbers is None:
            if not dry_run:
                raise CommandError("Укажите номера оплаченных заказов в --orders. Список для сверки: --dry-run")
            orders = orders.filter(payment_status=Order.PaymentStatus.UNVERIFIED, outbox__isnull=True)
        else:
            orders = orders.filter(pk__in=numbers)
            for number in sorted(numbers - set(orders.values_list("pk", flat=True))):
                self.stdout.write(self.style.WARNING(f"Заказ №{number}: пропущен, не найден"))

        count = 0
        for order in orders:
            ordered_at = order.created_at or fallback_date
            reason = self._skip_reason(order, ordered_at)
            # Полный список нужен для сверки, поэтому показываем в нём и заказы без даты
            if reason and numbers is not None:
                self.stdout.write(self.style.WARNING(f"Заказ №{order.pk}: пропущен, {reason}"))
                continue

            if not dry_run:
                try:
                    confirm_payment(order, ordered_at=ordered_at, schedule=False)
                except (OrderNotReady, Order.DoesNotExist) as e:
                    self.stdout.write(self.style.WARNING(f"Заказ №{order.pk}: пропущен, {e}"))
                    continue
            count += 1
            date = f"{timezone.localtime(ordered_at):%d.%m.%Y}" if ordered_at else "нет"
            note = "" if order.items.all() else ", нет позиций"
            self.stdout.write(
                f"Заказ №{order.pk}: crm_id {order.user.crm_id or 'нет'}, сумма {order.total_sum()}, дата {date}{note}"
            )

        if count and not dry_run and not schedule_resend():
            self.stdout.write(self.style.WARNING("Celery недоступен, заказы отправит периодическая досылка"))

        if not dry_run:
            title = "Поставлено в очередь"
        elif numbers is None:
            title = "Непроверенных заказов"
        else:
            title = "Будет поставлено в очередь"
        self.stdout.write(self.style.SUCCESS(f"{title}: {count}"))

    @staticmethod
    def _skip_reason(order, ordered_at):
        # Уже перенесённый заказ не трогаем: повторный запуск не меняет его дату и состав
        if order.outbox_id:
            return "уже в очереди"
        if not order.items.all():
            return "нет позиций"
        if ordered_at is None:
            return "нет даты, укажите --date"
        return None

    @staticmethod
    def _parse_orders(value):
        if value is None:
            return None
        try:
            numbers = {int(number) for number in value.split(",") if number.strip()}
        except ValueError:
            numbers = set()
        if not numbers:
            raise CommandError(f"Неверный список заказов: {value}. Формат: 12,15,18")
        return numbers

    @staticmethod
    def _parse_date(value):
        if not value:
            return None
        try:
            date = parse_date(value)
        except ValueError:
            date = None
        if date is None:
            raise CommandError(f"Неверная дата: {value}. Формат: ГГГГ-ММ-ДД")
        return timezone.make_aware(datetime.combine(date, time.min))

from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_date

from app_kibershop.models import Order
from app_kibershop.platform_orders import enqueue_order, schedule_resend


class Command(BaseCommand):
    help = "Ставит в очередь на платформу заказы, которые туда ещё не отправлялись"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Только показать заказы, ничего не менять")
        parser.add_argument("--date", help="Дата оформления для заказов без даты, ГГГГ-ММ-ДД")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        fallback_date = self._parse_date(options["date"])

        # Заказ, уже попавший в очередь, повторно не берём: поэтому дублей нет,
        # а дата и цены перенесённых заказов не меняются при новом запуске.
        already_queued = Order.objects.filter(outbox__isnull=False).count()
        orders = Order.objects.filter(outbox__isnull=True).prefetch_related("items__product").order_by("pk")

        exported = without_date = empty = 0
        for order in orders:
            ordered_at = order.created_at or fallback_date
            if not order.items.all():
                empty += 1
                self.stdout.write(self.style.WARNING(f"Заказ №{order.pk}: пропущен, нет позиций"))
                continue
            if ordered_at is None:
                without_date += 1
                self.stdout.write(self.style.WARNING(f"Заказ №{order.pk}: пропущен, нет даты. Укажите --date"))
                continue

            if not dry_run:
                enqueue_order(order, ordered_at=ordered_at, schedule=False)
            exported += 1
            self.stdout.write(
                f"Заказ №{order.pk}: дата {timezone.localtime(ordered_at):%d.%m.%Y}, сумма {order.total_sum()}"
            )

        if exported and not dry_run and not schedule_resend():
            self.stdout.write(self.style.WARNING("Celery недоступен, заказы отправит периодическая досылка"))

        title = "Будет поставлено в очередь" if dry_run else "Поставлено в очередь"
        self.stdout.write(
            self.style.SUCCESS(
                f"{title}: {exported}. Уже были в очереди: {already_queued}. "
                f"Пропущено без даты: {without_date}, без позиций: {empty}"
            )
        )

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

"""
Отправка заказов KLiKмаркета на платформу KLiK.

Заказ сначала попадает в очередь (OrderOutbox), затем celery отправляет его целиком.
Повторная отправка безопасна: платформа узнаёт заказ по external_id, а порядок версий
определяет по revision.

В логи пишутся только номера заказов и коды ответов: ни токена, ни ФИО детей.
"""

import enum
import json
import logging
from datetime import datetime, timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from app_kibershop.models import Order, OrderOutbox

logger = logging.getLogger(__name__)

# Таймауты запроса к платформе: соединение и ожидание ответа, секунды
REQUEST_TIMEOUT = (5, 10)

# Ответы, причина которых не в конкретном заказе, а в связи, токене или адресе платформы.
# Остальные заказы получат такой же ответ, поэтому досылка на них останавливается.
PLATFORM_WIDE_STATUSES = {401, 403, 404, 405, 408, 429, 502, 503, 504}

# Потолок паузы между попытками для заказа, который платформа отклоняет
MAX_RETRY_DELAY_MINUTES = 60


class OrderNotReady(Exception):
    """Заказ нельзя отправить на платформу. Текст исключения показывается менеджеру."""


class OrderNotPaid(OrderNotReady):
    pass


class OrderEmpty(OrderNotReady):
    pass


class OrderDateMissing(OrderNotReady):
    pass


class SendResult(enum.Enum):
    SENT = "sent"
    SKIPPED = "skipped"
    ORDER_ERROR = "order_error"
    PLATFORM_ERROR = "platform_error"


# ==================== ОЧЕРЕДЬ ====================


def enqueue_order(order: Order, ordered_at: datetime | None = None, schedule: bool = True) -> OrderOutbox:
    """
    Ставит в очередь текущее состояние заказа новой ревизией.

    Единственный путь заказа на платформу, поэтому оплата проверяется здесь.
    Если заказ отправлять нельзя, выбрасывает OrderNotReady.

    ordered_at нужен только старым заказам, у которых нет своей даты.
    schedule=False: не запускать отправку сразу (для массовых операций).
    """
    with transaction.atomic():
        # Пустая запись первой командой берёт блокировку до чтения. Иначе параллельная
        # правка могла бы уйти на платформу устаревшим содержимым с более новой ревизией.
        if not Order.objects.filter(pk=order.pk).update(user=F("user")):
            raise Order.DoesNotExist(f"Заказ №{order.pk} не найден")

        order = Order.objects.select_related("user", "outbox").get(pk=order.pk)
        if order.payment_status != Order.PaymentStatus.PAID:
            raise OrderNotPaid(f"оплата не подтверждена ({order.get_payment_status_display().lower()})")
        payload = _build_payload(order, ordered_at)

        if order.outbox is None:
            outbox = OrderOutbox.objects.create(bot_order_id=order.pk, payload=payload)
            Order.objects.filter(pk=order.pk).update(outbox=outbox)
        else:
            outbox = order.outbox
            _add_revision([outbox.pk], payload=payload, is_cancelled=False)
            outbox.refresh_from_db()

        if schedule:
            transaction.on_commit(lambda: schedule_send(outbox.pk))

    logger.info(f"Заказ №{order.pk} поставлен в очередь на платформу, ревизия {outbox.revision}")
    return outbox


def confirm_payment(order: Order, ordered_at: datetime | None = None, schedule: bool = True) -> OrderOutbox:
    """
    Помечает заказ оплаченным и ставит в очередь: либо и то и другое, либо ничего.

    Вызывать, когда списание проверил человек.
    """
    with transaction.atomic():
        Order.objects.filter(pk=order.pk).update(payment_status=Order.PaymentStatus.PAID)
        return enqueue_order(order, ordered_at=ordered_at, schedule=schedule)


def enqueue_missing() -> None:
    """
    Ставит в очередь оплаченные заказы, которые туда не попали: процесс остановился
    или база была занята сразу после списания.
    """
    orders = Order.objects.filter(
        payment_status=Order.PaymentStatus.PAID, outbox__isnull=True, created_at__isnull=False, items__isnull=False
    ).distinct()
    for order in orders:
        try:
            enqueue_order(order, schedule=False)
        except (OrderNotReady, Order.DoesNotExist) as e:
            # Заказ успели изменить или удалить после выборки
            logger.warning(f"Заказ №{order.pk} не поставлен в очередь: {type(e).__name__}")


def enqueue_cancellation(outbox_ids: list[int]) -> None:
    """Ставит в очередь отмену заказов. Вызывать только при явном удалении заказа."""
    if not outbox_ids:
        return
    with transaction.atomic():
        _add_revision(outbox_ids, is_cancelled=True)
        transaction.on_commit(schedule_resend)
    logger.info(f"Отмена заказов поставлена в очередь на платформу, количество: {len(outbox_ids)}")


def requeue(outbox_ids: list[int]) -> None:
    """Повторяет отправку последней версии, в том числе отмены уже удалённых заказов."""
    if not outbox_ids:
        return
    with transaction.atomic():
        _add_revision(outbox_ids)
        transaction.on_commit(schedule_resend)


def _add_revision(outbox_ids: list[int], **changes) -> None:
    OrderOutbox.objects.filter(pk__in=outbox_ids).update(
        revision=F("revision") + 1,
        is_sent=False,
        attempts=0,
        last_error="",
        next_attempt_at=None,
        updated_at=timezone.now(),
        **changes,
    )


def _build_payload(order: Order, ordered_at: datetime | None) -> dict:
    items = list(order.items.select_related("product").order_by("pk"))
    if not items:
        raise OrderEmpty("в заказе нет позиций")

    ordered_at = order.created_at or ordered_at
    if ordered_at:
        ordered_at = timezone.localtime(ordered_at).isoformat(timespec="seconds")
    elif order.outbox:
        # Старый заказ уже перенесли командой с --date: дата остаётся той же
        ordered_at = order.outbox.payload["ordered_at"]
    else:
        raise OrderDateMissing("не указана дата оформления")

    # Отправленный заказ не должен меняться вместе с каталогом. У старых позиций
    # названия и цены нет, фиксируем их при первой отправке.
    for item in items:
        if item.price is None or not item.product_name:
            item.fix_details()
            item.save(update_fields=["price", "product_name"])

    return {
        "bot_order_id": order.pk,
        "student_crm_id": order.user.crm_id or "",
        "student_name": order.user.name or "",
        "ordered_at": ordered_at,
        "items": [
            {"product_name": item.product_name, "quantity": item.quantity, "price": item.price}
            for item in items
        ],
    }


# ==================== ЗАПУСК ЗАДАЧ ====================


def schedule_send(outbox_id: int) -> bool:
    """Запускает отправку одного заказа. Без Redis заказ дождётся периодической досылки."""
    from app_kibershop.tasks import send_order_to_platform

    return _schedule(send_order_to_platform, outbox_id)


def schedule_resend() -> bool:
    """Запускает досылку всего неотправленного одной задачей."""
    from app_kibershop.tasks import resend_orders_to_platform

    return _schedule(resend_orders_to_platform)


def _schedule(task, *args) -> bool:
    try:
        # Одна быстрая попытка: со стандартными повторами покупатель ждал бы лишние секунды без Redis
        options = {"max_retries": 1, "interval_start": 0}
        with task.app.connection_for_write(transport_options=options) as connection:
            task.apply_async(args=args, connection=connection, retry=False)
        return True
    except Exception as e:
        logger.error(f"Не удалось запустить задачу {task.name}, заказ дождётся досылки: {type(e).__name__}")
        return False


# ==================== ОТПРАВКА ====================


def send_outbox(outbox_id: int, retry_ignored: bool = True) -> SendResult:
    """Отправляет на платформу последнюю ревизию заказа и записывает результат."""
    outbox = OrderOutbox.objects.filter(pk=outbox_id, is_sent=False).first()
    if outbox is None:
        return SendResult.SKIPPED

    result, error, ignored_by = _put_order(outbox)

    # Пока шёл запрос, заказ могли изменить. Результат относится только к той ревизии,
    # которую отправляли: более новая остаётся в очереди.
    current = OrderOutbox.objects.filter(pk=outbox.pk, revision=outbox.revision)
    now = timezone.now()
    attempts = outbox.attempts + 1

    # Платформа не приняла ревизию, потому что у неё есть не старее. Если мы эту ревизию
    # раньше не отправляли, значит база бота восстановлена из копии и счётчик отстал.
    # Повтор после потерянного ответа (attempts > 0, ревизии равны) это обычный успех.
    if ignored_by is not None and retry_ignored:
        if ignored_by > outbox.revision or (ignored_by == outbox.revision and outbox.attempts == 0):
            logger.warning(
                f"Заказ №{outbox.bot_order_id}: на платформе ревизия {ignored_by}, у нас {outbox.revision}. "
                f"Отправляем снова с большей"
            )
            # Не current: заказ могли изменить во время запроса, и новая ревизия тоже может отставать
            OrderOutbox.objects.filter(pk=outbox.pk, revision__lte=ignored_by).update(
                revision=ignored_by + 1, updated_at=now
            )
            return send_outbox(outbox_id, retry_ignored=False)

    if result is SendResult.SENT:
        current.update(
            is_sent=True, sent_at=now, attempts=attempts, last_error="", next_attempt_at=None, updated_at=now
        )
        logger.info(f"Заказ №{outbox.bot_order_id} отправлен на платформу, ревизия {outbox.revision}")
        return result

    next_attempt_at = None
    if result is SendResult.ORDER_ERROR:
        delay = min(2 ** min(attempts, 10), MAX_RETRY_DELAY_MINUTES)
        next_attempt_at = now + timedelta(minutes=delay)
    current.update(attempts=attempts, last_error=error, next_attempt_at=next_attempt_at, updated_at=now)
    return result


def send_pending() -> dict:
    """Досылает всё неотправленное, у чего подошло время попытки."""
    enqueue_missing()

    due = OrderOutbox.objects.filter(is_sent=False).filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=timezone.now())
    )
    counts = {result: 0 for result in SendResult}

    # Сначала те, у кого меньше попыток: проблемный заказ не задерживает остальные
    for outbox_id in list(due.order_by("attempts", "pk").values_list("pk", flat=True)):
        result = send_outbox(outbox_id)
        counts[result] += 1
        if result is SendResult.PLATFORM_ERROR:
            # Остальные получат тот же ответ. Причину показываем у всех, запросы не тратим.
            error = OrderOutbox.objects.values_list("last_error", flat=True).get(pk=outbox_id)
            due.update(last_error=error)
            break

    return {result.value: count for result, count in counts.items() if count}


def _put_order(outbox: OrderOutbox) -> tuple[SendResult, str, int | None]:
    """Возвращает результат, текст ошибки и ревизию платформы, если она нашу проигнорировала."""
    token = settings.KLIK_PLATFORM_SERVICE_TOKEN
    if not token:
        logger.error("Заказы не отправляются на платформу: не задан KLIK_PLATFORM_SERVICE_TOKEN")
        return SendResult.PLATFORM_ERROR, "Не задан KLIK_PLATFORM_SERVICE_TOKEN", None

    body = {**outbox.payload, "revision": outbox.revision, "is_cancelled": outbox.is_cancelled}
    try:
        response = requests.put(
            f"{settings.KLIK_PLATFORM_API_URL}/api/integration/orders/{outbox.external_id}/",
            json=body,
            headers={"X-Service-Token": token},
            timeout=REQUEST_TIMEOUT,
            # При перенаправлении requests теряет тело запроса и отдаёт токен чужому адресу
            allow_redirects=False,
        )
    except Exception as e:
        # Только тип ошибки: в тексте может оказаться значение заголовка с токеном
        error = type(e).__name__
        logger.warning(f"Заказ №{outbox.bot_order_id} не отправлен, нет связи с платформой: {error}")
        return SendResult.PLATFORM_ERROR, f"Нет связи с платформой: {error}", None

    status = response.status_code
    if status in (200, 201):
        return SendResult.SENT, "", _ignored_revision(response.text)

    logger.warning(f"Заказ №{outbox.bot_order_id} не отправлен, ответ платформы: {status}")
    error = f"Ответ платформы {status}: {response.text[:500]}"
    if status in PLATFORM_WIDE_STATUSES or 300 <= status < 400:
        return SendResult.PLATFORM_ERROR, error, None
    return SendResult.ORDER_ERROR, error, None


def _ignored_revision(text: str) -> int | None:
    try:
        answer = json.loads(text)
    except ValueError:
        return None
    if isinstance(answer, dict) and answer.get("result") == "ignored" and isinstance(answer.get("revision"), int):
        return answer["revision"]
    return None

from celery import shared_task

from app_kibershop import platform_orders


@shared_task
def send_order_to_platform(outbox_id):
    """Отправляет один заказ на платформу сразу после оформления или правки."""
    return platform_orders.send_outbox(outbox_id).value


@shared_task
def resend_orders_to_platform():
    """
    Досылает на платформу неотправленные заказы.

    Расписание создаётся в админке (django_celery_beat), раз в 5 минут.
    """
    return platform_orders.send_pending()

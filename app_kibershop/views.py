import enum
import logging
from decimal import Decimal, InvalidOperation
from urllib import response
import gspread
from django.conf import settings
from django.contrib import messages
from django.db.models import Sum
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils.crypto import constant_time_compare

from oauth2client.service_account import ServiceAccountCredentials
from gspread.utils import rowcol_to_a1
from app_api.alfa_crm_service.crm_service import get_client_kiberons, spent_client_kiberons
from app_kiberclub.models import Client, Location
from app_kibershop.models import Category, Product, Cart, Order, OrderItem, OrderAvailabilitySettings, RunningLine
from app_kibershop.order_service import CartChanged, NotEnoughStock, cancel_reservation, reserve_order
from app_kibershop.platform_orders import enqueue_order


logger = logging.getLogger(__name__)

CREDENTIALS_FILE = "kiberone-tg-bot-a43691efe721.json"


def catalog_view(request):
    categories = Category.objects.all()

    # Add running line to context
    running_line = RunningLine.objects.first()
    if running_line and running_line.is_active:
        running_line_text = running_line.text
    else:
        running_line_text = None

    context = {
        "categories": categories,
        "running_line_text": running_line_text,
    }
    return render(request, "app_kibershop/catalog.html", context)


def cart_view(request):
    order_settings = OrderAvailabilitySettings.objects.first()
    context = {
        "order_settings": order_settings,
    }
    return render(request, "app_kibershop/cart_page.html", context)


def add_to_cart(request, product_id):
    user_id = request.session.get("client_id")
    if not user_id:
        messages.error(request, "Вы не авторизованы", extra_tags="danger")
        return redirect(request.META.get("HTTP_REFERER"))

    try:
        product = get_object_or_404(Product, id=product_id)
    except Product.DoesNotExist:
        messages.error(request, "Товар не найден", extra_tags="danger")
        return redirect(request.META.get("HTTP_REFERER"))

    try:
        client = get_object_or_404(Client, crm_id=user_id)
    except Client.DoesNotExist:
        messages.error(request, "Вы не авторизованы", extra_tags="danger")
        return redirect(request.META.get("HTTP_REFERER"))

    cart_item, created = Cart.objects.get_or_create(
        user=client,
        product=product,
    )

    if not created:
        cart_item.quantity += 1
        cart_item.save()

    return redirect(request.META.get("HTTP_REFERER"))


def remove_from_cart(request, cart_id):
    cart_item = Cart.objects.get(id=cart_id)
    cart_item.delete()
    messages.success(request, "Товар удален из корзины", extra_tags="success")
    return redirect(request.META.get("HTTP_REFERER"))


def cart_minus(request, cart_id):
    cart_item = Cart.objects.get(id=cart_id)
    if cart_item.quantity == 1:
        return redirect(request.META.get("HTTP_REFERER"))
    cart_item.quantity -= 1
    cart_item.save()
    return redirect(request.META.get("HTTP_REFERER"))


def cart_plus(request, cart_id):
    cart_item = Cart.objects.get(id=cart_id)
    cart_item.quantity += 1
    cart_item.save()
    return redirect(request.META.get("HTTP_REFERER"))


class SpendResult(enum.Enum):
    PAID = "paid"
    REFUSED = "refused"
    UNKNOWN = "unknown"


def _parse_kiberons(value) -> Decimal | None:
    """Баланс из CRM бывает числом, дробью или строкой. None, если это не число."""
    try:
        balance = Decimal(str(value).strip().replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None
    return balance if balance.is_finite() else None


def _spend_kiberons(client, client_id, amount, balance_before: Decimal) -> SpendResult:
    """
    Списывает кликоины в CRM.

    Без внятного ответа (таймаут, обрыв) списание могло состояться, поэтому
    результат определяется по балансу.
    """
    try:
        response = spent_client_kiberons(client.branch.id, client_id, amount, note="KIBERSHOP")
    except Exception as e:
        logger.error(f"Ошибка при списании кликоинов клиента CRM {client_id}: {type(e).__name__}")
        response = None

    if isinstance(response, dict) and response.get("success") is False:
        return SpendResult.REFUSED
    if response:
        return SpendResult.PAID

    try:
        balance_after = _parse_kiberons(get_client_kiberons(client.branch.id, client_id))
    except Exception as e:
        logger.error(f"Не удалось перечитать баланс клиента CRM {client_id}: {type(e).__name__}")
        balance_after = None
    logger.warning(
        f"CRM не подтвердила списание, клиент CRM {client_id}, сумма {amount}, "
        f"баланс до {balance_before}, после {balance_after}"
    )

    if balance_after is None:
        return SpendResult.UNKNOWN
    if balance_before - balance_after == amount:
        return SpendResult.PAID
    if balance_before == balance_after:
        return SpendResult.REFUSED
    return SpendResult.UNKNOWN


def make_order(request):
    if request.method == "POST":

        # проверка доступности заказов
        order_settings = OrderAvailabilitySettings.objects.first()
        if order_settings and not order_settings.is_available:
            messages.error(request, order_settings.unavailable_message, extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))

        # клиент в бд
        try:
            client_id = request.session.get("client_id")
            if client_id is None:
                raise ValueError("client_id is not in session")
            user_in_db = Client.objects.filter(crm_id=client_id).first()
        except Client.DoesNotExist:
            messages.error(request, "Клиент не найден.", extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))

        # кибероны
        try:
            user_kiberons_count = get_client_kiberons(user_in_db.branch.id, client_id)
            balance = _parse_kiberons(user_kiberons_count)
            if not user_kiberons_count or balance is None:
                messages.error(request, "Нам не удалось получить количество ваших кликоинов.", extra_tags="danger")
                return redirect(request.META.get("HTTP_REFERER"))
        except Exception as e:
            messages.error(request, f"Ошибка при получении заказов пользователя", extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))

        # общая сумма заказа
        try:
            # Один снимок корзины на весь заказ: по нему считаются и цены позиций, и сумма списания
            cart_items = Cart.objects.filter(user=user_in_db).select_related("product")
            if not cart_items:
                messages.error(request, "Ваша корзина пуста.", extra_tags="danger")
                return redirect(request.META.get("HTTP_REFERER"))
            total_sum = cart_items.total_sum()
        except Cart.DoesNotExist as e:
            return redirect(request.META.get("HTTP_REFERER"))

        if balance < total_sum:
            messages.error(request, "Недостаточно кликоинов", extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))

        # резерв остатков и создание заказа, корзина забирается вместе с ними
        try:
            reservation = reserve_order(user_in_db, cart_items)
        except NotEnoughStock as e:
            messages.error(request, f"Недостаточно товара на складе: {e.product_name}", extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))
        except CartChanged:
            if Cart.objects.filter(user=user_in_db).exists():
                text = "Корзина изменилась, проверьте её и оформите заказ ещё раз."
            else:
                text = "Ваша корзина пуста."
            messages.error(request, text, extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))
        order = reservation.order

        # списание киберонов (вне транзакции: запрос в CRM может идти долго)
        spend_result = _spend_kiberons(user_in_db, client_id, total_sum, balance)

        if spend_result is SpendResult.REFUSED:
            logger.error(f"Кликоины не списаны, заказ №{order.id} отменяется")
            try:
                cancel_reservation(reservation)
            except Exception:
                logger.exception(f"Не удалось отменить неоплаченный заказ №{order.id}, удалите его вручную")
            messages.error(request, "Ошибка при списании кликоинов", extra_tags="danger")
            return redirect(request.META.get("HTTP_REFERER"))

        if spend_result is SpendResult.UNKNOWN:
            logger.error(f"Списание по заказу №{order.id} неизвестно, сверьте его с CRM и подтвердите в админке")
            try:
                # Условие по состоянию: менеджер мог уже подтвердить оплату
                Order.objects.filter(pk=order.pk, payment_status=Order.PaymentStatus.PENDING).update(
                    payment_status=Order.PaymentStatus.UNKNOWN
                )
            except Exception:
                logger.exception(f"Заказ №{order.id} остался в состоянии «Ожидает списания»")
            messages.warning(
                request,
                f"Заказ №{order.id} сохранён, но CRM не подтвердила списание кликоинов. "
                f"Его проверит менеджер, оформлять заказ повторно не нужно.",
                extra_tags="danger",
            )
            return redirect("app_kibershop:profile_page")

        # Кликоины списаны: сбой базы или очереди не должен выглядеть для ребёнка как отказ.
        # Оплаченный заказ, не попавший в очередь, подберёт периодическая досылка.
        try:
            Order.objects.filter(pk=order.pk).update(payment_status=Order.PaymentStatus.PAID)
            enqueue_order(order)
        except Exception:
            logger.exception(f"Кликоины по заказу №{order.id} списаны, но он не поставлен в очередь на платформу")

        # сохранение в таблице
        # sheet_url = user_in_db.branch.sheet_url
        # room_id = request.session.get("room_id")
        # location = Location.objects.filter(location_crm_id=room_id).first()
        # location_sheet_name = location.sheet_name
        # child_id = user_in_db.crm_id
        # scope = [
        #     "https://spreadsheets.google.com/feeds",
        #     "https://www.googleapis.com/auth/drive"
        # ]
        # credentials = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, scope)
        # client = gspread.authorize(credentials)

        # try:
        #     sheet = client.open_by_url(sheet_url).worksheet(location_sheet_name)
        # except Exception as e:
        #     # print(f"Ошибка при открытии таблицы: {e}")
        #     return False

        # headers = sheet.row_values(1)

        # try:
        #     kibershop_column_index = headers.index("Кибершоп") + 1
        # except ValueError:
        #     messages.error(request, "Столбец 'Кибершоп' не найден в таблице.", extra_tags="danger")
        #     return redirect(request.META.get('HTTP_REFERER'))

        # data = sheet.get_all_records()
        # for index, row in enumerate(data, start=2):
        #     if str(row.get("ID ребенка")) == str(child_id):
        #         try:
        #             user_orders = Order.objects.filter(user__crm_id=client_id)
        #             order_data = []
        #             for order in user_orders:
        #                 for item in order.items.all():
        #                     product_name = item.product.name
        #                     quantity = item.quantity
        #                     order_data.append(f"Товар: {product_name} | Количество ({quantity} шт.) | Стоимость: {item.product.price}")

        #             order_info = "\n".join(order_data)

        #             cell = rowcol_to_a1(index, kibershop_column_index)
        #             sheet.update(cell, [[order_info]])
        #         except Exception as e:
        #             messages.error(request, f"Ошибка при обновлении ячейки: {e}", extra_tags="danger")
        #             return redirect(request.META.get('HTTP_REFERER'))

        messages.success(request, "Заказ успешно создан!", extra_tags="success")
        return redirect("app_kibershop:profile_page")
    return redirect(request.META.get("HTTP_REFERER"))


def profile_page(request):
    orders = Order.objects.filter(user=Client.objects.get(crm_id=request.session.get("client_id")))
    order_items = OrderItem.objects.filter(order__in=orders).select_related("product")
    total_sum = order_items.total_sum()
    total_quantity = order_items.aggregate(total_quantity=Sum("quantity"))["total_quantity"] or 0

    context = {
        "order_items": order_items,
        "total_sum": total_sum,
        "total_quantity": total_quantity,
    }
    return render(request, "app_kibershop/profile_page.html", context=context)


def get_orders_list(request):
    """
    View that returns a JSON response with a list of all orders

    Содержит ФИО детей, поэтому доступен только с заголовком X-Service-Token.
    """
    # Пустой токен в настройках означает отказ, иначе пустой заголовок открыл бы доступ всем
    token = settings.KLIK_PLATFORM_SERVICE_TOKEN
    if not token or not constant_time_compare(request.headers.get("X-Service-Token", ""), token):
        return JsonResponse(
            {"success": False, "error": "Доступ запрещён"}, status=403, json_dumps_params={"ensure_ascii": False}
        )

    orders = Order.objects.all().select_related("user").prefetch_related("items__product")

    orders_data = []
    for order in orders:
        order_data = {
            "id": order.id,
            "user_id": order.user.id,
            "user_name": order.user.name,
            "user_email": getattr(order.user, "email", ""),
            "items": [],
        }

        for item in order.items.all():
            order_data["items"].append(
                {
                    "id": item.id,
                    "product_id": item.product_id,
                    "product_name": item.display_name,
                    "product_price": item.unit_price,
                    "quantity": item.quantity,
                    "total_price": item.total_price,
                }
            )

        orders_data.append(order_data)

    return JsonResponse({"orders": orders_data, "count": len(orders_data)}, json_dumps_params={"ensure_ascii": False})

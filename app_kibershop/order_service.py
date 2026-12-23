"""Резерв товара под заказ KLiKмаркета и его откат."""

from collections import Counter
from dataclasses import dataclass

from django.db import transaction
from django.db.models import F

from app_kiberclub.models import Client
from app_kibershop.models import Cart, Order, OrderItem, Product
from app_kibershop.platform_orders import enqueue_cancellation


class NotEnoughStock(Exception):
    def __init__(self, product_name):
        super().__init__(product_name)
        self.product_name = product_name


class CartChanged(Exception):
    """Корзину уже забрал параллельный запрос или изменил покупатель."""


@dataclass
class Reservation:
    order: Order
    cart_items: list[Cart]
    quantities: dict[int, int]  # id товара: сколько зарезервировано
    was_in_stock: set[int]  # товары, которые до резерва были в наличии


def reserve_order(client: Client, cart_items: list[Cart]) -> Reservation:
    """
    Забирает корзину, уменьшает остатки и создаёт неоплаченный заказ: либо всё, либо ничего.

    Цены берутся из переданной корзины, по ним же считается сумма списания.
    """
    quantities = Counter()
    names = {}
    for item in cart_items:
        quantities[item.product_id] += item.quantity
        names[item.product_id] = item.product.name

    with transaction.atomic():
        # Удаление первой командой: из двух одновременных отправок формы корзину получит одна
        deleted, _ = Cart.objects.filter(pk__in=[item.pk for item in cart_items]).delete()
        if deleted != len(cart_items):
            raise CartChanged

        for product_id, quantity in quantities.items():
            reserved = Product.objects.filter(pk=product_id, quantity_in_stock__gte=quantity).update(
                quantity_in_stock=F("quantity_in_stock") - quantity
            )
            if not reserved:
                raise NotEnoughStock(names[product_id])

        products = Product.objects.filter(pk__in=quantities)
        was_in_stock = set(products.filter(in_stock=True).values_list("pk", flat=True))
        products.filter(quantity_in_stock=0).update(in_stock=False)

        order = Order.objects.create(user=client, payment_status=Order.PaymentStatus.PENDING)
        for item in cart_items:
            OrderItem.objects.create(
                order=order,
                product=item.product,
                product_name=item.product.name,
                quantity=item.quantity,
                price=item.product.price,
            )

    return Reservation(
        order=order, cart_items=list(cart_items), quantities=dict(quantities), was_in_stock=was_in_stock
    )


def cancel_reservation(reservation: Reservation) -> None:
    """Удаляет неоплаченный заказ, возвращает остатки и корзину."""
    with transaction.atomic():
        for product_id, quantity in reservation.quantities.items():
            product = Product.objects.filter(pk=product_id)
            if product_id in reservation.was_in_stock:
                # Наличие снимается, когда остаток дошёл до нуля, и возвращается из нуля.
                # Товар, скрытый менеджером вручную, так и остаётся скрытым.
                product.filter(quantity_in_stock=0).update(in_stock=True)
            product.update(quantity_in_stock=F("quantity_in_stock") + quantity)

        order = Order.objects.filter(pk=reservation.order.pk)
        # Пока шло списание, менеджер мог подтвердить оплату и отправить заказ на платформу
        enqueue_cancellation(list(order.filter(outbox__isnull=False).values_list("outbox_id", flat=True)))
        order.delete()
        _restore_cart(reservation)


def _restore_cart(reservation: Reservation) -> None:
    client_id = reservation.order.user_id
    if not Client.objects.filter(pk=client_id).exists():
        return  # клиента тем временем удалила синхронизация с CRM

    products = set(Product.objects.filter(pk__in=reservation.quantities).values_list("pk", flat=True))
    for item in reservation.cart_items:
        if item.product_id not in products:
            continue
        # Пока шло списание, тот же товар могли добавить снова. Вторая строка с ним
        # сломала бы add_to_cart, поэтому количество складываем.
        same = Cart.objects.filter(user_id=client_id, product_id=item.product_id).first()
        if same:
            same.quantity += item.quantity
            same.save()
        else:
            Cart.objects.create(user_id=client_id, product_id=item.product_id, quantity=item.quantity)

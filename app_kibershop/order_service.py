"""Резерв товара под заказ KLiKмаркета и его откат."""

from collections import Counter
from dataclasses import dataclass

from django.db import transaction
from django.db.models import F

from app_kibershop.models import Order, OrderItem, Product
from app_kibershop.platform_orders import enqueue_cancellation


class NotEnoughStock(Exception):
    def __init__(self, product_name):
        super().__init__(product_name)
        self.product_name = product_name


@dataclass
class Reservation:
    order: Order
    quantities: dict[int, int]  # id товара: сколько зарезервировано
    was_in_stock: set[int]  # товары, которые до резерва были в наличии


def reserve_order(client, cart_items) -> Reservation:
    """
    Создаёт заказ и уменьшает остатки: либо по всей корзине, либо никак.

    Цены берутся из переданной корзины, по ним же считается сумма списания.
    """
    quantities = Counter()
    names = {}
    for item in cart_items:
        quantities[item.product_id] += item.quantity
        names[item.product_id] = item.product.name

    # Сначала проверяем всю корзину, ничего не меняя
    stock = dict(Product.objects.filter(pk__in=quantities).values_list("pk", "quantity_in_stock"))
    for product_id, quantity in quantities.items():
        if stock.get(product_id, 0) < quantity:
            raise NotEnoughStock(names[product_id])

    products = Product.objects.filter(pk__in=quantities)
    with transaction.atomic():
        for product_id, quantity in quantities.items():
            # Условие в самом UPDATE: после проверки товар мог забрать параллельный заказ
            reserved = Product.objects.filter(pk=product_id, quantity_in_stock__gte=quantity).update(
                quantity_in_stock=F("quantity_in_stock") - quantity
            )
            if not reserved:
                raise NotEnoughStock(names[product_id])

        was_in_stock = set(products.filter(in_stock=True).values_list("pk", flat=True))
        products.filter(quantity_in_stock=0).update(in_stock=False)

        order = Order.objects.create(user=client)
        for item in cart_items:
            OrderItem.objects.create(
                order=order, product=item.product, quantity=item.quantity, price=item.product.price
            )

    return Reservation(order=order, quantities=dict(quantities), was_in_stock=was_in_stock)


def cancel_reservation(reservation: Reservation) -> None:
    """Удаляет неоплаченный заказ и возвращает остатки."""
    with transaction.atomic():
        for product_id, quantity in reservation.quantities.items():
            product = Product.objects.filter(pk=product_id)
            if product_id in reservation.was_in_stock:
                # Наличие снимается, когда остаток дошёл до нуля, и возвращается из нуля.
                # Товар, скрытый менеджером вручную, так и остаётся скрытым.
                product.filter(quantity_in_stock=0).update(in_stock=True)
            product.update(quantity_in_stock=F("quantity_in_stock") + quantity)

        order = Order.objects.filter(pk=reservation.order.pk)
        # Пока шло списание, заказ могли поставить в очередь из админки или командой переноса
        enqueue_cancellation(list(order.filter(outbox__isnull=False).values_list("outbox_id", flat=True)))
        order.delete()

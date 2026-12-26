import datetime
import json
import logging
from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.contrib.admin.sites import site as admin_site
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import OperationalError

from app_api.tasks.crm_sync import sync_all_users_with_crm
from app_kiberclub.models import AppUser, Branch, Client
from app_kibershop.models import Cart, Category, Order, OrderItem, OrderOutbox, Product
from app_kibershop.order_service import CartChanged, NotEnoughStock, cancel_reservation, reserve_order
from app_kibershop.platform_orders import (
    OrderDateMissing, OrderEmpty, OrderNotPaid, SendResult, confirm_payment, enqueue_order, send_outbox,
)
from app_kibershop.tasks import resend_orders_to_platform, send_order_to_platform

TOKEN = "test-service-token"
CHILD_NAME = "Тестовый Ребёнок"


def platform_response(status=201, text="{}"):
    return Mock(status_code=status, text=text)


class ShopMixin:
    """Данные магазина и заглушки: CRM, платформа и celery в тестах не вызываются."""

    def setUp(self):
        super().setUp()
        self.kiberons = self.start_patch("app_kibershop.views.get_client_kiberons", return_value=1000)
        self.spend = self.start_patch("app_kibershop.views.spent_client_kiberons", return_value={"success": True})
        self.start_patch("app_kibershop.context_processors.get_client_kiberons", return_value=1000)
        self.put = self.start_patch(
            "app_kibershop.platform_orders.requests.put", return_value=platform_response()
        )
        self.send_task = self.start_patch("app_kibershop.tasks.send_order_to_platform.apply_async")
        self.resend_task = self.start_patch("app_kibershop.tasks.resend_orders_to_platform.apply_async")

        overrides = override_settings(
            KLIK_PLATFORM_SERVICE_TOKEN=TOKEN, KLIK_PLATFORM_API_URL="https://platform.invalid"
        )
        overrides.enable()
        self.addCleanup(overrides.disable)

        self.branch = Branch.objects.create(branch_id="1", name="Филиал")
        self.parent = AppUser.objects.create(telegram_id="1", username="parent")
        self.child = Client.objects.create(user=self.parent, branch=self.branch, crm_id="5120", name=CHILD_NAME)
        self.bag = Product.objects.create(name="Рюкзак", price=150, quantity_in_stock=5, image="bag.png")
        self.mouse = Product.objects.create(name="Мышь", price=100, quantity_in_stock=1, image="mouse.png")

    def start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_paid_order(self, product=None, quantity=1, **kwargs):
        kwargs.setdefault("payment_status", Order.PaymentStatus.PAID)
        order = Order.objects.create(user=self.child, **kwargs)
        OrderItem.objects.create(order=order, product=product or self.bag, quantity=quantity)
        return order

    def make_old_order(self, quantity=1):
        """Заказ, оформленный до появления даты, оплаты, цены и названия."""
        order = self.make_paid_order(quantity=quantity)
        Order.objects.filter(pk=order.pk).update(created_at=None, payment_status="")
        order.items.update(price=None, product_name="")
        order.refresh_from_db()
        return order

    def assertStock(self, product, quantity, in_stock):
        product.refresh_from_db()
        self.assertEqual((product.quantity_in_stock, product.in_stock), (quantity, in_stock))


class OrderModelTests(ShopMixin, TestCase):
    def test_new_order_and_item_get_date_and_price(self):
        order = self.make_paid_order()
        self.assertAlmostEqual(order.created_at, timezone.now(), delta=datetime.timedelta(minutes=1))
        self.assertEqual(order.items.get().price, 150)

    def test_old_order_stays_without_date_after_save(self):
        order = self.make_old_order()
        order.save()
        order.refresh_from_db()
        self.assertIsNone(order.created_at)

    def test_revaluation_changes_only_items_without_price(self):
        order, old_order = self.make_paid_order(quantity=2), self.make_old_order(quantity=2)
        Product.objects.filter(pk=self.bag.pk).update(price=999)
        self.assertEqual(Order.objects.get(pk=order.pk).total_sum(), 300)
        self.assertEqual(Order.objects.get(pk=old_order.pk).total_sum(), 1998)
        self.assertEqual(OrderItem.objects.all().total_sum(), 300 + 1998)

    def test_replacing_product_updates_price(self):
        item = self.make_paid_order().items.get()
        item.product = self.mouse
        item.save()
        item.refresh_from_db()
        self.assertEqual(item.price, 100)

    def test_replacing_product_updates_name(self):
        item = self.make_paid_order().items.get()
        item.product = self.mouse
        item.save()
        self.assertEqual(OrderItem.objects.get().product_name, "Мышь")

    def test_items_survive_product_and_category_deletion(self):
        new, old = self.make_paid_order(quantity=2), self.make_old_order(quantity=2)
        category = Category.objects.create(name="Категория")
        Product.objects.filter(pk=self.bag.pk).update(category=category, name="Переименован", price=200)
        category.delete()
        self.assertFalse(Product.objects.filter(pk=self.bag.pk).exists())
        for order, expected in ((new, ("Рюкзак", 150)), (old, ("Переименован", 200))):
            item = order.items.get()
            self.assertIsNone(item.product)
            self.assertEqual((item.display_name, item.unit_price), expected)
            self.assertEqual(Order.objects.get(pk=order.pk).total_sum(), expected[1] * 2)
        self.assertEqual(OrderItem.objects.all().total_sum(), 700)

    def test_changing_quantity_keeps_price(self):
        item = self.make_paid_order().items.get()
        Product.objects.filter(pk=self.bag.pk).update(price=999)
        item = OrderItem.objects.get(pk=item.pk)
        item.quantity = 3
        item.save()
        item.refresh_from_db()
        self.assertEqual(item.price, 150)


class MakeOrderMixin(ShopMixin):
    def setUp(self):
        super().setUp()
        session = self.client.session
        session["client_id"] = self.child.crm_id
        session.save()

    def add_to_cart(self, product, quantity=1):
        return Cart.objects.create(user=self.child, product=product, quantity=quantity)

    def make_order(self):
        return self.client.post(reverse("app_kibershop:make_order"), HTTP_REFERER="/kibershop/cart/")

    def assertMessage(self, response, text):
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)][-1:], [text])

    def assertNothingOrdered(self):
        self.assertFalse(Order.objects.exists())
        self.assertFalse(OrderOutbox.objects.exists())
        self.send_task.assert_not_called()


class MakeOrderTests(MakeOrderMixin, TestCase):
    def test_success(self):
        self.add_to_cart(self.bag, 2)
        self.add_to_cart(self.mouse, 1)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.make_order()

        self.assertRedirects(response, reverse("app_kibershop:profile_page"), fetch_redirect_response=False)
        self.assertMessage(response, "Заказ успешно создан!")
        order = Order.objects.get()
        self.assertEqual(order.total_sum(), 400)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.spend.assert_called_once_with(self.branch.id, "5120", 400, note="KIBERSHOP")
        self.assertStock(self.bag, 3, True)
        self.assertStock(self.mouse, 0, False)
        self.assertFalse(Cart.objects.exists())
        self.assertFalse(order.outbox.is_sent)
        self.assertEqual(self.send_task.call_args.kwargs["args"], (order.outbox_id,))

    def test_shortage_of_second_product_changes_nothing(self):
        self.add_to_cart(self.bag, 2)
        self.add_to_cart(self.mouse, 2)
        response = self.make_order()

        self.assertMessage(response, "Недостаточно товара на складе: Мышь")
        self.assertNothingOrdered()
        self.spend.assert_not_called()
        self.assertStock(self.bag, 5, True)
        self.assertStock(self.mouse, 1, True)
        self.assertEqual(Cart.objects.count(), 2)

    def test_crm_refusal_rolls_everything_back(self):
        # Явный отказ или баланс не изменился: кликоины точно не списаны
        refusals = {
            "success: false": {"return_value": {"success": False}},
            "пустой ответ": {"return_value": None},
            "исключение": {"side_effect": RuntimeError("crm")},
        }
        self.add_to_cart(self.bag, 2)
        self.add_to_cart(self.mouse, 1)
        for name, behaviour in refusals.items():
            with self.subTest(name), patch("app_kibershop.views.spent_client_kiberons", **behaviour):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.make_order()
                self.assertMessage(response, "Ошибка при списании кликоинов")
                self.assertNothingOrdered()
                self.assertStock(self.bag, 5, True)
                self.assertStock(self.mouse, 1, True)
                self.assertEqual(set(Cart.objects.values_list("product__name", "quantity")), {("Рюкзак", 2), ("Мышь", 1)})

    def order_with_unclear_answer(self, before, after):
        """CRM не ответила на списание 300 кликоинов, баланс читается до и после."""
        self.spend.return_value = None
        self.kiberons.side_effect = [before, after]
        self.add_to_cart(self.bag, 2)
        with self.captureOnCommitCallbacks(execute=True):
            return self.make_order()

    def test_unclear_answer_but_balance_decreased_is_paid(self):
        for before, after in ((1000, 700), ("1000", "700.00"), (1000.5, 700.5), ("1 000,50", "700,50"), ("300", 0)):
            with self.subTest(before=before, after=after):
                Order.objects.all().delete()
                Cart.objects.all().delete()
                Product.objects.filter(pk=self.bag.pk).update(quantity_in_stock=5)
                response = self.order_with_unclear_answer(before, after)
                self.assertMessage(response, "Заказ успешно создан!")
                self.assertEqual(Order.objects.get().payment_status, Order.PaymentStatus.PAID)
                self.assertIsNotNone(Order.objects.get().outbox)

    def test_unclear_answer_and_same_balance_is_rolled_back(self):
        response = self.order_with_unclear_answer("1000.00", 1000)
        self.assertMessage(response, "Ошибка при списании кликоинов")
        self.assertNothingOrdered()
        self.assertStock(self.bag, 5, True)
        self.assertEqual(Cart.objects.get().quantity, 2)

    def test_unclear_answer_and_unclear_balance_waits_for_manager(self):
        for after in (None, RuntimeError("crm"), "нет данных", "NaN", 850, 1200):
            with self.subTest(after=after):
                Order.objects.all().delete()
                Cart.objects.all().delete()
                Product.objects.filter(pk=self.bag.pk).update(quantity_in_stock=5)
                response = self.order_with_unclear_answer(1000, after)
                order = Order.objects.get()
                self.assertRedirects(
                    response, reverse("app_kibershop:profile_page"), fetch_redirect_response=False
                )
                self.assertIn("Его проверит менеджер", [str(m) for m in get_messages(response.wsgi_request)][-1])
                self.assertEqual(order.payment_status, Order.PaymentStatus.UNKNOWN)
                self.assertStock(self.bag, 3, True)
                self.assertFalse(Cart.objects.exists())
                self.assertEqual(resend_orders_to_platform(), {})
                self.assertFalse(OrderOutbox.objects.exists())
        self.put.assert_not_called()

    def test_explicit_refusal_does_not_reread_balance(self):
        self.spend.return_value = {"success": False}
        self.add_to_cart(self.bag)
        self.make_order()
        self.kiberons.assert_called_once()
        self.assertNothingOrdered()

    def test_unreadable_balance_before_order(self):
        self.kiberons.return_value = "ошибка"
        self.add_to_cart(self.bag)
        self.assertMessage(self.make_order(), "Нам не удалось получить количество ваших кликоинов.")
        self.spend.assert_not_called()

    def test_unclear_answer_log_has_no_name(self):
        with self.assertLogs("app_kibershop", logging.INFO) as logs:
            self.order_with_unclear_answer(1000, None)
        self.assertNotIn(CHILD_NAME, "\n".join(logs.output))

    def test_killed_process_leaves_order_waiting_and_unsent(self):
        # gunicorn по таймауту останавливает воркер через SystemExit
        self.spend.side_effect = SystemExit(1)
        self.add_to_cart(self.bag, 2)
        with self.assertRaises(SystemExit):
            self.make_order()
        order = Order.objects.get()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(resend_orders_to_platform(), {})
        with self.assertRaises(OrderNotPaid):
            enqueue_order(order)

    def test_second_submit_during_spending_gets_empty_cart(self):
        def spend(*args, **kwargs):
            self.spend.side_effect = None
            self.assertMessage(self.make_order(), "Ваша корзина пуста.")
            return {"success": True}

        self.spend.side_effect = spend
        self.add_to_cart(self.bag, 2)
        self.make_order()
        self.spend.assert_called_once()
        self.assertEqual(Order.objects.count(), 1)
        self.assertStock(self.bag, 3, True)

    def test_cart_taken_between_reading_and_reserve(self):
        def reserve(client, cart_items):
            Cart.objects.all().delete()
            return reserve_order(client, cart_items)

        self.add_to_cart(self.bag, 2)
        with patch("app_kibershop.views.reserve_order", side_effect=reserve):
            self.assertMessage(self.make_order(), "Ваша корзина пуста.")
        self.spend.assert_not_called()
        self.assertNothingOrdered()

    def test_not_enough_kiberons(self):
        self.kiberons.return_value = 100
        self.add_to_cart(self.bag)
        self.assertMessage(self.make_order(), "Недостаточно кликоинов")
        self.assertNothingOrdered()
        self.spend.assert_not_called()

    def test_order_is_not_queued_until_kiberons_are_spent(self):
        def spend(*args, **kwargs):
            self.assertEqual(Order.objects.count(), 1)
            self.assertFalse(OrderOutbox.objects.exists())
            return {"success": True}

        self.spend.side_effect = spend
        self.add_to_cart(self.bag)
        self.make_order()
        self.assertTrue(OrderOutbox.objects.exists())

    def test_spent_sum_matches_fixed_prices_when_price_changes_midway(self):
        def spend(*args, **kwargs):
            Product.objects.filter(pk=self.bag.pk).update(price=999)
            return {"success": True}

        self.spend.side_effect = spend
        self.add_to_cart(self.bag, 2)
        self.make_order()
        self.assertEqual(self.spend.call_args.args[2], 300)
        self.assertEqual(Order.objects.get().total_sum(), 300)
        self.assertEqual(OrderOutbox.objects.get().payload["items"][0]["price"], 150)

    def test_product_added_to_cart_during_spending_is_kept(self):
        def spend(*args, **kwargs):
            self.add_to_cart(self.mouse)
            return {"success": True}

        self.spend.side_effect = spend
        self.add_to_cart(self.bag)
        self.make_order()
        self.assertEqual(Cart.objects.get().product, self.mouse)

    def test_unavailable_redis_does_not_break_order(self):
        self.send_task.side_effect = OperationalError("redis")
        self.add_to_cart(self.bag)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.make_order()
        self.assertMessage(response, "Заказ успешно создан!")
        self.assertFalse(OrderOutbox.objects.get().is_sent)

    def test_queue_failure_does_not_break_paid_order(self):
        self.add_to_cart(self.bag)
        with patch("app_kibershop.views.enqueue_order", side_effect=RuntimeError("db")):
            response = self.make_order()
        self.assertMessage(response, "Заказ успешно создан!")
        self.assertIsNone(Order.objects.get().outbox)
        # Периодическая досылка подбирает потерянный заказ сама
        self.assertEqual(resend_orders_to_platform(), {"sent": 1})
        self.assertTrue(Order.objects.get().outbox.is_sent)


class MakeOrderTransactionTests(MakeOrderMixin, TransactionTestCase):
    def test_crm_is_called_outside_transaction(self):
        def spend(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            return {"success": True}

        self.spend.side_effect = spend
        self.add_to_cart(self.bag)
        self.make_order()
        self.spend.assert_called_once()
        self.assertEqual(Order.objects.count(), 1)
        self.send_task.assert_called_once()


class ReservationTests(ShopMixin, TestCase):
    def cart(self, *lines):
        return [Cart.objects.create(user=self.child, product=p, quantity=quantity) for p, quantity in lines]

    def test_same_product_in_two_cart_rows_is_summed(self):
        with self.assertRaises(NotEnoughStock):
            reserve_order(self.child, self.cart((self.bag, 3), (self.bag, 3)))
        self.assertStock(self.bag, 5, True)

    def test_same_cart_is_reserved_only_once(self):
        cart = self.cart((self.bag, 1), (self.mouse, 1))
        reserve_order(self.child, cart)
        with self.assertRaises(CartChanged):
            reserve_order(self.child, cart)
        self.assertEqual(Order.objects.count(), 1)
        self.assertStock(self.bag, 4, True)

    def test_partly_changed_cart_is_not_reserved(self):
        cart = self.cart((self.bag, 1), (self.mouse, 1))
        Cart.objects.filter(product=self.mouse).delete()
        with self.assertRaises(CartChanged):
            reserve_order(self.child, cart)
        self.assertEqual(Cart.objects.get().product, self.bag)

    def test_cancel_merges_cart_with_products_added_meanwhile(self):
        reservation = reserve_order(self.child, self.cart((self.bag, 2), (self.mouse, 1)))
        self.cart((self.bag, 1))
        self.mouse.delete()
        cancel_reservation(reservation)
        self.assertEqual(list(Cart.objects.values_list("product__name", "quantity")), [("Рюкзак", 3)])

    def test_cancel_works_when_client_is_removed(self):
        reservation = reserve_order(self.child, self.cart((self.bag, 2)))
        self.child.delete()
        cancel_reservation(reservation)
        self.assertStock(self.bag, 5, True)

    def test_cancel_returns_availability_after_parallel_order_took_the_rest(self):
        first = reserve_order(self.child, self.cart((self.bag, 3)))
        reserve_order(self.child, self.cart((self.bag, 2)))
        self.assertStock(self.bag, 0, False)
        cancel_reservation(first)
        self.assertStock(self.bag, 3, True)

    def test_cancel_keeps_manually_hidden_product_hidden(self):
        Product.objects.filter(pk=self.mouse.pk).update(in_stock=False)
        cancel_reservation(reserve_order(self.child, self.cart((self.mouse, 1))))
        self.assertStock(self.mouse, 1, False)

    def test_cancel_of_already_queued_order_sends_cancellation(self):
        reservation = reserve_order(self.child, self.cart((self.bag, 1)))
        outbox = confirm_payment(reservation.order)
        cancel_reservation(reservation)
        outbox.refresh_from_db()
        self.assertTrue(outbox.is_cancelled)


class SendOrderTests(ShopMixin, TestCase):
    def setUp(self):
        super().setUp()
        moscow = datetime.timezone(datetime.timedelta(hours=3))
        self.order = self.make_paid_order(
            quantity=2, created_at=datetime.datetime(2026, 12, 20, 15, 4, 0, 123, tzinfo=moscow)
        )
        self.outbox = enqueue_order(self.order)

    def send(self):
        result = send_outbox(self.outbox.pk)
        self.outbox.refresh_from_db()
        return result

    def test_request_follows_contract(self):
        self.assertEqual(send_order_to_platform(self.outbox.pk), "sent")
        self.put.assert_called_once_with(
            f"https://platform.invalid/api/integration/orders/{self.outbox.external_id}/",
            json={
                "revision": 1,
                "bot_order_id": self.order.pk,
                "student_crm_id": "5120",
                "student_name": CHILD_NAME,
                "ordered_at": "2026-12-20T15:04:00+03:00",
                "is_cancelled": False,
                "items": [{"product_name": "Рюкзак", "quantity": 2, "price": 150}],
            },
            headers={"X-Service-Token": TOKEN},
            timeout=(5, 10),
            allow_redirects=False,
        )
        self.outbox.refresh_from_db()
        self.assertTrue(self.outbox.is_sent)
        self.assertIsNotNone(self.outbox.sent_at)

    def test_sent_order_is_not_sent_again(self):
        self.send()
        self.assertEqual(self.send(), SendResult.SKIPPED)
        self.put.assert_called_once()

    def test_edit_keeps_external_id_and_raises_revision(self):
        self.send()
        again = enqueue_order(self.order)
        self.assertEqual((again.pk, again.external_id, again.revision), (self.outbox.pk, self.outbox.external_id, 2))
        self.assertFalse(again.is_sent)
        self.assertEqual(OrderOutbox.objects.count(), 1)

    def test_edit_during_request_is_not_lost(self):
        for status in (200, 400):
            with self.subTest(status):
                revision = OrderOutbox.objects.get().revision

                def put(*args, **kwargs):
                    enqueue_order(self.order)
                    return platform_response(status)

                self.put.side_effect = put
                self.send()
                self.assertEqual(self.outbox.revision, revision + 1)
                self.assertFalse(self.outbox.is_sent)
                self.assertEqual(self.outbox.last_error, "")

        self.put.side_effect = None
        self.assertEqual(self.send(), SendResult.SENT)
        self.assertEqual(self.put.call_args.kwargs["json"]["revision"], self.outbox.revision)

    def test_unavailable_platform_is_retried(self):
        self.put.side_effect = requests.ConnectionError("host")
        self.assertEqual(self.send(), SendResult.PLATFORM_ERROR)
        self.assertIn("ConnectionError", self.outbox.last_error)
        self.put.side_effect = None
        self.assertEqual(resend_orders_to_platform(), {"sent": 1})
        self.outbox.refresh_from_db()
        self.assertEqual((self.outbox.is_sent, self.outbox.last_error), (True, ""))

    def test_missing_token_makes_no_request(self):
        with override_settings(KLIK_PLATFORM_SERVICE_TOKEN=""):
            self.assertEqual(self.send(), SendResult.PLATFORM_ERROR)
        self.put.assert_not_called()
        self.assertIn("KLIK_PLATFORM_SERVICE_TOKEN", self.outbox.last_error)

    def test_wrong_token_probes_once_and_recovers_immediately(self):
        second = enqueue_order(self.make_paid_order())
        self.put.return_value = platform_response(403, "Неверный токен")
        self.assertEqual(resend_orders_to_platform(), {"platform_error": 1})
        self.put.assert_called_once()
        for outbox in (self.outbox, second):
            outbox.refresh_from_db()
            self.assertIn("403", outbox.last_error)

        self.put.return_value = platform_response()
        self.assertEqual(resend_orders_to_platform(), {"sent": 2})

    def test_rejected_order_waits_and_does_not_block_others(self):
        second = enqueue_order(self.make_paid_order())
        self.put.side_effect = [platform_response(400, "Плохой заказ"), platform_response()]
        self.assertEqual(resend_orders_to_platform(), {"sent": 1, "order_error": 1})
        self.outbox.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(second.is_sent)
        self.assertIn("Плохой заказ", self.outbox.last_error)

        # До срока следующей попытки платформу не трогаем
        self.assertEqual(resend_orders_to_platform(), {})
        self.assertEqual(self.put.call_count, 2)

        OrderOutbox.objects.update(next_attempt_at=timezone.now())
        self.put.side_effect = None
        self.assertEqual(resend_orders_to_platform(), {"sent": 1})

    def test_retry_delay_is_limited(self):
        self.put.return_value = platform_response(400)
        OrderOutbox.objects.update(attempts=5000)
        self.send()
        delay = self.outbox.next_attempt_at - timezone.now()
        self.assertLessEqual(delay, datetime.timedelta(hours=1))

    def test_redirect_is_not_success(self):
        self.put.return_value = platform_response(302)
        self.assertEqual(self.send(), SendResult.PLATFORM_ERROR)
        self.assertFalse(self.outbox.is_sent)

    def test_old_order_requires_date_once(self):
        old_order = self.make_old_order()
        with self.assertRaises(OrderDateMissing):
            confirm_payment(old_order)
        old_order.refresh_from_db()
        self.assertEqual(old_order.payment_status, "")
        date = timezone.make_aware(datetime.datetime(2026, 12, 1))
        confirm_payment(old_order, ordered_at=date)
        self.assertEqual(enqueue_order(old_order).payload["ordered_at"], "2026-12-01T00:00:00+03:00")

    def test_only_paid_orders_are_queued(self):
        for status in ("", "pending", "unknown"):
            with self.subTest(status), self.assertRaises(OrderNotPaid):
                enqueue_order(self.make_paid_order(payment_status=status))
        self.assertEqual(OrderOutbox.objects.count(), 1)

    def test_resend_queues_only_lost_paid_orders(self):
        lost = self.make_paid_order()
        for status in ("", "pending", "unknown"):
            self.make_paid_order(payment_status=status)
        Order.objects.create(user=self.child, payment_status="paid")  # без позиций
        self.assertEqual(resend_orders_to_platform(), {"sent": 2})
        self.assertEqual(
            set(OrderOutbox.objects.values_list("bot_order_id", flat=True)), {self.order.pk, lost.pk}
        )
        self.assertEqual(resend_orders_to_platform(), {})

    def test_deleted_product_stays_in_payload(self):
        self.send()
        self.bag.delete()
        enqueue_order(self.order)
        self.send()
        self.assertEqual(
            self.put.call_args.kwargs["json"]["items"], [{"product_name": "Рюкзак", "quantity": 2, "price": 150}]
        )

    def test_order_without_items_is_not_queued(self):
        self.send()
        self.order.items.all().delete()
        with self.assertRaises(OrderEmpty):
            enqueue_order(self.order)
        self.outbox.refresh_from_db()
        self.assertEqual((self.outbox.revision, self.outbox.is_sent), (1, True))

    def answer(self, *results):
        self.put.side_effect = [
            platform_response(200, json.dumps({"result": result, "revision": revision})) for result, revision in results
        ]

    def test_newer_revision_on_platform_is_overtaken(self):
        self.answer(("ignored", 5), ("updated", 6))
        self.assertEqual(self.send(), SendResult.SENT)
        self.assertEqual([c.kwargs["json"]["revision"] for c in self.put.call_args_list], [1, 6])
        self.assertEqual((self.outbox.revision, self.outbox.is_sent), (6, True))

    def test_same_revision_never_sent_by_us_is_overtaken(self):
        self.answer(("ignored", 1), ("updated", 2))
        self.send()
        self.assertEqual((self.outbox.revision, self.outbox.is_sent), (2, True))

    def test_same_revision_after_lost_answer_is_success(self):
        OrderOutbox.objects.update(attempts=1)
        self.answer(("ignored", 1))
        self.assertEqual(self.send(), SendResult.SENT)
        self.assertEqual((self.outbox.revision, self.outbox.is_sent), (1, True))

    def test_edit_during_ignored_request_is_not_lost(self):
        def put(*args, **kwargs):
            if self.put.call_count == 1:
                self.order.items.update(quantity=4)
                enqueue_order(self.order)
                return platform_response(200, '{"result": "ignored", "revision": 5}')
            return platform_response(200, '{"result": "updated", "revision": 6}')

        self.put.side_effect = put
        self.send()
        body = self.put.call_args.kwargs["json"]
        self.assertEqual((body["revision"], body["items"][0]["quantity"]), (6, 4))
        self.assertTrue(self.outbox.is_sent)

    def test_logs_contain_neither_token_nor_name(self):
        with self.assertLogs("app_kibershop", logging.INFO) as logs:
            self.put.side_effect = requests.exceptions.InvalidHeader(f"bad header {TOKEN}")
            self.send()
            self.assertNotIn(TOKEN, self.outbox.last_error)
            self.put.side_effect = None
            self.put.return_value = platform_response(400, CHILD_NAME)
            self.send()
            self.put.return_value = platform_response()
            enqueue_order(self.order)
            self.send()
        output = "\n".join(logs.output)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(CHILD_NAME, output)

    def test_logger_is_configured(self):
        self.assertEqual(settings.LOGGING["loggers"]["app_kibershop"]["handlers"], ["console", "file"])


class CrmSyncTests(ShopMixin, TestCase):
    @patch("app_api.tasks.crm_sync.find_client_by_id", return_value=None)
    def test_client_removed_by_sync_does_not_cancel_order(self, _):
        outbox = enqueue_order(self.make_paid_order())
        sync_all_users_with_crm()
        self.assertFalse(Order.objects.exists())
        outbox.refresh_from_db()
        self.assertEqual((outbox.is_cancelled, outbox.revision), (False, 1))
        self.assertEqual(send_outbox(outbox.pk), SendResult.SENT)

    def test_client_removed_by_bot_api_does_not_cancel_order(self):
        outbox = enqueue_order(self.make_paid_order())
        with patch("app_api.views.update_bot_user_status"):
            self.client.post(
                reverse("app_crm_api:create_or_update_clients_in_db"),
                {"user_id": self.parent.pk, "crm_items": []},
                content_type="application/json",
            )
        self.assertFalse(Order.objects.exists())
        outbox.refresh_from_db()
        self.assertEqual((outbox.is_cancelled, outbox.revision), (False, 1))


class OrderAdminTests(ShopMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(User.objects.create_superuser("admin", password="x"))
        self.changelist = reverse("admin:app_kibershop_order_changelist")

    def form_data(self, order=None, created_at=None, items=()):
        created_at = timezone.localtime(created_at) if created_at else None
        data = {
            "user": self.child.pk,
            "created_at_0": created_at.strftime("%d.%m.%Y") if created_at else "",
            "created_at_1": created_at.strftime("%H:%M:%S") if created_at else "",
            "items-TOTAL_FORMS": len(items),
            "items-INITIAL_FORMS": sum(1 for item in items if item[0]),
        }
        for index, (item_id, product, quantity) in enumerate(items):
            data[f"items-{index}-id"] = item_id or ""
            data[f"items-{index}-order"] = order.pk if order else ""
            data[f"items-{index}-product"] = product.pk
            data[f"items-{index}-quantity"] = quantity
        return data

    def post(self, url, data):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["errors"])
        return [str(m) for m in get_messages(response.wsgi_request)]

    def action(self, name, orders, url=None, **extra):
        return self.post(
            url or self.changelist, {"action": name, "_selected_action": [o.pk for o in orders], **extra}
        )

    def test_adding_order_fixes_date_and_price_and_queues_items(self):
        self.post(reverse("admin:app_kibershop_order_add"), self.form_data(items=[(None, self.bag, 2)]))
        order = Order.objects.get()
        self.assertIsNotNone(order.created_at)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(order.items.get().price, 150)
        self.assertEqual(
            order.outbox.payload["items"], [{"product_name": "Рюкзак", "quantity": 2, "price": 150}]
        )
        self.send_task.assert_called_once()

    def test_editing_items_queues_new_revision(self):
        order = self.make_paid_order()
        outbox = enqueue_order(order)
        send_outbox(outbox.pk)
        items = [(order.items.get().pk, self.bag, 3), (None, self.mouse, 1)]
        self.post(
            reverse("admin:app_kibershop_order_change", args=[order.pk]),
            self.form_data(order, order.created_at, items),
        )
        outbox.refresh_from_db()
        self.assertEqual((outbox.revision, outbox.is_sent), (2, False))
        self.assertEqual([i["quantity"] for i in outbox.payload["items"]], [3, 1])

    def test_unverified_order_is_sent_only_after_confirmation(self):
        order = self.make_old_order()
        url = reverse("admin:app_kibershop_order_change", args=[order.pk])
        items = [(order.items.get().pk, self.bag, 1)]
        texts = self.post(url, self.form_data(order, None, items))
        self.assertTrue(any("оплата не подтверждена" in text for text in texts), texts)
        texts = self.action("resend_to_platform", [order])
        self.assertTrue(any("оплата не подтверждена" in text for text in texts), texts)
        texts = self.action("confirm_payment", [order])
        self.assertTrue(any("не указана дата" in text for text in texts), texts)
        self.assertFalse(OrderOutbox.objects.exists())
        self.resend_task.assert_not_called()

        self.post(url, self.form_data(order, timezone.now(), items))
        self.assertFalse(OrderOutbox.objects.exists())
        self.action("confirm_payment", [order])
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(OrderOutbox.objects.count(), 1)
        self.resend_task.assert_called_once()

    def test_payment_status_filter(self):
        orders = {status: self.make_paid_order(payment_status=status) for status in ("", "pending", "paid", "unknown")}
        for status, order in orders.items():
            with self.subTest(status):
                response = self.client.get(self.changelist, {"payment_status__exact": status})
                self.assertEqual([o.pk for o in response.context["cl"].result_list], [order.pk])
        response = self.client.get(self.changelist)
        for label in Order.PaymentStatus.labels:
            self.assertContains(response, label)

    def test_order_with_deleted_product_can_be_edited(self):
        order = self.make_paid_order(quantity=2)
        self.bag.delete()
        url = reverse("admin:app_kibershop_order_change", args=[order.pk])
        self.assertContains(self.client.get(url), "Рюкзак")
        data = self.form_data(order, order.created_at, [(order.items.get().pk, self.mouse, 3)])
        data["items-0-product"] = ""
        self.post(url, data)
        item = order.items.get()
        self.assertEqual((item.product, item.product_name, item.price, item.quantity), (None, "Рюкзак", 150, 3))

    def test_new_item_requires_product(self):
        order = self.make_paid_order()
        data = self.form_data(order, order.created_at, [(order.items.get().pk, self.bag, 1), (None, self.mouse, 2)])
        data["items-1-product"] = ""
        response = self.client.post(reverse("admin:app_kibershop_order_change", args=[order.pk]), data)
        self.assertContains(response, "Выберите товар")
        self.assertEqual(order.items.count(), 1)

    def test_single_delete_sends_cancellation(self):
        order = self.make_paid_order()
        outbox = enqueue_order(order)
        self.post(reverse("admin:app_kibershop_order_delete", args=[order.pk]), {"post": "yes"})
        self.assertFalse(Order.objects.exists())
        self.resend_task.assert_called_once()
        resend_orders_to_platform()
        body = self.put.call_args.kwargs["json"]
        self.assertEqual((body["is_cancelled"], body["revision"]), (True, 2))
        self.assertEqual(body["bot_order_id"], outbox.bot_order_id)

    def test_bulk_delete_cancels_only_queued_orders(self):
        orders = [self.make_paid_order(), self.make_paid_order(), self.make_paid_order()]
        kept = enqueue_order(self.make_paid_order())
        for order in orders[:2]:
            enqueue_order(order)
        self.action("delete_selected", orders, post="yes")
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderOutbox.objects.filter(is_cancelled=True).count(), 2)
        kept.refresh_from_db()
        self.assertFalse(kept.is_cancelled)

    def test_changelist_shows_order_and_status(self):
        sent, failed, new = (self.make_paid_order(quantity=2) for _ in range(3))
        send_outbox(enqueue_order(sent).pk)
        self.put.return_value = platform_response(400, "Плохой заказ")
        send_outbox(enqueue_order(failed).pk)
        response = self.client.get(self.changelist)
        for text in (CHILD_NAME, "300", "Отправлен", "Плохой заказ", "Не в очереди"):
            self.assertContains(response, text)

    def test_changelist_query_count_does_not_grow(self):
        def count_queries():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(self.changelist)
            return len(queries)

        enqueue_order(self.make_paid_order())
        count_queries()
        single = count_queries()
        for _ in range(5):
            enqueue_order(self.make_paid_order())
        self.assertEqual(count_queries(), single)

    def test_resend_action(self):
        order, old_order = self.make_paid_order(), self.make_old_order()
        outbox = enqueue_order(order)
        self.put.return_value = platform_response(400)
        send_outbox(outbox.pk)
        texts = self.action("resend_to_platform", [order, old_order])
        outbox.refresh_from_db()
        self.assertEqual((outbox.revision, outbox.last_error, outbox.next_attempt_at), (2, "", None))
        self.resend_task.assert_called_once()
        self.assertTrue(any(f"№{old_order.pk}" in text for text in texts))

    def test_outbox_is_read_only_and_resends_cancellation(self):
        order = self.make_paid_order()
        outbox = enqueue_order(order)
        self.post(reverse("admin:app_kibershop_order_delete", args=[order.pk]), {"post": "yes"})
        url = reverse("admin:app_kibershop_orderoutbox_changelist")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("admin:app_kibershop_orderoutbox_change", args=[outbox.pk])).status_code, 200
        )
        self.assertFalse(admin_site.get_model_admin(OrderOutbox).has_delete_permission(None))
        self.action("resend", [outbox], url=url)
        outbox.refresh_from_db()
        self.assertEqual((outbox.revision, outbox.is_cancelled), (3, True))


class ExportCommandTests(ShopMixin, TestCase):
    def export(self, *args):
        out = StringIO()
        call_command("export_orders_to_platform", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_lists_all_unverified_orders(self):
        paid, old = self.make_paid_order(), self.make_old_order(quantity=2)
        unknown = self.make_paid_order(payment_status="unknown")
        output = self.export("--dry-run")
        self.assertIn(f"Заказ №{old.pk}: crm_id 5120, сумма 300, дата нет", output)
        self.assertIn("Непроверенных заказов: 1", output)
        self.assertNotIn(f"№{paid.pk}:", output)
        self.assertNotIn(f"№{unknown.pk}:", output)
        self.assertNotIn(CHILD_NAME, output)
        self.assertFalse(OrderOutbox.objects.exists())

    def test_dry_run_with_orders_changes_nothing(self):
        old = self.make_old_order()
        output = self.export("--dry-run", "--orders", str(old.pk), "--date", "2026-12-01")
        self.assertIn("Будет поставлено в очередь: 1", output)
        old.refresh_from_db()
        self.assertEqual((old.payment_status, old.outbox), ("", None))
        self.resend_task.assert_not_called()

    def test_export_requires_explicit_list(self):
        self.make_old_order()
        with self.assertRaises(CommandError):
            self.export("--date", "2026-12-01")
        self.assertFalse(OrderOutbox.objects.exists())

    def test_only_listed_orders_are_exported_and_marked_paid(self):
        listed, other = self.make_old_order(), self.make_old_order()
        output = self.export("--orders", f"{listed.pk}, 999", "--date", "2026-12-01")
        self.assertIn("Заказ №999: пропущен, не найден", output)
        self.assertIn("Поставлено в очередь: 1", output)
        listed.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((listed.payment_status, listed.created_at), (Order.PaymentStatus.PAID, None))
        self.assertEqual(listed.outbox.payload["ordered_at"], "2026-12-01T00:00:00+03:00")
        self.assertEqual((other.payment_status, other.outbox), ("", None))
        self.resend_task.assert_called_once()

    def test_orders_without_date_or_items_stay_unverified(self):
        old = self.make_old_order()
        empty = Order.objects.create(user=self.child)
        output = self.export("--orders", f"{old.pk},{empty.pk}")
        self.assertIn(f"Заказ №{old.pk}: пропущен, нет даты", output)
        self.assertIn(f"Заказ №{empty.pk}: пропущен, нет позиций", output)
        self.assertEqual(set(Order.objects.values_list("payment_status", flat=True)), {""})

    def test_second_run_creates_no_duplicates(self):
        old = self.make_old_order()
        self.export("--orders", str(old.pk), "--date", "2026-12-01")
        before = OrderOutbox.objects.values("external_id", "revision", "payload").get()
        self.assertIn("уже в очереди", self.export("--orders", str(old.pk), "--date", "2027-01-01"))
        self.assertEqual(OrderOutbox.objects.values("external_id", "revision", "payload").get(), before)

    def test_exported_order_does_not_depend_on_catalog(self):
        old = self.make_old_order(quantity=2)
        self.export("--orders", str(old.pk), "--date", "2026-12-01")
        Product.objects.filter(pk=self.bag.pk).update(price=999, name="Другое")
        self.assertEqual(old.items.values("price", "product_name").get(), {"price": 150, "product_name": "Рюкзак"})
        self.assertEqual(
            enqueue_order(old).payload["items"], [{"product_name": "Рюкзак", "quantity": 2, "price": 150}]
        )

    def test_wrong_arguments(self):
        for args in (("--date", "01.12.2026"), ("--date", "2026-13-45"), ("--orders", "1,а"), ("--orders", ",")):
            with self.subTest(args), self.assertRaises(CommandError):
                self.export("--dry-run", *args)


class OrderPagesTests(ShopMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.make_paid_order(quantity=2)
        Product.objects.update(price=999)
        self.url = reverse("app_kibershop:orders_list")

    def test_profile_page_uses_fixed_price(self):
        session = self.client.session
        session["client_id"] = self.child.crm_id
        session.save()
        response = self.client.get(reverse("app_kibershop:profile_page"))
        self.assertEqual((response.context["total_sum"], response.context["total_quantity"]), (300, 2))
        self.assertContains(response, "150К")
        self.assertNotContains(response, "999")

    def test_orders_list_with_token(self):
        response = self.client.get(self.url, headers={"X-Service-Token": TOKEN})
        item = response.json()["orders"][0]["items"][0]
        self.assertEqual((item["product_price"], item["total_price"]), (150, 300))

    def test_pages_work_without_product(self):
        Product.objects.all().delete()
        session = self.client.session
        session["client_id"] = self.child.crm_id
        session.save()
        response = self.client.get(reverse("app_kibershop:profile_page"))
        self.assertContains(response, "Рюкзак")
        self.assertEqual(response.context["total_sum"], 300)
        response = self.client.get(self.url, headers={"X-Service-Token": TOKEN})
        item = response.json()["orders"][0]["items"][0]
        self.assertEqual((item["product_id"], item["product_name"], item["total_price"]), (None, "Рюкзак", 300))

    def test_orders_list_denies_without_valid_token(self):
        for headers in ({}, {"X-Service-Token": ""}, {"X-Service-Token": "wrong"}, {"X-Service-Token": "токен"}):
            with self.subTest(headers):
                response = self.client.get(self.url, headers=headers)
                self.assertEqual(response.status_code, 403)
                self.assertNotIn(CHILD_NAME, response.content.decode())

    def test_empty_token_in_settings_always_denies(self):
        with override_settings(KLIK_PLATFORM_SERVICE_TOKEN=""):
            for headers in ({}, {"X-Service-Token": ""}, {"X-Service-Token": TOKEN}):
                with self.subTest(headers):
                    self.assertEqual(self.client.get(self.url, headers=headers).status_code, 403)

import uuid

from django.db import models
from django.db.models import F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from app_kiberclub.models import Client


class Category(models.Model):
    name = models.CharField(max_length=255, verbose_name="Название")
    objects = models.Manager()

    class Meta:
        db_table = "Category"
        verbose_name = "Категория"
        verbose_name_plural = "Категории"

    def __str__(self):
        return self.name


class Product(models.Model):
    category = models.ForeignKey(Category, on_delete=models.CASCADE, verbose_name="Категория", blank=True, null=True)
    name = models.CharField(max_length=255, verbose_name="Название")
    price = models.IntegerField(verbose_name="Цена")
    image = models.ImageField(upload_to="item_images/", verbose_name="Изображение", blank=True, null=True)
    quantity_in_stock = models.PositiveSmallIntegerField(default=1, verbose_name="Количество на складе")
    in_stock = models.BooleanField(default=True, verbose_name="В наличии")
    objects = models.Manager()

    class Meta:
        db_table = "Product"
        verbose_name = "Продукт"
        verbose_name_plural = "Продукты"

    def __str__(self):
        return self.name


class CartQuerySet(models.QuerySet):
    def total_quantity(self):
        return sum(item.quantity for item in self)

    def total_sum(self):
        return sum(item.cart_item_price() for item in self)


class Cart(models.Model):
    user = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="cart", verbose_name="Пользователь")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, verbose_name="Товар")
    quantity = models.PositiveSmallIntegerField(default=1, verbose_name="Количество", blank=True, null=True)
    objects = CartQuerySet.as_manager()

    class Meta:
        db_table = "Cart"
        verbose_name = "Корзина"
        verbose_name_plural = "Корзина"

    def __str__(self):
        return f"Корзина: {self.user.name} | Продукт: {self.product.name}"

    def cart_item_price(self):
        return self.product.price * self.quantity

    def item_quantity(self):
        return self.quantity


class OrderOutbox(models.Model):
    """
    Очередь отправки заказов на платформу KLiK, одна строка на заказ.

    Данные заказа хранятся здесь копией: синхронизация с CRM удаляет клиентов вместе
    с их заказами, а неотправленная версия при этом теряться не должна. Поэтому ссылка
    направлена от заказа к очереди, и удаление заказа строку очереди не затрагивает.
    """

    external_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, verbose_name="ID для платформы")
    bot_order_id = models.PositiveBigIntegerField(db_index=True, verbose_name="Номер заказа")
    revision = models.PositiveIntegerField(default=1, verbose_name="Ревизия")
    payload = models.JSONField(default=dict, verbose_name="Содержимое заказа")
    is_cancelled = models.BooleanField(default=False, verbose_name="Отменён")

    is_sent = models.BooleanField(default=False, db_index=True, verbose_name="Отправлен")
    attempts = models.PositiveIntegerField(default=0, verbose_name="Попыток отправки")
    last_error = models.TextField(blank=True, default="", verbose_name="Последняя ошибка")
    next_attempt_at = models.DateTimeField(blank=True, null=True, verbose_name="Следующая попытка не раньше")

    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Поставлен в очередь")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Изменён")
    sent_at = models.DateTimeField(blank=True, null=True, verbose_name="Отправлен (дата)")
    objects = models.Manager()

    class Meta:
        db_table = "OrderOutbox"
        verbose_name = "Отправка заказа на платформу"
        verbose_name_plural = "Отправка заказов на платформу"

    def __str__(self):
        return f"Заказ: {self.bot_order_id} | Ревизия: {self.revision}"

    def status_text(self):
        if self.is_sent:
            return "Отправлен"
        if self.last_error:
            return f"Ошибка: {self.last_error}"
        return "Ожидает отправки"


class Order(models.Model):
    user = models.ForeignKey(Client, on_delete=models.CASCADE, verbose_name="Пользователь")
    # Без default и auto_now_add: с ними миграция проставила бы старым заказам дату
    # своего запуска. Новым заказам дату ставит save().
    created_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Дата оформления",
        help_text="У новых заказов заполняется автоматически. Без даты заказ не отправляется на платформу.",
    )
    outbox = models.OneToOneField(
        OrderOutbox,
        on_delete=models.SET_NULL,
        related_name="order",
        blank=True,
        null=True,
        editable=False,
        verbose_name="Отправка на платформу",
    )
    objects = models.Manager()

    class Meta:
        db_table = "Order"
        verbose_name = "Заказ"
        verbose_name_plural = "Заказы"

    def __str__(self):
        return f"Заказ: {self.id} | Клиент: {self.user.name}"

    def save(self, *args, **kwargs):
        if self._state.adding and self.created_at is None:
            self.created_at = timezone.now()
        super().save(*args, **kwargs)

    def total_sum(self):
        return sum(item.total_price for item in self.items.all())


class OrderItemQuerySet(models.QuerySet):
    def total_sum(self):
        price = Coalesce("price", "product__price")
        return self.aggregate(total=Sum(price * F("quantity")))["total"] or 0


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items", verbose_name="Заказ")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, verbose_name="Товар")
    quantity = models.PositiveSmallIntegerField(default=1, verbose_name="Количество")
    models.PositiveSmallIntegerField(default=1, verbose_name="Количество")
    price = models.IntegerField(blank=True, null=True, verbose_name="Цена на момент заказа")
    objects = OrderItemQuerySet.as_manager()

    class Meta:
        db_table = "OrderItem"
        verbose_name = "Позиция заказа"
        verbose_name_plural = "Позиции заказа"

    def __str__(self):
        return f"Заказ: {self.id} | Продукт: {self.product.name}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            if self.price is None:
                self.price = self.product.price
        else:
            # Товар в позиции заменили: прежняя цена относилась к другому товару
            saved = OrderItem.objects.filter(pk=self.pk).values("product_id", "price").first()
            if saved and saved["product_id"] != self.product_id and saved["price"] == self.price:
                self.price = self.product.price
        super().save(*args, **kwargs)

    @property
    def unit_price(self):
        """Цена на момент заказа. У старых позиций её нет, берётся текущая цена товара."""
        return self.product.price if self.price is None else self.price

    @property
    def total_price(self):
        return self.unit_price * self.quantity


class OrderAvailabilitySettings(models.Model):
    """Модель для настройки доступности заказов"""

    is_available = models.BooleanField(default=True, verbose_name="Заказы доступны")
    unavailable_message = models.TextField(default="Заказы временно недоступны. Приносим свои извинения.", verbose_name="Сообщение при недоступности заказов")
    objects = models.Manager()

    class Meta:
        db_table = "OrderAvailabilitySettings"
        verbose_name = "Настройка доступности заказов"
        verbose_name_plural = "Настройки доступности заказов"

    def __str__(self):
        return f'Настройки доступности заказов: {"Доступны" if self.is_available else "Недоступны"}'


class RunningLine(models.Model):
    """
    Модель для бегущей строки на странице каталога
    """

    text = models.TextField(verbose_name="Текст бегущей строки", blank=True, null=True)
    is_active = models.BooleanField(default=True, verbose_name="Показывать бегущую строку")

    class Meta:
        verbose_name = "Бегущая строка"
        verbose_name_plural = "Бегущие строки"

    def __str__(self):
        return f"Бегущая строка: {'Активна' if self.is_active else 'Неактивна'}"

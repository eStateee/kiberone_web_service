# KIBERone Web Service

## API
## KIBERclub
## Web-App


ответы от апи:
return Response(
{"success": True,
"message": "OK",
"data": {}},
status=status.HTTP_201_CREATED
)

"success": False,
"error": ""},
status=status.HTTP_400_BAD_REQUEST

## Заказы KLiKмаркета и платформа KLiK

Заказ после списания кликоинов попадает в очередь (`OrderOutbox`), celery отправляет его на платформу.
Правка и удаление заказа в админке тоже уходят на платформу. Удаление клиента синхронизацией с CRM
отменой заказа не считается.

Переменные `.env`:
- `KLIK_PLATFORM_API_URL`: адрес платформы, по умолчанию `https://klik-platform.of.by`;
- `KLIK_PLATFORM_SERVICE_TOKEN`: общий секрет, то же значение, что `BOT_SERVICE_TOKEN` на платформе.
  Без него заказы копятся в очереди, а `/kibershop/orders_list/` всегда отвечает 403.

Выкатка (платформа обновляется первой):
1. Добавить `KLIK_PLATFORM_SERVICE_TOKEN` в `.env`.
2. `python manage.py makemigrations && python manage.py migrate`
3. Перезапустить веб-сервис и `./start_celery.sh`.
4. В админке (Periodic tasks) создать задачу `app_kibershop.tasks.resend_orders_to_platform`, раз в 5 минут.
5. При необходимости перенести старые заказы. Даты у них нет, её задаёт `--date`:
   `python manage.py export_orders_to_platform --date 2026-12-01 --dry-run`, затем без `--dry-run`.

Причина неотправки видна в админке: «Заказы» и «Отправка заказов на платформу». Если платформа недоступна
или не принимает токен, заказы уйдут ближайшей досылкой после исправления. Если платформа отклоняет
конкретный заказ, пауза между попытками растёт до часа; действие «Отправить на платформу повторно»
отправляет его сразу.

Тесты: `python manage.py makemigrations && python manage.py test`

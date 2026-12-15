import json
import logging
import os
import random
import signal
import threading
import uuid
from datetime import datetime, timedelta

import clickhouse_connect
import numpy as np
import redis

CLICKHOUSE_HOST = os.environ.get("CLICKHOUSE_HOST", "localhost")
CLICKHOUSE_USER = os.environ.get("CLICKHOUSE_USER", "default")
CLICKHOUSE_PASSWORD = os.environ.get("CLICKHOUSE_PASSWORD", "")
GEN_SEED = int(os.environ.get("GEN_SEED", "42"))
GEN_INTERVAL = float(os.environ.get("GEN_INTERVAL", "1.5"))
GEN_RATE = float(os.environ.get("GEN_RATE", "8"))
BACKFILL_HOURS = int(os.environ.get("BACKFILL_HOURS", "72"))
SINK = os.environ.get("SINK", "clickhouse")
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_DB = int(os.environ.get("REDIS_DB", "2"))
QUEUE_NAME = "orders_queue"

HOUR_FACTORS = [
    0.2,
    0.15,
    0.1,
    0.1,
    0.1,
    0.15,
    0.3,
    0.5,
    0.7,
    0.9,
    1.0,
    1.1,
    1.3,
    1.3,
    1.1,
    1.0,
    1.0,
    1.1,
    1.3,
    1.6,
    1.8,
    1.7,
    1.2,
    0.6,
]
WEEKEND_FACTOR = 1.15
TREND_PER_DAY = 0.01
TREND_START = datetime(2026, 11, 1)

CITIES = ["Москва", "Санкт-Петербург", "Владивосток", "Новосибирск", "Екатеринбург", "Хабаровск"]
CITY_WEIGHTS = [40, 20, 12, 11, 10, 7]
PAYMENT_METHODS = ["card", "sbp", "cash", "installment"]

SALE_MINUTES = 10
SALE_FACTOR = 5
SALE_EVERY_SECONDS = 3 * 3600
ANOMALY_CHANCE = 0.00002

COLUMNS = [
    "event_time",
    "order_id",
    "user_id",
    "product_id",
    "category",
    "city",
    "price",
    "quantity",
    "payment_method",
]

stop_event = threading.Event()


def handle_stop(signum, frame):
    logging.info("Получен сигнал остановки, дописываю текущий батч")
    stop_event.set()


def update_sale(now, sale_until, seconds):
    if now >= sale_until and random.random() < seconds / SALE_EVERY_SECONDS:
        sale_until = now + timedelta(minutes=SALE_MINUTES)
        logging.info(f"Распродажа с {now:%d.%m %H:%M} до {sale_until:%H:%M}")
    return sale_until


def batch_size(now, sale, seconds):
    rate = GEN_RATE * seconds / GEN_INTERVAL * HOUR_FACTORS[now.hour]
    if now.weekday() >= 5:
        rate *= WEEKEND_FACTOR
    rate *= 1 + TREND_PER_DAY * (now - TREND_START).total_seconds() / 86400
    if sale:
        rate *= SALE_FACTOR
    return np.random.poisson(rate)


def choose_payment(amount, sale):
    if amount < 1000:
        weights = [55, 25, 20, 0]
    elif sale:
        weights = [30, 40, 5, 25]
    elif amount >= 15000:
        weights = [50, 25, 3, 22]
    else:
        weights = [60, 25, 10, 5]
    return random.choices(PAYMENT_METHODS, weights)[0]


def make_order(event_time, products, product_weights, sale):
    product_id, category, base_price = random.choices(products, product_weights)[0]
    price = round(base_price * random.uniform(0.9, 1.0), 2)
    quantity = 1 if random.random() < 0.8 else random.randint(2, 5)
    if random.random() < ANOMALY_CHANCE:
        quantity = 500
    if random.random() < ANOMALY_CHANCE:
        price = 0.01
    city = random.choices(CITIES, CITY_WEIGHTS)[0]
    payment_method = choose_payment(price * quantity, sale)
    user_id = random.randint(1, 5000)
    return [
        event_time,
        uuid.uuid4(),
        user_id,
        product_id,
        category,
        city,
        price,
        quantity,
        payment_method,
    ]


def connect():
    delay = 1
    while True:
        try:
            return clickhouse_connect.get_client(
                host=CLICKHOUSE_HOST, username=CLICKHOUSE_USER, password=CLICKHOUSE_PASSWORD
            )
        except Exception as error:
            logging.warning(f"ClickHouse недоступен: {error}")
        if stop_event.is_set():
            logging.info("Генератор остановлен до подключения к ClickHouse")
            raise SystemExit
        logging.warning(f"Повтор подключения через {delay} с")
        stop_event.wait(delay)
        delay = min(delay * 2, 30)


def write_batch(client, queue, rows):
    delay = 1
    while True:
        try:
            if queue is None:
                client.insert("shop.orders", rows, column_names=COLUMNS)
                logging.info(f"Вставлено заказов: {len(rows)}")
            else:
                queue.rpush(QUEUE_NAME, json.dumps(rows, default=str))
                logging.info(f"В очередь отправлено заказов: {len(rows)}")
            return
        except Exception as error:
            logging.warning(f"Ошибка записи: {error}")
        if stop_event.is_set():
            logging.warning(f"Батч из {len(rows)} заказов не записан из-за остановки")
            return
        logging.warning(f"Повтор записи через {delay} с")
        stop_event.wait(delay)
        delay = min(delay * 2, 30)


def backfill(client, products, product_weights):
    if BACKFILL_HOURS <= 0 or client.command("SELECT count() FROM shop.orders") > 0:
        return
    end = datetime.now().replace(second=0, microsecond=0)
    minute = end - timedelta(hours=BACKFILL_HOURS)
    logging.info(f"Заливаю историю за {BACKFILL_HOURS} ч, начиная с {minute:%d.%m %H:%M}")
    sale_until = datetime.min
    rows = []
    while minute < end and not stop_event.is_set():
        sale_until = update_sale(minute, sale_until, 60)
        sale = minute < sale_until
        for _ in range(batch_size(minute, sale, 60)):
            event_time = minute + timedelta(seconds=random.randint(0, 59))
            rows.append(make_order(event_time, products, product_weights, sale))
        minute += timedelta(minutes=1)
        if minute.minute == 0 or minute == end:
            write_batch(client, None, rows)
            rows = []
    logging.info("Заливка истории закончена")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    random.seed(GEN_SEED)
    np.random.seed(GEN_SEED)

    client = connect()
    products = client.query(
        "SELECT product_id, category, base_price FROM shop.products ORDER BY product_id"
    ).result_rows
    random.shuffle(products)
    product_weights = [1 / rank for rank in range(1, len(products) + 1)]
    logging.info(f"Загружено товаров: {len(products)}")
    backfill(client, products, product_weights)

    queue = None
    if SINK == "redis":
        queue = redis.Redis(host=REDIS_HOST, db=REDIS_DB)
    logging.info(f"Режим записи: {SINK}")

    sale_until = datetime.min
    while not stop_event.is_set():
        now = datetime.now().replace(microsecond=0)
        sale_until = update_sale(now, sale_until, GEN_INTERVAL)
        sale = now < sale_until
        size = batch_size(now, sale, GEN_INTERVAL)
        rows = [make_order(now, products, product_weights, sale) for _ in range(size)]
        if rows:
            write_batch(client, queue, rows)
        stop_event.wait(GEN_INTERVAL)
    logging.info("Генератор остановлен")


if __name__ == "__main__":
    main()

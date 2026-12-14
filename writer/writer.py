import json
import logging
import os
import signal
import threading
import time
from datetime import datetime

import clickhouse_connect
import redis

CLICKHOUSE_HOST = os.environ.get("CLICKHOUSE_HOST", "localhost")
CLICKHOUSE_USER = os.environ.get("CLICKHOUSE_USER", "default")
CLICKHOUSE_PASSWORD = os.environ.get("CLICKHOUSE_PASSWORD", "")
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_DB = int(os.environ.get("REDIS_DB", "2"))
QUEUE_NAME = "orders_queue"
BATCH_ROWS = 2000
FLUSH_SECONDS = 5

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
    logging.info("Получен сигнал остановки, записываю накопленные заказы")
    stop_event.set()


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
            raise SystemExit
        logging.warning(f"Повтор подключения через {delay} с")
        stop_event.wait(delay)
        delay = min(delay * 2, 30)


def insert_rows(client, rows):
    delay = 1
    while True:
        try:
            client.insert("shop.orders", rows, column_names=COLUMNS)
            logging.info(f"Вставлено заказов: {len(rows)}")
            return
        except Exception as error:
            logging.warning(f"Ошибка вставки: {error}")
        if stop_event.is_set():
            logging.warning(f"Пачка из {len(rows)} заказов не записана из-за остановки")
            return
        logging.warning(f"Повтор вставки через {delay} с")
        stop_event.wait(delay)
        delay = min(delay * 2, 30)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    client = connect()
    queue = redis.Redis(host=REDIS_HOST, db=REDIS_DB)
    logging.info(f"Читаю очередь {QUEUE_NAME}")

    rows = []
    last_flush = time.monotonic()
    while not stop_event.is_set():
        item = queue.blpop(QUEUE_NAME, timeout=1)
        if item is not None:
            for row in json.loads(item[1]):
                row[0] = datetime.fromisoformat(row[0])
                rows.append(row)
        if rows and (len(rows) >= BATCH_ROWS or time.monotonic() - last_flush >= FLUSH_SECONDS):
            insert_rows(client, rows)
            rows = []
            last_flush = time.monotonic()
    if rows:
        insert_rows(client, rows)
    logging.info("Writer остановлен")


if __name__ == "__main__":
    main()

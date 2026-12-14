# Аналитика заказов интернет-магазина

Генерирую поток заказов интернет-магазина, складываю его в ClickHouse и смотрю на данные через Superset и Jupyter.

## Архитектура

```mermaid
flowchart LR
    generator -->|батчи в JSON| redis[(Redis<br>orders_queue)]
    redis -->|BLPOP| writer
    writer -->|INSERT пачками| clickhouse[(ClickHouse<br>orders, products)]
    clickhouse -->|materialized view| spm[(sales_per_minute)]
    clickhouse --> superset[Superset]
    spm --> superset
    clickhouse --> jupyter[Jupyter]
    superset_db[(Postgres<br>метаданные)] --- superset
    redis -. кэш .- superset
```

Сервисы в `docker-compose.yml`:

- `clickhouse` - хранилище. При первом старте на пустом томе выполняет скрипты из `clickhouse/init`: база `shop`, справочник `products`, таблица `orders` и materialized view.
- `generator` - раз в `GEN_INTERVAL` секунд собирает батч заказов и кладёт его в очередь Redis (`SINK=redis`) или сразу пишет в ClickHouse (`SINK=clickhouse`). Если таблица `orders` пустая, при старте сначала заливает историю за `BACKFILL_HOURS` часов напрямую в ClickHouse.
- `redis` - очередь `orders_queue` между генератором и writer (база 2) и кэш Superset (база 1).
- `writer` - забирает батчи из очереди, копит пачку до 2000 строк или 5 секунд и вставляет её в ClickHouse одной командой.
- `superset_db` - Postgres с метаданными Superset.
- `superset_init` - разовый контейнер: миграции, создание админа, импорт дашборда из `superset/dashboard.zip`, подключение к ClickHouse. Отрабатывает и завершается.
- `superset` - BI, дашборд.
- `jupyter` - Jupyter Lab с ноутбуком `notebooks/analysis.ipynb`.

Порядок старта задан через `depends_on` и healthcheck: generator и writer ждут, пока ClickHouse и Redis станут healthy; `superset_init` ждёт Postgres, Redis и ClickHouse; `superset` стартует только после успешного завершения `superset_init`.

Если ClickHouse недоступен, writer повторяет вставку с задержками 1, 2, 4 ... до 30 секунд, а генератор продолжает писать в очередь, и она просто растёт. Доставка at-most-once: writer снимает батч из очереди до вставки, поэтому если он упадёт, пока держит пачку в памяти, эти заказы потеряются. Для учебной системы это допустимо.

## Порты и доступы

| Сервис | Адрес | Логин / пароль |
|---|---|---|
| ClickHouse, HTTP | http://localhost:8123 | admin / admin |
| ClickHouse, native | localhost:9000 | admin / admin |
| Superset | http://localhost:8088 | admin / admin |
| Jupyter | http://localhost:8888 | токен `jupyter`, ссылка http://localhost:8888/lab?token=jupyter |

Postgres и Redis наружу не открыты. Все логины, пароли и токены берутся из `.env`.

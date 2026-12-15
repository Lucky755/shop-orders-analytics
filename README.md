# Аналитика заказов интернет-магазина

Генерирую поток заказов интернет-магазина, складываю его в ClickHouse и смотрю на данные через Superset и Jupyter.

Вся система поднимается одной командой `docker compose up`. Генератор на Python изображает поток заказов. Заказы идут через очередь в Redis, отдельный сервис writer пачками пишет их в ClickHouse, там же materialized view считает поминутные агрегаты. Дальше данные смотрятся в дашборде Superset и анализируются в Jupyter-ноутбуке.

Предметная область: интернет-магазин. Одна строка заказа - одна позиция: товар, категория, город, цена за штуку и количество. Товары лежат в отдельном справочнике (35 штук, по 7 в пяти категориях), заказ ссылается на него по `product_id`. Отдельной таблицы пользователей нет, `user_id` - просто число от 1 до 5000. Индивидуальное поле - способ оплаты `payment_method`: `card`, `sbp`, `cash` или `installment` (рассрочка).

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

## Запуск

Нужен Docker с Compose v2.

```bash
cp .env.example .env
docker compose up --build
```

В PowerShell вместо `cp` - `Copy-Item .env.example .env`.

При первом запуске:

1. ClickHouse создаёт схему из `clickhouse/init` и через 10-20 секунд становится healthy.
2. Генератор заливает историю за 72 часа, это около 2 млн строк и меньше минуты. Потом переходит на поток в реальном времени.
3. `superset_init` прогоняет миграции и импортирует дашборд, это примерно минута. После этого Superset открывается на порту 8088, дашборд - в разделе Dashboards, «Продажи интернет-магазина».

Состояние сервисов видно в `docker compose ps`. `docker compose down` останавливает систему с сохранением данных, `docker compose down -v` удаляет тома, и следующий запуск начнётся с нуля.

## Настройки

Все параметры лежат в `.env`, шаблон - `.env.example`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD` | admin / admin | пользователь ClickHouse |
| `CLICKHOUSE_DB` | shop | база, которую создаёт образ ClickHouse |
| `TZ` | Europe/Moscow | часовой пояс; по нему считается суточная кривая и время в Superset |
| `GEN_SEED` | 42 | seed для `random` и `numpy.random` |
| `GEN_INTERVAL` | 1.5 | интервал между батчами, секунды |
| `GEN_RATE` | 8 | средний размер батча до поправок на час, выходные и тренд |
| `BACKFILL_HOURS` | 72 | сколько часов истории залить при пустой таблице, 0 - не заливать |
| `SINK` | redis | куда пишет генератор: `redis` (через writer) или `clickhouse` (напрямую) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | superset | метабаза Superset |
| `SUPERSET_SECRET_KEY` | строка-заглушка | ключ Superset, для чего-то кроме учёбы надо поменять |
| `SUPERSET_ADMIN_USER`, `SUPERSET_ADMIN_PASSWORD` | admin / admin | админ Superset |
| `JUPYTER_TOKEN` | jupyter | токен входа в Jupyter |

## Схема данных

`shop.products` - справочник товаров: `product_id`, `name`, `category`, `base_price` (цена в рублях). Движок MergeTree, `ORDER BY product_id`.

`shop.orders` - заказы:

| Поле | Тип | Роль |
|---|---|---|
| `event_time` | DateTime | время заказа, по нему партиционирование |
| `order_id` | UUID | идентификатор, генерируется в Python |
| `user_id` | UInt32 | покупатель, число от 1 до 5000 |
| `product_id` | UInt32 | ссылка на `products` |
| `category` | LowCardinality(String) | размерность, категория товара |
| `city` | LowCardinality(String) | размерность, город |
| `price` | Float32 | метрика, цена за штуку |
| `quantity` | UInt16 | метрика, количество |
| `payment_method` | LowCardinality(String) | индивидуальное поле, способ оплаты |

Партиционирование по дням (`toYYYYMMDD(event_time)`), `ORDER BY (category, event_time)`: почти все запросы ограничены по времени и группируют по категории, так ClickHouse читает меньше данных.

`shop.sales_per_minute` - агрегат по минутам, городам, категориям и способам оплаты: число заказов, проданные штуки, выручка. Его заполняет materialized view `sales_per_minute_mv` при каждой вставке в `orders`. Движок SummingMergeTree складывает строки с одинаковым ключом только при фоновых слияниях, поэтому в запросах к этой таблице всегда нужны `sum()` и `GROUP BY`, иначе числа задвоятся.

## Как генерируются данные

- Размер батча берётся из распределения Пуассона со средним `GEN_RATE` × коэффициент часа × 1.15 в выходные × тренд +1% в сутки. Коэффициенты часов от 0.1 ночью до 1.8 в 20 часов, днём есть подъём около полудня.
- Товары выбираются с весом 1/ранг: несколько хитов и длинный хвост. Порядок хитов зависит от seed.
- Города с весами: Москва 40%, Санкт-Петербург 20%, дальше Владивосток, Новосибирск, Екатеринбург и Хабаровск.
- Цена - `base_price` со скидкой от 0 до 10%. Количество в 80% случаев 1, иначе от 2 до 5.
- Способ оплаты по умолчанию: card 60%, sbp 25%, cash 10%, installment 5%. До 1000 рублей рассрочки нет, а наличных больше; от 15000 рублей рассрочка около 22%, наличные около 3%.

Аномалии (флага в базе у них нет, ноутбук находит их сам):

- распродажа: 10 минут заказов в 5 раз больше, доля СБП и рассрочки растёт; начинается в среднем раз в 3 часа;
- одиночный заказ на 500 штук;
- одиночный заказ по цене 0.01 рубля.

Заказов на 500 штук и заказов по цене 0.01 получается примерно по десять в сутки.

## Проверка сохранности данных

```bash
docker compose exec clickhouse clickhouse-client -q "SELECT count() FROM shop.orders"
docker compose down
docker compose up -d
docker compose exec clickhouse clickhouse-client -q "SELECT count() FROM shop.orders"
```

Второе число не меньше первого: данные ClickHouse лежат в томе `clickhouse_data`, метаданные Superset - в `superset_db_data`. Посмотреть, как заполняется materialized view:

```bash
docker compose exec clickhouse clickhouse-client -q "SELECT minute, sum(orders_count), sum(revenue) FROM shop.sales_per_minute GROUP BY minute ORDER BY minute DESC LIMIT 5"
```

## Дашборд Superset

![Дашборд Superset](docs/screenshots/superset_dashboard.png)

На дашборде пять графиков: выручка за последний час (Big Number), выручка по минутам, выручка по категориям, выручка по способам оплаты и топ-10 товаров. Все, кроме топа товаров, построены на `sales_per_minute`, то есть на агрегате из materialized view. Топ товаров строится на виртуальном датасете `orders_with_products`, где к заказам присоединены названия товаров.

Есть два фильтра: город и период (по умолчанию последние 24 часа). Фильтр периода не действует на «Выручку за последний час», у неё свой интервал. Дашборд обновляется каждые 10 секунд, кэш данных Superset живёт тоже 10 секунд.

## Анализ в Jupyter

Ноутбук `notebooks/analysis.ipynb` сохранён вместе с результатами, графики видны прямо на GitHub. Запросы в нём: заказы и выручка по часам суток, выручка по категориям и способам оплаты, поминутная статистика из `sales_per_minute` и заказы с подозрительными количеством или ценой.

![Заказы по часам суток](docs/screenshots/jupyter_daily.png)

![Выручка по категориям и способам оплаты](docs/screenshots/jupyter_categories.png)

![Поминутная выручка и найденные аномалии](docs/screenshots/jupyter_anomalies.png)

Распродажи ищу по числу заказов в минуту: сравниваю каждую минуту с медианой часового окна вокруг неё и считаю z-score как (заказы - медиана) / sqrt(медиана). Порог 6. Заказы на 500 штук и по цене 0.01 находятся обычным запросом к `orders`.

Выводы по данным с 24 по 27 ноября:

- суточный цикл хорошо виден: ночью около 2,4 тыс. заказов в час, вечером с 19 до 21 часа больше 45 тыс., разница почти в 19 раз;
- по выручке лидирует бытовая техника (около 45%), за ней электроника (около 38%);
- картой оплачено 48% выручки, через СБП 28%, в рассрочку 19%, наличными около 5%; рассрочку чаще берут на дорогие товары;
- найдена 21 распродажа по 10 минут, 34 заказа на 500 штук и 48 заказов по цене 0.01 рубля.

## Структура репозитория

```
.
├── docker-compose.yml
├── .env.example
├── pyproject.toml          настройки ruff
├── clickhouse/init/        схема, справочник товаров, materialized view
├── generator/              генератор заказов
├── writer/                 чтение очереди и запись в ClickHouse
├── superset/               образ, конфиг, init.sh, экспорт дашборда
├── jupyter/                образ Jupyter
├── notebooks/              analysis.ipynb
└── docs/screenshots/       скриншоты для README
```

Код генератора и writer проверяется так: `ruff check generator writer` и `ruff format --check generator writer`.

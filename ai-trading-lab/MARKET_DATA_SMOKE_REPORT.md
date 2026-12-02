# MARKET_DATA_SMOKE_REPORT — Market Data Recorder v0.1 (Multi-Horizon v0.2, Track C)

Статус на 2026-12-02: **smoke test НЕ выполнен.** Код готов к запуску на машине владельца; результаты измерений будут добавлены после прогона. Чисел из реального рынка в этом отчёте нет (CLAUDE.md, правило 5).

Ветка: `research/market-data-recorder-smoke` (от `release/multi-horizon-v0.2`, ветки v0.1/v0.2 не изменялись).

## 1. Был ли smoke раньше

Нет. FINAL_AUDIT_V02.md §13, PROJECT_STATE_V02.md и EXPERIMENT_LOG_V02.md (X14) фиксируют: рекордер — только код и 9 синтетических тестов, ни одного сетевого подключения; доступность, rows/s, байты/сутки, CPU/RAM, сеть не измерены.

## 2. Почему не запущен в облаке

Облачный прокси отклоняет соединения со всеми биржами (api.binance.com, fapi.binance.com, data-api.binance.vision, Bybit, OKX, Coinbase, Kraken, Hyperliquid: `CONNECT tunnel failed, response 403`, 2026-12-02). Обходить ограничения запрещено (правило 6). Запуск через Remote Control на компьютере владельца дважды не состоялся (запрос отклонён). Поэтому ниже — точные команды для ручного запуска.

## 3. Готовность кода v0.1 (проверка без сети)

Тесты `tests/collector`: 9 исходных + 4 новых = 13 passed. Прогон обвязки против локального имитатора биржи (WS + REST на 127.0.0.1, 190 с) прошёл полностью: проба, запись, автостоп, анализ.

Найдено при проверке (в v0.1 не исправлялось; обвязка smoke обходит это в своём подклассе):

| # | Проблема в v0.1 | Последствие | В smoke (MDR-S1) |
|---|---|---|---|
| R1 | `flush()` каждую секунду: отдельный Parquet на поток/символ, ~8,8 КБ даже для 1 строки | >250 тыс. файлов и >2 ГБ в сутки только от 1 с сэмплера; квота 2 ГБ кончится примерно за сутки | flush раз в 60 с (`--flush-s`) + оценка «после компакции» |
| R2 | `used_bytes()` обходит всё дерево при каждой записи | O(файлов²) CPU, растёт со временем | инкрементальный счётчик; стоимость обхода v0.1 измеряется в анализе |
| R3 | `poll_loop` без обработки исключений | один таймаут REST молча останавливает 1 с сэмплер, OI и проверку часов | ошибки логируются как пропуски, цикл продолжается |
| R4 | исключение парсера рвёт WS-соединение целиком | лишние переподключения и потеря данных | ошибки парсинга считаются, соединение сохраняется |
| R5 | `cli.py` использует модуль `resource` | не запускается на Windows | psutil |
| R6 | realized funding (`/fapi/v1/fundingRate`) не опрашивается сервисом | в записи только индикативная ставка из markPrice | проба REST; добавить в сервис до 24 ч пилота |
| R7 | websockets 17 берёт прокси из переменных окружения | при системном прокси/VPN соединение пойдёт через него | проверять окружение перед запуском |

Схема записи, парсеры, дедупликация, сэмплер, квота и запрет order/account-эндпоинтов — без изменений.

## 4. Что делает smoke (MDR-S1)

* Предварительная проба 14 публичных REST-эндпоинтов (стакан, сделки, aggTrades, funding history, premiumIndex, OI текущий и исторический, время). HTTP 403/451 или «restricted location» → немедленная остановка, отчёт `SOURCE_UNAVAILABLE`.
* Запись 900 с: spot kline_1m (9 символов), bookTicker BTC/ETH/SOL (каждое обновление + 1 с выборка), futures markPrice@1s, OI каждые 300 с, время сервера каждую секунду.
* Автостоп: длительность ≤ 1800 с (жёстко), лимит диска 512 МБ (писатель + сторожевой поток), отказ без `--i-am-authorized`, отказ при непустой папке.
* Проба доступности WS depth20@100ms, aggTrade, forceOrder по 60 с (только счётчики, данные не хранятся).
* Анализ: спреды p50/p90/p95/p99 (по обновлениям и по секундной выборке), пропуски и дубли kline, монотонность update id, интервалы markPrice, задержка биржа→локально с поправкой на часы, переподключения, CPU/RAM (каждые 5 с), сетевой трафик (приложение и система), диск по потокам, экстраполяция на сутки/неделю/месяц (как записано и после компакции).

## 5. Команды для владельца (Windows, PowerShell)

Перед запуском: выключить VPN/прокси. Если Binance недоступен из вашей сети, скрипт остановится сам — не обходить.

```powershell
git clone -b research/market-data-recorder-smoke --depth 1 https://github.com/mobilis-fd/ajtbd-skills mdr-smoke
cd mdr-smoke\ai-trading-lab
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements-recorder-smoke.txt
python -m pytest -q tests/collector          # ожидается 13 passed
python -m src.collector.smoke --duration 900 --quota-mb 512 --out .\data\recorder_smoke --i-am-authorized
```

Время ~18 минут. Результат: `data\recorder_smoke\smoke_report.json` и `smoke_analysis.json` — прислать в тред. Повторный анализ без сети: `python -m src.collector.smoke_analyze .\data\recorder_smoke`. Данные в git не коммитятся (`/data/` в .gitignore). После разбора папку можно удалить.

## 6. Доступность и условия использования (по документации, проверено 2026-12-02)

| Данные | Публичный источник (без ключей) | История | Используется в smoke |
|---|---|---|---|
| Лучшая цена (top of book) | WS `<sym>@bookTicker` (spot, real-time; в spot нет event time), REST `/api/v3/ticker/bookTicker` | нет архива котировок в API | да, запись + 1 с сэмплер |
| Стакан L2 | WS `<sym>@depth20@100ms` / diff depth 100–250 мс; REST `/api/v3/depth`, `/fapi/v1/depth` | только снапшот «сейчас» | только проба 60 с, не хранится |
| Сделки | WS `<sym>@aggTrade`/`@trade`; REST `/api/v3/trades`, `/aggTrades`, `/fapi/v1/aggTrades` | aggTrades по времени; архив data.binance.vision | только проба 60 с |
| Funding | WS `markPrice@1s` (индикативная ставка `r`, время следующего funding `T`); REST `/fapi/v1/fundingRate` (до 1000 записей, лимит 500 запросов/5 мин/IP при limit ≤ 200), `/fapi/v1/premiumIndex` | полная история фактических ставок | markPrice записывается; REST — проба |
| Open interest | REST `/fapi/v1/openInterest` (текущее), `/futures/data/openInterestHist` (5m–1d) | статистика OI только за последний месяц (по документации) → для истории нужен собственный сбор | опрос каждые 300 с |
| Ликвидации | WS `forceOrder` | нет | только проба 60 с |

Ограничения соединений (spot WS): соединение живёт не более 24 ч (плановый разрыв), ping каждые 20 с, pong в течение минуты, до 1024 потоков на соединение, до 300 подключений за 5 мин с IP, до 5 входящих сообщений в секунду от клиента. Для 24/7 сбора разрыв раз в сутки — норма, его нужно обрабатывать как ожидаемый, а не как ошибку.

Условия использования:
* Архив data.binance.vision (Binance Vision Terms of Use, ред. 26.08.2026): CC BY-NC-SA 4.0; разрешены исследования и личный непроизводственный бэктест; запрещены коммерческое использование, перепродажа, «live proprietary trading execution», платные сигналы; при распространении производных — атрибуция и та же лицензия. Это касается архива, не live API.
* Live REST/WS: отдельной лицензии на публичные рыночные данные Binance не публикует; на форуме разработчиков официального ответа нет (только мнения пользователей). Действуют общие Terms of Use и Prohibited Use Policy, включая запрет обслуживания из ограниченных юрисдикций. Список запрещённых стран (binance.com/en/legal/list-of-prohibited-countries) не удалось прочитать автоматически (встроенный PDF) — владельцу нужно проверить свою юрисдикцию вручную, отдельно для спота и деривативов.
* Для нашего проекта: личное исследование без перепродажи и без публикации сырых данных — в рамках «некоммерческого» сценария. Сырые данные в публичный репозиторий не коммитим (CLAUDE.md, правило 7). Любое коммерческое использование (продажа сигналов, сервис для третьих лиц) потребует письменной лицензии Binance.

Источники: https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf ; https://dev.binance.vision/t/public-rest-api-for-commercial-use-case/23067 ; https://www.binance.com/en/legal/list-of-prohibited-countries/ ; https://developers.binance.com/en/docs/products/spot/web-socket-streams ; https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams ; https://developers.binance.com/legacy-docs/binance-spot-api-docs/faqs/market_data_only ; https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Open-Interest-Statistics ; https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History

## 7. Результаты измерений

Ожидают прогона владельцем: спреды BTC/ETH/SOL (p50/p90/p95/p99), пропуски, дубли, временные метки, задержки, переподключения, CPU/RAM/сеть/диск, объём хранения за сутки/неделю/месяц.

## 8. Ограничения

* 15 минут — одно окно; спреды и объёмы зависят от времени суток и волатильности. Экстраполяция линейная.
* Один источник (Binance). Другие площадки в коде не реализованы.
* Не запускалось: постоянный сбор, 24 ч пилот, L2-история, ликвидации (кроме 60 с пробы). Ключей, ордеров и позиций нет.

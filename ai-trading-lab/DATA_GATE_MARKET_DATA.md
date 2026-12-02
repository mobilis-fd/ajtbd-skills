# DATA GATE — рыночные данные Binance (Market Data Recorder)

Создан 2026-12-02 по указанию владельца. Это не юридическое заключение. Ответ HTTP 200 не является доказательством права на использование.

## Статус

| Пункт | Источник | Исследовательский сбор и анализ (сценарий A) | Использование в собственной торговой системе (сценарий B) |
|---|---|---|---|
| **MD-L1** | Исторический архив **Binance Vision** (`data.binance.vision`) | **РАЗРЕШЕНО с условиями**: CC BY-NC-SA 4.0 + Vision Dataset Terms v1.0; только «purely personal non-production research», атрибуция, без перепродажи и публикации сырых данных | **ЗАПРЕЩЕНО** текстом условий: «You shall not use the Datasets for live proprietary trading execution, automated commercial order generation» (п. 4.2) |
| **MD-L2** | Публичные **REST/WebSocket API** без ключа (`api`/`fapi.binance.com`, `stream`/`fstream.binance.com`) | **ОТКРЫТ, допускается для пилота**: прямого запрета не найдено; применимы общие Terms of Use (лицензия «non-commercial personal use», запрет обхода ограничений по стране), лимиты API (бан IP при нарушениях) | **ОТКРЫТ, НЕ РЕШЁН**: ни один документ Binance прямо не регулирует использование живых публичных данных; при торговле через ключи добавятся API Key Terms и условия аккаунта |
| **MD-L3** | Юрисдикция владельца | **ОТКРЫТ**: список запрещённых стран Binance автоматически не прочитан; владельцу проверить вручную (спот и деривативы отдельно). Технически все эндпоинты из сети владельца ответили без ограничений (без VPN) | то же + требования к аккаунту |

Гейт для сценария B закрыт, пока MD-L2 и MD-L3 не получат письменный ответ Binance (или юриста) и отдельное решение владельца. Архив Vision (MD-L1) не смешивается с данными для торговли.

## Документы (прочитаны 2026-12-02)

| Документ | Дата | Ключевое |
|---|---|---|
| [Binance Vision Dataset Terms v1.0](https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf) | 26.08.2026 | п. 2.1 «data.binance.vision and associated endpoints»; п. 3.1 CC BY-NC-SA 4.0; п. 3.4 «Commercial licensing is strictly excluded»; п. 4.1 «algorithmic historical backtesting for purely personal non-production research»; п. 4.2 запрет live trading; п. 4.3 запрет перепродажи; п. 7.1–7.2 соблюдать лимиты, не обходить их |
| [Binance Terms of Use](https://www.binance.com/en/terms) (PDF) | вступили 27.10.2026 | п. 27 лицензия «for non-commercial personal or internal business use» (пересказ, раздел прочитан не полностью); п. 25.5 запрет обходить ограничения по странам; ссылки на Prohibited Use Policy и List of Prohibited Countries (не прочитаны) |
| [API Key Terms v2.0](https://www.binance.com/en/about-legal/terms-binance-api) | 9.07.2026 | о ключах и «related API data»; персональная отзывная лицензия; запрет манипулирования. Применимость к данным без ключа не ясна |
| [USD-M General Info](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/general-info) | 2.12.2026 | лимиты по IP; отступать при HTTP 429; автоматический бан IP (418) |
| [Список запрещённых стран](https://www.binance.com/en/legal/list-of-prohibited-countries/) | — | не прочитан (встроенный PDF) |

Открытые вопросы для письменного запроса в Binance:
1. Разрешено ли частному лицу хранить данные публичных REST/WebSocket API для личного исследования неограниченно долго?
2. Разрешено ли использовать эти данные как вход собственной автоматической торговой системы (свои средства, без распространения)?
3. Распространяются ли Vision Dataset Terms («associated endpoints») на живые публичные эндпоинты?

## Связанные документы

`MARKET_DATA_SMOKE_REPORT.md` §8, `MARKET_DATA_PILOT_READINESS.md` §7. Сырые данные в публичный репозиторий не коммитятся (CLAUDE.md, правило 7).

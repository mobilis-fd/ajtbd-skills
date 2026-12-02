# Реестр экспериментов и состояние исследований (на 02.12.2026)

Сводный указатель. Каждый эксперимент живёт в своей ветке. Цифры и выводы — только в отчётах по ссылкам, здесь они не пересчитываются. Предыдущие результаты не менялись.

| ID | Что | Ветка / папка | Статус | Основной документ |
|---|---|---|---|---|
| MVP v0.1 | Крипто 1m, E01/E02 | `release/mvp-v0.1` | Завершён: все кандидаты отрицательны после издержек; holdout не запускался | PROJECT_STATE.md |
| MH-v0.2 | Multi-Horizon, крипто | `release/multi-horizon-v0.2` | Development и validation выполнены; исторический тест не запускался; рекордер Track C не запускался | PROJECT_STATE_V02.md, FINAL_AUDIT_V02.md |
| EQ v0.3-pre | Скрининг календарных эффектов ETF (EQ01–EQ03) | `research/equity-screening-v03-pre`, `equity_v03pre/` | Завершён; дальше пошёл только EQ03 | EQUITY_SCREENING_REPORT.md |
| EQ03-PV01 | Портфельный replay TLT в конце месяца, $100 | `research/eq03-portfolio-validation-v03`, `eq03_pv01/` | Вердикт «Неопределённо»; разработка заморожена; идёт только бумажное проспективное наблюдение (24 окна с 24.12.2026) | EQ03_PORTFOLIO_REPORT.md, EQ03_AUDIT_ADDENDUM.md |
| EQ04 | IEF после аукционов 10-летних нот | `research/eq04-treasury-auction-screening`, `eq04/` | Отрицательный; закрыт владельцем 02.12.2026 | EQ04_SCREENING_REPORT.md |
| EQ06 | Потоки капитала ETF iShares | `research/eq06-fund-flow-discovery`, `eq06/` | **SUSPENDED — DATA ACCESS AND LICENSING** (02.12.2026); Data Gate открыт; исторических торговых результатов нет | eq06/EQ06_STATUS.md |
| EQ06-SEC | Месячные потоки N-PORT/N-SAR | там же | Резерв, работа не ведётся | eq06/EQ06_SEC_DATA_FEASIBILITY.md |

## Текущее состояние проекта

- Живой торговли, торговых ключей, демо и реальных позиций нет.
- Приоритет с 02.12.2026: Market Data Recorder из MH-v0.2, только локальный 15-минутный smoke test на публичных read-only данных, без постоянного сбора (отдельная задача, отчёт MARKET_DATA_SMOKE_REPORT.md).
- EQ06 заморожен по причинам доступа к данным и лицензии, см. eq06/EQ06_STATUS.md.

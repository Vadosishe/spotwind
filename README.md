# SpotWind — Real-Time Wind & Ice Forecasting Service

**Live Demo:** [wind.cross-roads.pro](https://wind.cross-roads.pro/)

Production service for kitesurfers, wingfoilers, and sailors in the Vologda Region (Rybinsk Reservoir & nearby lakes). Built with **FastAPI**, **APScheduler**, **SQLite**, **Matplotlib / NumPy**, and **VK Bot API**.

---

## Architecture & Core Features

- **Multi-Model Forecast Comparison (`ECMWF`, `ICON`, `GFS`):** Polls weather forecasts every 60 minutes, highlights inter-model divergence, sharp wind drops (lulls), and direction shifts.
- **Automated Forecast Verification (`MAE` & `Bias`):** Evaluates forecast accuracy against real telemetry from local weather stations (`station_collector.py` polling every 5 minutes).
- **Physics-Based Ice Growth & Water Level Engine (`ICE_SPEC.md`):** Ensemble seasonal ice-thickness calculation using the differential Zubov growth model across weather models with crowd-sourced VK report assimilation, outlier filtering, and photo archiving.
- **Health & Degradation Monitoring (`/health`):** Tracks station freshness, forecast staleness, and VK bot loop health, returning structured HTTP 200 degraded or 503 states.
- **VK Community Bot & Chart Rendering:** Supports commands (`/поляна`, `/каталка`, `/кто_врет`, `/споты`, ice reports) and sends dynamically generated Matplotlib forecast & telemetry PNG charts directly into chats.
- **Persistence & Automated Retention Backups:** SQLite storage with thread-safe connection handling, indexed queries, and scheduled retention backups (`scripts/backup_db.py`, `scripts/backup_db.sh`).
- **Automated Test Suite (`pytest`):** Isolated test database fixtures and mocked external HTTP/API integrations covering endpoints, resilience, ice physics, water levels, and VK bot formatting.

---

## Quick Start

### Local Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env (optional: set VK_GROUP_TOKEN, INTERNAL_PUSH_TOKEN, ADMIN_PEER_IDS)
python main.py
```

Open `http://localhost:8000` in your browser.

### Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
```

### Running Tests

```bash
pip install -r requirements-dev.txt
pytest
```

---

## Русская версия

**Прод-демо:** [wind.cross-roads.pro](https://wind.cross-roads.pro/)

Сервис мониторинга ветра, уровня воды и ледовой обстановки для кайтеров, вингеров и яхтсменов (Рыбинское вдхр. и озёра Вологодской области).

### Основные возможности

1. **Сравнение 3 моделей прогноза (`ECMWF`, `ICON`, `GFS`)**: опрос каждые 60 минут, выявление расхождений моделей, резких спадов ветра и сдвигов направления.
2. **Оценка точности моделей (`MAE`, `Bias`)**: объективное сравнение прогнозов с реальными показаниями метеостанций (опрос каждые 5 минут).
3. **Физическая модель льда (`ICE_SPEC.md`)**: ансамблевый расчёт толщины льда по дифференциальной формуле Зубова с ассимиляцией пользовательских замеров из ВК-бота и фильтрацией выбросов.
4. **Бот ВКонтакте и графики**: генерация PNG-графиков фактического ветра и прогнозов через `Matplotlib` и отправка по командам `/поляна`, `/каталка`, `/кто_врет`, `/споты`.
5. **Мониторинг `/health`, бэкапы SQLite и тесты `pytest`**: контроль свежести данных, ротация резервных копий и автотесты с изоляцией БД и моками сетевых вызовов.

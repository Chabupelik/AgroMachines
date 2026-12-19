# AgroMachines

[English](README.md) | **Русский**

Веб-приложение каталога сельскохозяйственной техники с приёмом заявок на обратный звонок, уведомлениями в Telegram и административной панелью (`AgroPanel`) с ролевой моделью доступа.

Публичная часть представляет собой SPA на Vue 3, бэкенд написан на FastAPI с PostgreSQL, Redis и S3-совместимым хранилищем MinIO для фотографий техники.

---

## Архитектура

Проект состоит из двух основных частей: **Frontend** (Vue 3 SPA) и **Backend** (Python / FastAPI), использующих PostgreSQL, Redis и MinIO.

```text
┌────────────────────────────────────────────────────────────────────────┐
│                            Web Client (SPA)                            │
│        Vue 3 + Tailwind CSS 4  │  Pinia + Axios  │  Turnstile          │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ HTTPS
┌───────────────────────────────────▼────────────────────────────────────┐
│                       Reverse Proxy (Nginx / TLS)                      │
│   / -> frontend/dist   │   /api/* -> :8000   │   /media/* -> :9002     │
└──────────────┬─────────────────────────────────────────┬───────────────┘
               │                                         │
┌──────────────▼──────────────────────┐   ┌──────────────▼───────────────┐
│        Backend (FastAPI, :8000)     │   │      MinIO S3 (:9002->9000)  │
│  ┌────────────────────────────────┐ │   │   Бакет с WebP-фотографиями  │
│  │ API v1: auth, machines, leads, │ │   └──────────────▲───────────────┘
│  │ audit, telegram (/webhook)     │─┼──────────────────┘ (aioboto3 +
│  ├────────────────────────────────┤ │                      Pillow WebP)
│  │ BackgroundTasks                │─┼──► Telegram Bot API
│  └──────┬──────────────────┬──────┘ │
└─────────┼──────────────────┼────────┘
          │                  │
┌─────────▼────────┐ ┌───────▼───────────────────────────────────────────┐
│  PostgreSQL 16   │ │                     Redis 7                       │
│  users, machines │ │  Кэш каталога, блокировки, blacklist/отзыв JWT,   │
│  leads, audit    │ │  fixed-window rate-limit                          │
└──────────────────┘ └───────────────────────────────────────────────────┘
```

### Основные потоки и устройство

* **Порты и раздача статики:** в `docker-compose.yml` приложение FastAPI слушает `127.0.0.1:8000`, а MinIO — `127.0.0.1:9002` (контейнерный порт `9000`, веб-консоль отключена через `MINIO_BROWSER=off`). В продакшене перед ними ставится reverse proxy (например, Nginx с TLS), который отдаёт собранный `frontend/dist` и проксирует `/api/` на `:8000`, а `/media/` на `:9002`. FastAPI также поддерживает раздачу SPA напрямую при наличии `frontend/dist` внутри контейнера `/code/frontend/dist` или рядом с `backend/` (при этом в `docker-compose.yml` путь `/code` перекрыт bind-mount `./backend:/code`).
* **Кэширование каталога:** ответы `GET /api/v1/machines/` (`machines:list:{limit}:{offset}`) и `GET /api/v1/machines/{id}` (`machine:detail:{id}`) кэшируются в Redis на 3600 с с распределённой блокировкой (`redis.lock`) для защиты от одновременного прогрева при промахе кэша. При создании, изменении или удалении техники кэш инвалидируется.
* **Обработка фотографий:** при загрузке через админ-панель изображения конвертируются через Pillow в формат WebP (`quality=80`) в отдельном потоке (`asyncio.to_thread`) и сохраняются в MinIO под именем `<uuid>.webp`. Бакет и политика публичного чтения (`s3:GetObject`) создаются автоматически при первой загрузке. При редактировании или удалении карточки неиспользуемые объекты удаляются из MinIO.

---

## Каталог, заявки и Telegram-бот

1. **Публичный каталог:**
   * Главная страница (последние модели, информация о компании, форма обратного звонка), полный каталог `/machines` с пагинацией, карточка модели `/machines/:id-:slug` с галереей, характеристиками из JSONB и статусом наличия («В наличии» / «Под заказ»), а также страницы `/policy` и `/terms`, рендерящие локальный Markdown через `marked`.
2. **Приём заявок (`POST /api/v1/leads/`):**
   * Перед сохранением проверяется токен Cloudflare Turnstile (`https://challenges.cloudflare.com/turnstile/v0/siteverify`), имя экранируется через `html.escape`, а номер телефона валидируется и приводится к формату E.164 библиотекой `phonenumbers` (регион по умолчанию `RU`).
   * **Защита от дублей:** для одного номера нельзя создать вторую активную заявку — проверка выполняется в сервисе, а на уровне PostgreSQL действует частичный уникальный индекс `uniq_active_phone` на `leads(client_phone) WHERE status IN ('NEW', 'IN_PROGRESS')`.
   * После коммита ответ `201 Created` возвращается сразу, а отправка сообщения в чат менеджеров выполняется через `BackgroundTasks`; полученный `message_id` сохраняется в `leads.tg_message_id`.
3. **Обработка заявок в Telegram и админке:**
   * В Telegram-сообщение добавляется inline-кнопка **«Взять в работу»** (`callback_data: take_lead_{id}`).
   * Webhook `POST /api/v1/telegram/webhook` проверяет заголовок `X-Telegram-Bot-Api-Secret-Token` (`TG_WEBHOOK_SECRET`), ставит блокировку в Redis (`lock:lead:take:{id}`, `NX`, TTL 10 с) и ищет сотрудника по `users.telegram_username` (привязывается суперадминистратором в панели).
   * Статус переводится атомарным `UPDATE ... WHERE id = ... AND status = 'NEW'`, после чего исходное сообщение в Telegram редактируется: добавляется `@username` менеджера и убирается кнопка (либо выводится причина отказа, если Telegram не привязан к учётной записи или заявку уже забрали).
   * Закрытие заявки (`IN_PROGRESS` -> `DONE`) выполняется из веб-интерфейса `/admin/leads` (таблица заявок автоматически опрашивает API каждые 30 с); бот при этом также обновляет исходное сообщение в чате.

---

## Авторизация, роли и защита API

* **Токены и сессия:**
  * При входе (`POST /api/v1/auth/login`) выдаётся `access_token` (по умолчанию 15 мин, хранится в памяти в Pinia) и `refresh_token` (по умолчанию 7 дней, записывается в cookie `HttpOnly; Secure; SameSite=Strict`). В `localStorage` сохраняется только `agro_username` для отображения логина после перезагрузки.
  * `POST /api/v1/auth/refresh` реализует ротацию: использованный refresh-токен заносится в Redis-blacklist (`token_blacklist:{jti}`) на остаток срока жизни и выдаётся новая пара токенов. Axios-интерцептор на фронтенде автоматически обновляет `access_token` при получении `401` и ставит параллельные запросы в очередь.
  * При выходе (`POST /api/v1/auth/logout`), смене пароля/роли, блокировке или удалении сотрудника его токены отзываются через `token_blacklist:{jti}` и отметку времени `user_revoked:{user_id}`; активный профиль кэшируется в Redis на 120 с (`user_cache:{id}`).
  * Пароли хэшируются алгоритмом Argon2 (`argon2-cffi`).
* **Ролевая модель (RBAC):**
  * `SUPERADMIN` — полный доступ: управление персоналом (`/admin/users`), просмотр журнала аудита, управление техникой и заявками, удаление заявок. Создание или назначение роли `SUPERADMIN` через API запрещено.
  * `ADMIN` — управление заявками и каталогом техники, просмотр журнала аудита (без управления пользователями и удаления заявок).
  * `EDITOR` — только управление карточками техники (`/admin/machines`).
  * `MANAGER` — только работа с заявками (`/admin/leads`; перевести заявку в `DONE` может взявший её менеджер или `SUPERADMIN`).
* **Журнал аудита (`audit_logs`):** фиксирует создание/изменение/удаление техники, создание и смену статусов заявок (включая взятие из Telegram), а также удаление заявок; в панели доступна фильтрация по событию, типу объекта и инициатору.
* **Ограничение запросов и IP:** маршруты `POST /api/v1/auth/login` и `POST /api/v1/leads/` защищены fixed-window лимитером в Redis (**5 запросов за 60 секунд** с одного IP на маршрут). IP клиента берётся из `CF-Connecting-IP` -> `X-Real-IP` -> `X-Forwarded-For` -> `request.client.host`.

---

## Стек технологий

| Компонент | Технологии |
|---|---|
| **Frontend** | Vue 3 (`3.5`), Vite 8, Pinia 3, Vue Router 5, Tailwind CSS 4, Axios, `marked` |
| **Backend** | Python 3.12, FastAPI (`0.110`), Uvicorn, SQLAlchemy 2.0 (`asyncpg`), Alembic, Pydantic v2 |
| **Базы данных и кэш** | PostgreSQL 16 (`postgres:16-alpine`), Redis 7 (`redis:7-alpine`) |
| **Хранилище медиа** | MinIO (`alpine` + `minio`/`mc`), `aioboto3`, Pillow (конвертация в WebP) |
| **Авторизация и валидация** | PyJWT (`HS256`), `argon2-cffi`, `phonenumbers`, Cloudflare Turnstile (`httpx`) |
| **Инфраструктура и CI/CD** | Docker, Docker Compose, GitHub Actions (`oxlint`, `eslint`, `vitest`, `ruff`, `mypy`, `pytest`, сборка и деплой по SSH/SCP) |

---

## Структура репозитория

```text
.
├── backend/
│   ├── alembic/                  # Миграции БД (async Alembic)
│   ├── app/
│   │   ├── api/v1/               # Роутеры: auth, machines, leads, audit, telegram
│   │   ├── core/                 # Настройки (Pydantic Settings), JWT и Argon2
│   │   ├── db/                   # Async SQLAlchemy engine и Redis-клиент
│   │   ├── integrations/         # MinIO (S3 + WebP), Telegram Bot API, Turnstile
│   │   ├── models/               # ORM-модели: User, Machine, Lead, AuditLog
│   │   ├── repositories/         # Слой доступа к PostgreSQL
│   │   ├── schemas/              # Pydantic-схемы запросов и ответов
│   │   ├── services/             # Бизнес-логика (auth, machines, leads, audit)
│   │   ├── workers/              # Фоновые задачи Telegram (BackgroundTasks)
│   │   └── main.py               # Точка входа FastAPI, /health, /ready, раздача SPA
│   ├── tests/                    # Модульные и API-тесты бэкенда (pytest)
│   └── requirements.txt          # Python-зависимости
├── frontend/
│   ├── src/
│   │   ├── components/           # UI-компоненты, формы, публичные секции и элементы админки
│   │   ├── composables/          # useApi, useAuth, useLeads, useModal, usePagination, useToast
│   │   ├── config/               # Конфигурация из VITE_* переменных
│   │   ├── domain/               # Валидация форм и правила ролей/статусов на клиенте
│   │   ├── guards/               # authGuard и roleGuard для Vue Router
│   │   ├── services/             # Axios-клиент с auto-refresh и API-обёртки
│   │   ├── stores/               # Pinia (auth.store.js, ui.store.js)
│   │   └── views/                # Публичные страницы и разделы AgroPanel
│   ├── tests/                    # Модульные и компонентные тесты фронтенда (Vitest)
│   ├── package.json
│   ├── vite.config.js
│   └── vitest.config.js
├── .github/workflows/deploy.yml  # CI/CD: линтеры и тесты фронта/бэка, сборка Vite, деплой на VPS
├── docker-compose.yml            # PostgreSQL, Redis, MinIO (127.0.0.1:9002), App (127.0.0.1:8000)
├── Dockerfile                    # Multi-stage образ: Node 22 + Python 3.12
├── Dockerfile.minio              # Образ MinIO на Alpine
├── backup.sh                     # Скрипт резервного копирования БД/MinIO и очистки логов
├── pyproject.toml                # Конфигурация ruff и mypy
├── README.md                     # Документация на английском (основная)
├── README.ru.md                  # Документация на русском
├── requirements-dev.txt          # Dev-зависимости (pytest, aiosqlite, ruff, mypy, pre-commit)
└── .env.example                  # Шаблон переменных окружения бэкенда
```

---

## Сборка и запуск

### 1. Серверная часть (Docker Compose)

1. Клонируйте репозиторий и создайте `.env`:
   ```bash
   git clone https://github.com/Chabupelik/AgroMachines.git
   cd AgroMachines
   cp .env.example .env
   ```

2. Заполните `.env`:
   ```env
   POSTGRES_USER=agroprom_admin
   POSTGRES_PASSWORD=your_secure_postgres_password
   POSTGRES_DB=agroprom_db
   POSTGRES_HOST=db
   POSTGRES_PORT=5432

   REDIS_HOST=redis
   REDIS_PORT=6379

   SECRET_KEY=generate_a_64_character_hex_secret_key_here
   ALGORITHM=HS256
   ACCESS_TOKEN_EXPIRE_MINUTES=15
   REFRESH_TOKEN_EXPIRE_DAYS=7

   TG_BOT_TOKEN=your_telegram_bot_token_here
   TG_CHAT_ID=-1001234567890
   TG_WEBHOOK_SECRET=generate_a_random_webhook_secret_here

   TURNSTILE_SECRET_KEY=1x0000000000000000000000000000000AA

   MINIO_ENDPOINT=minio:9000
   MINIO_ACCESS_KEY=minio_admin
   MINIO_SECRET_KEY=your_secure_minio_password
   MINIO_BUCKET_NAME=agroprom-media

   CORS_ORIGINS=[]
   ```
   При необходимости отключить Swagger/ReDoc в продакшене добавьте `SHOW_DOCS=false` (по умолчанию в `app/core/config.py` включено). По умолчанию CORS отключён (`CORS_ORIGINS=[]` в `app/core/config.py` — этого достаточно, если фронт и API работают на одном домене за Nginx); если они разнесены по разным origin, задайте `CORS_ORIGINS=["https://example.com"]` в `.env`.

3. Запустите сервисы и примените миграции:
   ```bash
   docker compose up -d --build
   docker compose exec app alembic upgrade head
   ```
   * Контейнер `app` доступен на `127.0.0.1:8000` (эндпоинты проверки: `GET /health` и `GET /ready`), `minio` — на `127.0.0.1:9002`.
   * Перед ними рекомендуется поставить Nginx с TLS (`HTTPS`), который раздаёт `frontend/dist` и проксирует `/api/` на `127.0.0.1:8000`, `/media/` на `127.0.0.1:9002`.
   * Для работы кнопок в Telegram зарегистрируйте webhook `https://<your-domain>/api/v1/telegram/webhook` с параметром `secret_token`, совпадающим с `TG_WEBHOOK_SECRET`.

### 2. Создание первого суперадминистратора

Через API запрещено создавать пользователей с ролью `SUPERADMIN`, поэтому первую учётную запись нужно добавить напрямую в БД (дальнейшее управление персоналом и привязка `telegram_username` выполняются в `/admin/users`):

```bash
docker compose exec app python -c "
import asyncio
from app.core.security import hash_password
from app.db.database import AsyncSessionLocal
from app.models.user import RoleEnum, User

async def main():
    async with AsyncSessionLocal() as db:
        db.add(User(username='admin', password_hash=hash_password('change_me'), role=RoleEnum.SUPERADMIN))
        await db.commit()

asyncio.run(main())
"
```

### 3. Локальная разработка и сборка фронтенда

Для фронтенда требуется Node.js `^20.19.0` или `>=22.12.0` (`frontend/package.json`):

```bash
cd frontend
npm ci
npm run dev
```

* Переменные сборки и реквизиты компании задаются через `frontend/.env` (`VITE_API_URL`, `VITE_TURNSTILE_SITE_KEY`, `VITE_SITE_URL`, `VITE_SITE_NAME`, `VITE_COMPANY_*`, `VITE_SUPPORT_*`, `VITE_POLICY_UPDATED_AT`).
* В `frontend/.env` и dev-прокси `frontend/vite.config.js` по умолчанию указан домен `https://agromachines.chabupelik.su`; при развёртывании под другим доменом обновите переменные `VITE_*` в `frontend/.env` (а если фронт и API работают на разных origin, например при локальных запросах без Vite-прокси, задайте `CORS_ORIGINS` в `.env`, например `["http://localhost:5173"]`).
* Проверка и тестирование:
  * **Backend:**
    ```bash
    pip install -r backend/requirements.txt -r requirements-dev.txt
    ruff check .
    ruff format --check .
    PYTHONPATH=backend mypy backend/app --ignore-missing-imports
    python -m pytest -v
    ```
    Тесты бэкенда (`backend/tests/`) используют изолированную БД SQLite (`aiosqlite`), in-memory имитацию Redis и моки внешних сервисов (Turnstile, Telegram, MinIO), поэтому запускаются без поднятых контейнеров.
  * **Frontend:**
    ```bash
    cd frontend
    npm run lint:check
    npm test
    npm run build
    ```

### 4. Резервное копирование

Скрипт `backup.sh` (предназначен для периодического запуска, например через `cron`):

* сохраняет дамп PostgreSQL из контейнера `agromachines_db` (`pg_dump -U agroprom_admin -d agroprom_db`) в `backups/db_<date>.sql.gz`;
* архивирует Docker-том `minio_data` в `backups/media_<date>.tar.gz`;
* удаляет записи `audit_logs` старше 90 дней и локальные файлы в `backups/` старше 30 дней.

> Если `POSTGRES_USER` или `POSTGRES_DB` в `.env` изменены относительно значений по умолчанию, их нужно обновить и в `backup.sh`.

---

## Лицензия

Проект распространяется под лицензией **[MIT](LICENSE)**.

# AgroMachines

**English** | [Русский](README.ru.md)

A web catalog application for agricultural machinery with callback lead capture, Telegram notifications, and an administrative panel (`AgroPanel`) with role-based access control.

The public storefront is a Vue 3 SPA, while the backend is built with FastAPI using PostgreSQL, Redis, and S3-compatible MinIO storage for machinery photos.

---

## Architecture

The project consists of two main parts: **Frontend** (Vue 3 SPA) and **Backend** (Python / FastAPI), backed by PostgreSQL, Redis, and MinIO.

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
│  ┌────────────────────────────────┐ │   │   Bucket with WebP photos    │
│  │ API v1: auth, machines, leads, │ │   └──────────────▲───────────────┘
│  │ audit, telegram (/webhook)     │─┼──────────────────┘ (aioboto3 +
│  ├────────────────────────────────┤ │                      Pillow WebP)
│  │ BackgroundTasks                │─┼──► Telegram Bot API
│  └──────┬──────────────────┬──────┘ │
└─────────┼──────────────────┼────────┘
          │                  │
┌─────────▼────────┐ ┌───────▼───────────────────────────────────────────┐
│  PostgreSQL 16   │ │                     Redis 7                       │
│  users, machines │ │  Catalog cache, locks, JWT blacklist/revocation,  │
│  leads, audit    │ │  fixed-window rate-limit                          │
└──────────────────┘ └───────────────────────────────────────────────────┘
```

### Key Flows and Design

* **Ports and Static Serving:** In `docker-compose.yml`, the FastAPI application listens on `127.0.0.1:8000` and MinIO listens on `127.0.0.1:9002` (container port `9000`, web console disabled via `MINIO_BROWSER=off`). In production, a reverse proxy (e.g., Nginx with TLS) sits in front, serving built `frontend/dist` and proxying `/api/` to `:8000` and `/media/` to `:9002`. FastAPI also supports serving the SPA directly when `frontend/dist` exists at `/code/frontend/dist` inside the container or alongside `backend/` (note that in `docker-compose.yml`, `/code` is overlaid by the `./backend:/code` bind mount).
* **Catalog Caching:** Responses for `GET /api/v1/machines/` (`machines:list:{limit}:{offset}`) and `GET /api/v1/machines/{id}` (`machine:detail:{id}`) are cached in Redis for `3600s` with a distributed lock (`redis.lock`) to prevent cache stampedes on misses. The cache is invalidated whenever machinery entries are created, updated, or deleted.
* **Photo Processing:** When images are uploaded via the admin panel, Pillow converts them to WebP (`quality=80`) on a worker thread (`asyncio.to_thread`) and saves them to MinIO as `<uuid>.webp`. The bucket and public-read policy (`s3:GetObject`) are created automatically on the first upload. Unused objects are removed from MinIO when a card is edited or deleted.

---

## Catalog, Leads, and Telegram Bot

1. **Public Catalog:**
   * Home page (latest models, company info, callback request form), full paginated catalog `/machines`, model detail page `/machines/:id-:slug` with a photo gallery, JSONB specs, and availability status («В наличии» / «Под заказ»), plus `/policy` and `/terms` pages rendering local Markdown via `marked`.
2. **Lead Submission (`POST /api/v1/leads/`):**
   * Before saving, validates the Cloudflare Turnstile token (`https://challenges.cloudflare.com/turnstile/v0/siteverify`), escapes the client name via `html.escape`, and validates/normalizes the phone number to E.164 using `phonenumbers` (default region `RU`).
   * **Duplicate Protection:** A single phone number cannot have more than one active lead — enforced in the service layer and at the PostgreSQL level via the partial unique index `uniq_active_phone` on `leads(client_phone) WHERE status IN ('NEW', 'IN_PROGRESS')`.
   * After committing, `201 Created` is returned immediately while sending the manager chat notification runs in `BackgroundTasks`; the resulting `message_id` is stored in `leads.tg_message_id`.
3. **Telegram & Admin Panel Lead Handling:**
   * An inline **«Взять в работу»** button (`callback_data: take_lead_{id}`) is attached to the Telegram message.
   * Webhook `POST /api/v1/telegram/webhook` validates the `X-Telegram-Bot-Api-Secret-Token` header (`TG_WEBHOOK_SECRET`), acquires a Redis lock (`lock:lead:take:{id}`, `NX`, TTL `10s`), and looks up the staff member by `users.telegram_username` (bound by a superadmin in the panel).
   * Status is transitioned atomically via `UPDATE ... WHERE id = ... AND status = 'NEW'`, after which the original Telegram message is edited to show the manager's `@username` and remove the button (or display a rejection reason if Telegram is not linked to an account or the lead was already claimed).
   * Closing a lead (`IN_PROGRESS` -> `DONE`) is performed from the `/admin/leads` web UI (the leads table polls the API every `30s`); the bot updates the original chat message accordingly.

---

## Authentication, Roles, and API Protection

* **Tokens & Sessions:**
  * Login (`POST /api/v1/auth/login`) issues an `access_token` (15 min by default, stored in memory in Pinia) and a `refresh_token` (7 days by default, stored in an `HttpOnly; Secure; SameSite=Strict` cookie). Only `agro_username` is persisted in `localStorage` to display the username after reload.
  * `POST /api/v1/auth/refresh` performs token rotation: the consumed refresh token is placed into the Redis blacklist (`token_blacklist:{jti}`) for its remaining TTL and a new token pair is issued. The frontend Axios interceptor automatically refreshes `access_token` on `401` and queues concurrent requests.
  * On logout (`POST /api/v1/auth/logout`), password/role change, blocking, or deletion of a staff member, tokens are revoked via `token_blacklist:{jti}` and a `user_revoked:{user_id}` timestamp; active user profiles are cached in Redis for `120s` (`user_cache:{id}`).
  * Passwords are hashed using Argon2 (`argon2-cffi`).
* **Role-Based Access Control (RBAC):**
  * `SUPERADMIN` — full access: staff management (`/admin/users`), audit log viewing, machinery and lead management, and lead deletion. Creating or assigning the `SUPERADMIN` role via API is forbidden.
  * `ADMIN` — lead and machinery catalog management plus audit log viewing (cannot manage users or delete leads).
  * `EDITOR` — machinery cards management only (`/admin/machines`).
  * `MANAGER` — lead handling only (`/admin/leads`; only the assigned manager or a `SUPERADMIN` can move a lead to `DONE`).
* **Audit Log (`audit_logs`):** Records machinery creation/editing/deletion, lead creation and status transitions (including claiming from Telegram), and lead deletion; the panel supports filtering by event, object type, and actor.
* **Rate Limiting & Client IP:** `POST /api/v1/auth/login` and `POST /api/v1/leads/` are protected by a Redis fixed-window limiter (**5 requests per 60 seconds** per IP per route). Client IP is resolved via `CF-Connecting-IP` -> `X-Real-IP` -> `X-Forwarded-For` -> `request.client.host`.

---

## Technology Stack

| Component | Technologies |
|---|---|
| **Frontend** | Vue 3 (`3.5`), Vite 8, Pinia 3, Vue Router 5, Tailwind CSS 4, Axios, `marked` |
| **Backend** | Python 3.12, FastAPI (`0.110`), Uvicorn, SQLAlchemy 2.0 (`asyncpg`), Alembic, Pydantic v2 |
| **Database & Cache** | PostgreSQL 16 (`postgres:16-alpine`), Redis 7 (`redis:7-alpine`) |
| **Media Storage** | MinIO (`alpine` + `minio`/`mc`), `aioboto3`, Pillow (WebP conversion) |
| **Auth & Validation** | PyJWT (`HS256`), `argon2-cffi`, `phonenumbers`, Cloudflare Turnstile (`httpx`) |
| **Infrastructure & CI/CD** | Docker, Docker Compose, GitHub Actions (`oxlint`, `eslint`, `vitest`, `ruff`, `mypy`, `pytest`, build & SSH/SCP deploy) |

---

## Repository Structure

```text
.
├── backend/
│   ├── alembic/                  # DB migrations (async Alembic)
│   ├── app/
│   │   ├── api/v1/               # Routers: auth, machines, leads, audit, telegram
│   │   ├── core/                 # Settings (Pydantic Settings), JWT, and Argon2
│   │   ├── db/                   # Async SQLAlchemy engine and Redis client
│   │   ├── integrations/         # MinIO (S3 + WebP), Telegram Bot API, Turnstile
│   │   ├── models/               # ORM models: User, Machine, Lead, AuditLog
│   │   ├── repositories/         # PostgreSQL data access layer
│   │   ├── schemas/              # Pydantic request/response schemas
│   │   ├── services/             # Business logic (auth, machines, leads, audit)
│   │   ├── workers/              # Telegram background tasks (BackgroundTasks)
│   │   └── main.py               # FastAPI entrypoint, /health, /ready, SPA serving
│   ├── tests/                    # Backend unit and API tests (pytest)
│   └── requirements.txt          # Python dependencies
├── frontend/
│   ├── src/
│   │   ├── components/           # UI components, forms, public sections, and admin widgets
│   │   ├── composables/          # useApi, useAuth, useLeads, useModal, usePagination, useToast
│   │   ├── config/               # Configuration from VITE_* variables
│   │   ├── domain/               # Client-side form validation and role/status rules
│   │   ├── guards/               # authGuard and roleGuard for Vue Router
│   │   ├── services/             # Axios client with auto-refresh and API wrappers
│   │   ├── stores/               # Pinia stores (auth.store.js, ui.store.js)
│   │   └── views/                # Public pages and AgroPanel views
│   ├── tests/                    # Frontend unit and component tests (Vitest)
│   ├── package.json
│   ├── vite.config.js
│   └── vitest.config.js
├── .github/workflows/deploy.yml  # CI/CD: frontend/backend linters & tests, Vite build, VPS deploy
├── docker-compose.yml            # PostgreSQL, Redis, MinIO (127.0.0.1:9002), App (127.0.0.1:8000)
├── Dockerfile                    # Multi-stage image: Node 22 + Python 3.12
├── Dockerfile.minio              # MinIO image on Alpine
├── backup.sh                     # DB/MinIO backup and log cleanup script
├── pyproject.toml                # Ruff and Mypy configuration
├── README.md                     # English documentation (primary)
├── README.ru.md                  # Russian documentation
├── requirements-dev.txt          # Dev dependencies (pytest, aiosqlite, ruff, mypy, pre-commit)
└── .env.example                  # Backend environment variables template
```

---

## Build & Run

### 1. Server Setup (Docker Compose)

1. Clone the repository and create `.env`:
   ```bash
   git clone https://github.com/Chabupelik/AgroMachines.git
   cd AgroMachines
   cp .env.example .env
   ```

2. Fill in `.env`:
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
   To disable Swagger/ReDoc in production, add `SHOW_DOCS=false` (enabled by default in `app/core/config.py`). CORS is disabled by default (`CORS_ORIGINS=[]` in `app/core/config.py`, which is sufficient when the frontend and API share the same origin behind Nginx); if they are served from different origins, set `CORS_ORIGINS=["https://example.com"]` in `.env`.

3. Start the services and apply migrations:
   ```bash
   docker compose up -d --build
   docker compose exec app alembic upgrade head
   ```
   * The `app` container binds to `127.0.0.1:8000` (health probes: `GET /health` and `GET /ready`), and `minio` binds to `127.0.0.1:9002`.
   * Place Nginx with TLS (`HTTPS`) in front to serve `frontend/dist` and proxy `/api/` to `127.0.0.1:8000` and `/media/` to `127.0.0.1:9002`.
   * For Telegram inline buttons to work, register the webhook `https://<your-domain>/api/v1/telegram/webhook` with `secret_token` matching `TG_WEBHOOK_SECRET`.

### 2. Creating the First Superadmin

Creating `SUPERADMIN` users via API is forbidden, so add the initial account directly in the database (subsequent staff management and `telegram_username` binding are done in `/admin/users`):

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

### 3. Local Development and Frontend Build

The frontend requires Node.js `^20.19.0` or `>=22.12.0` (`frontend/package.json`):

```bash
cd frontend
npm ci
npm run dev
```

* Build variables and company details are configured in `frontend/.env` (`VITE_API_URL`, `VITE_TURNSTILE_SITE_KEY`, `VITE_SITE_URL`, `VITE_SITE_NAME`, `VITE_COMPANY_*`, `VITE_SUPPORT_*`, `VITE_POLICY_UPDATED_AT`).
* `frontend/.env` and the dev proxy in `frontend/vite.config.js` default to `https://agromachines.chabupelik.su`; when deploying under a different domain, update `VITE_*` in `frontend/.env` (and set `CORS_ORIGINS` in `.env` if the frontend and API use different origins, e.g. `["http://localhost:5173"]` for local requests without the Vite proxy).
* Checks & testing:
  * **Backend:**
    ```bash
    pip install -r backend/requirements.txt -r requirements-dev.txt
    ruff check .
    ruff format --check .
    PYTHONPATH=backend mypy backend/app --ignore-missing-imports
    python -m pytest -v
    ```
    Backend tests (`backend/tests/`) use an isolated SQLite database (`aiosqlite`), an in-memory Redis mock, and mocks for external services (Turnstile, Telegram, MinIO), so they run without running containers.
  * **Frontend:**
    ```bash
    cd frontend
    npm run lint:check
    npm test
    npm run build
    ```

### 4. Backups

The `backup.sh` script (intended for scheduled execution via `cron`):

* dumps PostgreSQL from the `agromachines_db` container (`pg_dump -U agroprom_admin -d agroprom_db`) into `backups/db_<date>.sql.gz`;
* archives the `minio_data` Docker volume into `backups/media_<date>.tar.gz`;
* deletes `audit_logs` records older than 90 days and local files in `backups/` older than 30 days.

> If `POSTGRES_USER` or `POSTGRES_DB` in `.env` differ from the defaults, update them in `backup.sh` as well.

---

## License

This project is licensed under the **[MIT](LICENSE)** License.

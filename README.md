# Saree3 POS (سريع)

[![CI](https://github.com/Mhmdsalha/saree3-pos-project/actions/workflows/ci.yml/badge.svg)](https://github.com/Mhmdsalha/saree3-pos-project/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Mhmdsalha/saree3-pos-project)](https://github.com/Mhmdsalha/saree3-pos-project/releases/latest)

**An offline-first, Arabic point-of-sale system for supermarkets, with AI built on the store's own data.**

Saree3 runs on the store's own Windows PC: checkout, inventory, purchasing, returns, customer credit and reports keep working
without internet, and any phone on the store Wi-Fi becomes a barcode scanner. Three AI features sit on top of that data:

- **Ask your data:** questions in Arabic, formal or spoken, answered from the store's own records.
- **Purchase forecasting:** what will run out before the next delivery, and how much to order from each supplier.
- **Anomaly review:** unusual returns, cancellations, discounts and stock losses, flagged for the manager.

[**Download for Windows**](https://github.com/Mhmdsalha/saree3-pos-project/releases/latest/download/saree3-pos-windows-setup.exe)
· [Website](https://saree3pos.vercel.app) · [Roadmap and measurements (Arabic)](docs/ROADMAP.md)

![Reports dashboard](docs/screenshots/01-reports-overview.webp)

## Features

| Area | What it does |
|---|---|
| **Checkout** | Barcode or search, weighed items, held invoices, sales on credit, cashier discount limits, and offline invoices that sync when the server is back |
| **Phone as scanner** | Paired with a one-time QR code; the phone's token can only look up products |
| **Inventory** | Every change goes through a balanced stock ledger; batches, expiry dates, approved stock counts |
| **Purchasing** | Drafts are edited and then confirmed; stock only moves on confirmation |
| **Purchase forecast** | Daily demand per product, reorder point, and a suggested order per supplier, saved as a draft for review |
| **Anomaly review** | Unusual returns, cancellations, discounts and stock-count gaps per user, with the movements behind each alert |
| **Ask your data** | Arabic questions about sales, stock and debts, answered with a sentence and a table |
| **Returns and cancellations** | Refunds at the discount actually given; cancelling an invoice restores stock |
| **Reports** | KPIs, cashier performance, categories, payment methods, peak hours, expiry, attendance, CSV export |
| **Telegram** (optional) | Alerts for the manager and invoices sent to customers |
| **Security** | Sessions revoked on logout or password change, role-based access, audit log, login rate limiting |

## AI features

### Ask your data

The manager types a question such as *"قديش بعنا مبارح؟"* ("how much did we sell yesterday?") and gets a sentence and a table.

![Ask your data](docs/screenshots/04-ask-your-data.webp)

- **Text-to-SQL, treated as hostile.** The model returns strict JSON: a SQLite query and an answer template with `{column}`
  placeholders. The query runs locally against a read-only file, through an authorizer that only allows the documented
  [AI views](backend/ai/semantic/schema_doc.md) (no passwords, tokens or phone numbers), with time, memory and row limits.
- **Store figures never leave the machine.** Only the question, the view descriptions and today's date are sent; the answer
  template is filled in locally.
- **Spoken Arabic.** Dialect words (شو، قديش، كام، مبارح، هالشهر، انباع…) are read by meaning, and Arabic spelling variants are
  normalised on both sides of every comparison (`قهوه` = `قهوة`).
- **Mistakes caught in code.** Week and month boundaries are computed in Python and passed as parameters. Queries that run but
  would mislead (counting product rows as invoices, a name filter that matches nothing) are sent back to the model to fix,
  at most twice.
- **Ten ready questions** work offline without any key.
- **Measured:** 50 of 59 unseen questions answered correctly on a generated store. The model refused every attempt to modify
  data or read passwords.

### Purchase forecast

![Purchase forecast](docs/screenshots/05-purchase-forecast.webp)

- **Forecast** = each product's recent sales level × its day-of-week pattern. Slow sellers borrow their category's pattern.
- **Stock-out days are not zero demand**, and neither are days the store sold nothing at all.
- **Safety stock** is calibrated on the store's own past forecast errors to cover 95% of cases (93.5–96.6% when tested on
  periods the model had not seen).
- **Accuracy is measured every run:** the last two weeks are re-forecast blind and compared with a 28-day same-weekday
  average. If the model does not beat it, the average is used, and the number is shown on the page.
- Products with fewer than 14 days of sales show "not enough data" instead of a misleading number.

### Anomaly review

![Anomaly review](docs/screenshots/06-anomaly-review.webp)

- Each completed day is compared with what is normal for this store and this user: returns, cancellations and discounts
  per user, cash refunds by the same cashier within 30 minutes of the sale, large stock-count gaps, below-usual prices
  that later return to normal.
- The manager reviews the movements behind each alert and labels it. Alerts labelled normal feed back into the baseline;
  confirmed problems are kept out of it.
- **Measured:** 26 of 28 planted anomalies detected on four generated stores the rules were not tuned on, with 3 false
  alerts in 60 weeks. Runs offline; optional Telegram summary.

## Reports

![Charts](docs/screenshots/02-reports-charts.webp)
![Peak hours and stock alerts](docs/screenshots/03-hourly-activity-and-stock-alerts.webp)

## Architecture

```
backend/     FastAPI + SQLAlchemy (async) + SQLite (WAL)
  routers/       API endpoints
  services/      business logic, forecasting, anomaly rules, AI assistant
  alembic/       schema migrations (the only source of the schema)
  ai/semantic/   documented read-only views for the AI
  scripts/       demo data generator, assistant evaluation, license tools
  tests/         266 pytest tests
frontend/    React 19 + TypeScript + Vite + Tailwind + TanStack Query + Recharts (desktop and mobile UIs)
launcher/    Windows app (Tauri 2) that runs the bundled server (PyInstaller) and opens the UI
relay/       Cloudflare Worker that lets downloaded copies ask typed questions without an API key
docs/        roadmap, measurements and design decisions (Arabic)
```

- **Offline first.** The server runs on the store PC over HTTPS with a local certificate (phone cameras require HTTPS).
  Phones and other tills connect over the local network.
- **One source of truth for the schema.** Alembic upgrades the database at startup after taking a backup, and restores it
  if the upgrade fails.
- **Stock is never written directly.** Every change is a row in `stock_movements`; `GET /inventory/ledger-check` verifies
  the balance.
- **Business date vs. UTC.** Reports use the store's local business day (with daylight saving); timestamps are stored in UTC.
- **Free services only.** The AI uses Groq (or Gemini) free tiers. Installers carry no keys: downloaded copies go through a
  small [relay](relay/README.md) that holds the key and enforces per-device, per-IP and global daily limits.

## Getting started

Requirements: Windows, Python 3.12+, Node.js 22.

**1. Backend**

```powershell
cd backend
python -m venv venv
venv\Scripts\activate
pip install -r requirements-dev.txt
copy .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # put the output in SECRET_KEY in .env
python seed.py
uvicorn main:app --reload
```

`seed.py` creates the `admin` user and prints its random password **once**. Set `ADMIN_PASSWORD` first to choose it yourself.

Optional: for typed questions in *Ask your data*, put a free key in `GROQ_API_KEY`
([Groq](https://console.groq.com/keys)) or `GEMINI_API_KEY` ([Gemini](https://aistudio.google.com/apikey)) in `.env`.
Never commit a key; this repository is public.

**2. Frontend**

```powershell
cd frontend
npm ci
npm run build
```

Open `http://localhost:8000/frontend-react/` and enter `http://localhost:8000` as the server address. Interactive API docs
are at `http://localhost:8000/docs`. For live reload, run `npm run dev` and open `http://localhost:3001/frontend-react/`.

**3. Demo store** (leaves your database alone)

```powershell
cd backend
python scripts/generate_demo_data.py      # creates demo.db: 300 products, 120 days of sales, planted anomalies
$env:DATABASE_URL="sqlite:///./demo.db"; uvicorn main:app
```

Login details are written to `demo.db.credentials.txt`.

## Building the Windows installer

Needs [Rust](https://rustup.rs) and the virtual environment at exactly `backend\venv` with PyInstaller:

```powershell
backend\venv\Scripts\pip install pyinstaller
cd frontend; npm ci; npm run build
cd ..\launcher; npm ci; npm run tauri build
```

The build bundles only non-secret settings (such as `AI_RELAY_URL`). On a given machine, keys can be placed in
`%LOCALAPPDATA%\com.flowpos.launcher\config\flowpos.env`. To pair a phone the first time, open `/install-ca` in the phone's
browser to trust the local certificate, then scan the QR code from the checkout screen. License tools are described in
[`backend/scripts/README-license-admin.md`](backend/scripts/README-license-admin.md).

## Roles

| Role | Access |
|---|---|
| `admin` | Everything, including users, the audit log, anomaly review and *Ask your data* |
| `supervisor` | Products, stock, purchasing, reports, invoice cancellation, discounts and returns above the cashier's limits |
| `cashier` | Sales and returns within the allowed limits |

Limits are set in [`backend/.env.example`](backend/.env.example): `CASHIER_MAX_DISCOUNT_PERCENT`, `RETURN_WINDOW_DAYS`
and `RETURN_SUPERVISOR_THRESHOLD`.

## Testing

```powershell
cd backend
ruff check .
alembic check
pytest -q

cd ..\frontend
npm run build

cd ..\relay
npm test
```

The same checks run on every pull request. Backend tests run on Windows because license protection uses the registry.
To re-measure the assistant on 61 questions with reference answers:
`python scripts/evaluate_assistant.py --db demo.db` (uses about 70 requests of the free daily quota).

## Status

All six roadmap phases are done: foundations, safe operations, AI-ready data, stock forecasting, anomaly detection and
*Ask your data*. Version 1.0.0 is released. Not yet tested: a clean-machine install, a real Telegram bot, and Gemini with
a real key. PostgreSQL is not supported (the AI views use SQLite functions). Details in [`docs/ROADMAP.md`](docs/ROADMAP.md).

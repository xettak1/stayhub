# StayHub — Hotel Management System

A full-stack hotel management platform that lets guests discover and book rooms online and lets hotel staff (admin, manager, receptionist, accountant, housekeeping) run day-to-day operations from role-based dashboards.

- **Backend & Web UI:** Django 6 + Django REST Framework (server-rendered templates, Material Design 3)
- **Mobile App:** React Native / Expo (guest booking on the go)
- **Payments:** Paystack (server-side checkout, signed webhook, partial payments)
- **Auth:** Role-based accounts, 2FA (email/SMS), Google OAuth, password reset

---

## Table of Contents

- [Features](#features)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [Configuration (Environment Variables)](#configuration-environment-variables)
- [Seed Data](#seed-data)
- [Staff Roles](#staff-roles)
- [Booking Engine](#booking-engine)
- [Web Pages & Flow](#web-pages--flow)
- [REST API](#rest-api)
- [Payments (Paystack)](#payments-paystack)
- [Mobile App](#mobile-app)
- [Running Tests](#running-tests)
- [Deployment Notes](#deployment-notes)
- [Documentation](#documentation)

---

## Features

### Guest (Public Web)
- Splash → landing → sign-in / account creation
- Browse hotels with **category filters** (Resort, Hotel, Cabin, Villa, Apartment, Homestay, Guest House) and search
- Hotel details pages with ratings, pricing, and category badges
- **4-step booking flow** (dates → room → guest details → confirm) with auto-generated invoice
- **Paystack** payment (card, or mobile money for walk-ins) during the booking flow, with a live reservation-confirmation screen
- **My Bookings** tab (`/bookings/`) listing the signed-in guest's reservations, each linking to a full **reservation detail** page
- Reservation status polling and guest profile management
- **During the stay** (`/stay/`, and the top of `/home/` once checked in): the guest's room (photo, type, rate, nights left), **room service** charged to the bill, **report a problem** (complaints with the hotel's replies), **leave early** with a live preview of the bill change, and the itemised bill
- **Receipts and bills:** every payment and refund has a printable receipt (`/receipts/<id>/`), and every booking has an itemised bill (`/invoices/<id>/`), with "Print / Save as PDF"
- Google OAuth sign-in, password reset, 2FA verification

### Staff (one dashboard per role)
Each role gets its own dashboard with only the work that role does (see [Staff Roles](#staff-roles)):
- **Admin** (`/admin-dashboard/`): every hotel side by side (occupancy, revenue this month, money owed, open repairs), staff by role, staff missing a hotel, stale unpaid holds, alerts; plus Django admin (`/admin/`) with full superuser rights.
- **Manager** (`/manager/`): their hotel's occupancy, room board, today's arrivals/departures, revenue today/this month, money owed, the next 7 days, team by role, repairs waiting for sign-off, guest ratings and recent feedback.
- **Receptionist** (`/receptionist/`): arrivals (with rooms ready to assign), in-house guests, departures and overdue check-outs, one-click check-in / check-out / cancel, room board, upcoming stays, bookings awaiting payment, plus the **walk-in booking** page (`/staff/walkin/`) with **mobile-money-only** Paystack payment.
- **Accountant** (`/accountant/`): this month's revenue, expenses and net income, a 6-month revenue/expense/profit chart, collected today / this month, money owed, open invoices with **Record payment**, **refunds owed** with **Record refund**, latest payments with receipts, takings by method and expenses by category (charts), CSV export. Plus:
  - **Income statement** (`/accountant/income-statement/`): an accrual-basis profit and loss for any period (revenue by stream, cost of sales, gross profit, operating expenses with utilities, net income), a cash summary, balances (VAT owed, receivables, deposits, refunds owed), a 12-month chart, print and CSV.
  - **Expenses** (`/accountant/expenses/`): record, edit and remove bills such as electricity, water, generator fuel, internet, salaries, supplies, repairs, marketing and bank fees, filtered by period and category.
- **Guest requests** (`/staff/guest-requests/`, receptionist and manager): complaints (acknowledge, reply, send to maintenance, resolve), room-service orders (start, delivered, cancel with credit) and early-departure requests (approve with or without the fee, or decline with a note). The front desk and manager dashboards flag anything waiting.
- **Move a guest to another room** (reservation page, receptionist and manager): before arrival or mid-stay, with the bill adjusted by the rules below.
- **Housekeeping** (`/housekeeping/`): rooms to clean (rooms with a guest arriving today first), rooms to inspect, today's turnovers, repairs (start / mark fixed) and a **Report an issue** form.
- Shared: staff reservations list (`/staff/reservations/`) and reservation detail for roles that view bookings, staff profile with picture upload and password change. The sidebar and mobile nav show only the links a role may use.

### Platform
- **Branch scoping:** every non-admin staff member belongs to one hotel and only sees that hotel's data; admins see every hotel
- **Notifications** model for system events (bookings, payments, logins, …)
- Health-check endpoint for the database
- Mobile API endpoints for check-in/check-out and housekeeping updates

---

## Tech Stack

| Layer | Technology |
|-------|------------|
| Backend | Python 3.12+, Django 6.0.6, Django REST Framework 3.17 |
| Auth | SimpleJWT (API), Django sessions (web), custom 2FA |
| Database | SQLite (default) / PostgreSQL via `DATABASE_URL` (e.g. Supabase) or `DB_*` |
| Media storage | Local disk (default) / Amazon S3 or Supabase Storage via django-storages |
| Hosting | Vercel (`vercel.json`, WhiteNoise for static files) |
| API tooling | django-filter, drf-spectacular (OpenAPI), django-cors-headers |
| Payments | Paystack (requests-based) |
| Email/SMS | Brevo (custom Django email backend + transactional SMS) |
| Web frontend | Django templates, custom CSS design system, vanilla JS |
| Mobile | React Native 0.73, Expo 50, React Navigation |

---

## Project Structure

```
project/
├── apps/                        # Django apps (one per domain)
│   ├── accounts/                # Custom user model (Staff), roles, profile pictures
│   ├── billing/                 # Invoices, Payments, Paystack checkout/webhook
│   ├── common/                  # roles.py (role → duties), HasDuty permission, branch scoping mixin
│   ├── feedback/                # Guest reviews (1–5 stars, one per stay)
│   ├── guests/                  # Walk-in guest records
│   ├── hotels/                  # Hotel properties (categories) + departments
│   ├── mobile/                  # API endpoints for the React Native app
│   ├── notifications/           # System notifications
│   ├── reservations/            # Reservations + RoomReservation; booking/ = the booking engine
│   ├── rooms/                   # RoomType, Room, Maintenance
│   └── services/                # Service catalogue + service requests
├── config/                      # Django project settings, URL routing, WSGI/ASGI
├── frontend/
│   ├── templates/frontend/      # All web pages (guest + staff)
│   ├── static/frontend/         # CSS design system, JS, fonts
│   ├── views.py                 # Web pages + booking/auth API handlers
│   ├── dashboards.py            # Data for each role's dashboard
│   └── email_backend.py         # Brevo transactional email backend
├── mobile-app/                  # React Native / Expo guest app
│   └── src/screens/             # Login, Home, Search, Bookings, Profile
├── manage.py
└── requirements.txt
```

---

## Prerequisites

- Python **3.12+**
- pip / virtualenv (or uv / poetry)
- Node.js + npm (only for the mobile app)
- Optional: Expo Go app or Android/iOS emulator for the mobile app

---

## Quick Start

### 1. Clone & set up the environment

```bash
git clone https://github.com/Lawrinda-git/hotel-management-system.git
cd project

# Create and activate a virtual environment
python -m venv venv
source venv/bin/activate        # Windows (Git Bash): source venv/Scripts/activate

# Install dependencies
pip install -r requirements.txt
```

### 2. Configure environment variables

Copy the values below into a `.env` file in the project root (see [Configuration](#configuration-environment-variables)). Nothing is required to get a basic local run going — sensible defaults are in place.

### 3. Migrate & seed

```bash
python manage.py migrate

# Optional: full demo dataset — 3 hotels, 18 staff, 15 guests, 42 rooms,
# 20 reservations, invoices, payments, services, feedback, maintenance, notifications
# (merge-safe: re-running updates existing rows and never deletes other data)
python manage.py seed_full_demo

# Legacy smaller seeds (optional, superseded by seed_full_demo)
# python manage.py seed_demo_data
# python manage.py seed_operations_data
# python manage.py create_sample_accounts
```

### 4. Create an admin (if you didn't use the sample accounts)

Either run `python manage.py createsuperuser` (a superuser is automatically given the `admin` role), or visit `http://localhost:8000/admin-signup/` while no staff account exists — the **first account is automatically an admin**. If you already ran `create_sample_accounts`, sign in with `admin@stayhub.com` instead.

### 5. Run the server

```bash
python manage.py runserver
```

Open **http://localhost:8000/** — you'll be redirected through the splash → landing flow.

#### Sample staff accounts (`create_sample_accounts`)

Each hotel gets one account per role. Emails are `<role><hotel>@stayhub.com`, signed in at `/staff-login/`.

| Role | Email pattern | Password |
|------|---------------|----------|
| Admin (all hotels) | `admin@stayhub.com` | `admin123456` |
| Manager | `manager<hotel>@stayhub.com` | `manager123` |
| Receptionist | `receptionist<hotel>@stayhub.com` | `reception123` |
| Accountant | `accountant<hotel>@stayhub.com` | `accountant123` |
| Housekeeping | `housekeeping<hotel>@stayhub.com` | `housekeeping123` |
| Labourer | `labourer<hotel>@stayhub.com` | `labourer123` |

`<hotel>` is one of: `lapalm` (La Palm Royal Beach), `kempinski` (Kempinski Gold Coast City), `senchi` (Royal Senchi), `busua` (Busua Beach), `movenpick` (Mövenpick Ambassador), `capecoast` (Cape Coast Castle Hotel). Example: `receptionistkempinski@stayhub.com` / `reception123`.

> Change these passwords before any non-local deployment.

Room photos: `python manage.py assign_room_images` gives every room a sample photo that suits its room type (add `--overwrite` to redo rooms that already have one).

---

## Configuration (Environment Variables)

All settings are read from environment variables via `python-decouple` (put them in a `.env` file in the project root, which is git-ignored).

| Variable | Default | Purpose |
|----------|---------|---------|
| `SECRET_KEY` / `DEBUG` / `ALLOWED_HOSTS` / `BASE_URL` | dev defaults | Set a real key, `DEBUG=False` and your domain in production |
| `DATABASE_URL` | — | Full Postgres URL (e.g. Supabase); takes priority over `DB_*`. SSL is required automatically |
| `DB_ENGINE` | `sqlite` | `postgres` (or `postgresql`) switches to PostgreSQL using the `DB_*` variables |
| `DB_NAME` / `DB_USER` / `DB_PASSWORD` / `DB_HOST` / `DB_PORT` / `DB_SSLMODE` | — | PostgreSQL connection (used when `DB_ENGINE=postgres` and no `DATABASE_URL`) |
| `AWS_STORAGE_BUCKET_NAME` | — | Turns on S3 media storage when set |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / `AWS_S3_REGION_NAME` | — | S3 credentials and bucket region |
| `AWS_S3_ENDPOINT_URL` / `AWS_S3_CUSTOM_DOMAIN` / `AWS_LOCATION` / `AWS_QUERYSTRING_AUTH` | — | Optional: S3-compatible endpoint (Supabase Storage), CDN domain, key prefix, signed URLs |
| `BOOKING_HOLD_MINUTES` | `30` | How long an unpaid online booking holds its room |
| `EARLY_DEPARTURE_FEE_NIGHTS` | `1` | Early-departure fee in nights at the room rate (0 turns it off) |
| `PAYSTACK_WEBHOOK_URL` | — | Public webhook URL to register with Paystack |
| `PAYSTACK_PUBLIC_KEY` | `` | Paystack public key (configured; checkout is server-side redirect) |
| `PAYSTACK_SECRET_KEY` | `` | Paystack secret key (checkout init, webhook verification) |
| `PAYSTACK_RETURN_URL` | `http://localhost:8000/booking/` | Where Paystack sends the guest after payment |
| `BREVO_API_KEY` | `` | Brevo API key (transactional SMS + optional email) |
| `BREVO_SMS_SENDER` | `StayHub` | SMS sender name |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | `` | Google OAuth web-client credentials |
| `GOOGLE_OAUTH_REDIRECT_URI` | `http://localhost:8000/api/auth/google/callback/` | Must match Google Cloud exactly |
| `GOOGLE_OAUTH_REDIRECT_URIS` | same as above | Comma-separated list (multi-host support) |
| `ADMIN_SIGNUP_KEY` | `` | Required key to create additional admins (first admin is always allowed) |
| `EMAIL_BACKEND` | `console` (prints to terminal) | Set to `django.core.mail.backends.smtp.EmailBackend` to send real mail |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_USE_TLS` | — | SMTP server settings |
| `DEFAULT_FROM_EMAIL` | `StayHub <no-reply@stayhub.local>` | From address for emails |
| `CSRF_TRUSTED_ORIGINS` | `http://localhost:8000,https://*.devtunnels.ms` | Comma-separated trusted origins |

> ⚠️ **Never commit real keys.** A full integration walkthrough (Brevo, Google OAuth, Paystack) is in [`AUTH_AND_PAYMENTS_SETUP.md`](AUTH_AND_PAYMENTS_SETUP.md).

---

## Seed Data

| Command | What it creates |
|---------|-----------------|
| `python manage.py seed_full_demo` | **Full dataset (recommended):** 3 real Ghanaian hotels (Kempinski, Labadi Beach, Elmina Beach), 5 departments each, 18 staff across all roles & hotels, 15 guests, 11 room types, 42 rooms (mix of occupied/reserved/maintenance), 20 reservations (checked-in/confirmed/pending/checked-out/cancelled), room-reservations, 18 invoices, 11 payments (Cash/Card/Mobile Money/Paystack), 20 services, 16 service requests, feedback, 11 maintenance tasks, 15 notifications |
| `python manage.py seed_demo_data` | Legacy: 6 hotels, 3 departments per hotel, 8 room types, ~45 rooms |
| `python manage.py seed_operations_data` | Legacy: today's check-in / check-out / upcoming reservations, invoices, maintenance (run `seed_demo_data` first) |
| `python manage.py create_sample_accounts` | Legacy: one staff account per role (admin, manager, receptionist, accountant, housekeeping) |
| `python manage.py seed_stay_demo [--checkin-demo-guest]` | A room-service menu for every hotel, six months of running costs per hotel (electricity, water, wages, …) for the finance charts, and optionally checks the demo guest into a room for 3 nights |

All commands are merge-safe (`update_or_create` / `get_or_create`) and safe to re-run. Staff passwords set by the seeds: `admin123456` (admin), `manager123`, `reception123`, `accountant123`, `housekeeping123`.

---

## Staff Roles

| Role | Access |
|------|--------|
| `admin` | Everything: all dashboards, admin management, all branches |
| `manager` | Same as admin; branch-scoped only if assigned to a hotel (with a `?scope=all` toggle to see all) |
| `receptionist` | Receptionist dashboard, bookings; only their own hotel's data |
| `accountant` | Accountant dashboard (invoices/payments); only their own hotel's data |
| `housekeeping` | Housekeeping dashboard (rooms, maintenance); only their own hotel's data |
| `guest` | Public guest pages; cannot access staff pages |

Each role does its own work, nothing more and nothing less. Roles map to **duties** in `apps/common/roles.py`, and every web page, staff action and API viewset checks a duty, never a role name:

| Duty | Admin | Manager | Receptionist | Accountant | Housekeeping |
|------|:-:|:-:|:-:|:-:|:-:|
| Manage hotels (all branches) | ✓ | | | | |
| Oversee the hotel (dashboard, sign off repairs, feedback) | ✓ | ✓ | | | |
| Manage rooms, room types, services | ✓ | ✓ | | | |
| Manage staff (own hotel for managers; no admins) | ✓ | ✓ | | | |
| View reservations | ✓ | ✓ | ✓ | ✓ | |
| View guests | ✓ | ✓ | ✓ | | |
| Front desk (book walk-ins, assign rooms, check in/out, cancel) | ✓ | | ✓ | | |
| View finance | ✓ | ✓ | | ✓ | |
| Billing (record payments) | ✓ | | | ✓ | |
| Export reports | ✓ | ✓ | | ✓ | |
| View rooms | ✓ | ✓ | ✓ | | ✓ |
| Update cleaning status | ✓ | | | | ✓ |
| Maintenance (report, start, mark fixed) | ✓ | ✓ | | | ✓ |
| Move guests between rooms | ✓ | ✓ | ✓ | | |
| Guest care (complaints, room service, early departures) | ✓ | ✓ | ✓ | | |
| Expenses (record electricity, wages, …) | ✓ | | | ✓ | |

Rules that go with it:
- **Admin = superuser.** The `admin` role and Django's `is_superuser`/`is_staff` flags are kept in step automatically, so admins have full rights in Django admin (`/admin/`). Removing the admin role removes superuser rights.
- **Every non-admin staff member must have a hotel.** Creating or editing a manager, receptionist, accountant or housekeeper without one is rejected, both in the web UI and the API.
- **No privilege escalation through the API:** `is_staff`/`is_superuser` are read-only, managers cannot create or edit admins, change their own role, or move staff to another hotel.
- **Branch scoping:** `BranchScopedQuerysetMixin` (`apps/common/mixins.py`) limits every API viewset to the user's hotel; the web dashboards do the same in `frontend/dashboards.py`. Staff without a hotel see nothing.
- Staff who open a page outside their duties get `access_denied.html` (HTTP 403).

---

## Booking Engine

All booking rules live in one package, `apps/reservations/booking/`, used by the web pages, the REST API, the mobile API, Django admin and the management commands:

| Module | Responsibility |
|--------|----------------|
| `dates.py` | `Stay` — parses and validates check-in/check-out (no past dates, at least one night) |
| `availability.py` | Which rooms are free for a stay; unpaid online bookings hold a room for `BOOKING_HOLD_MINUTES` |
| `pricing.py` | `nightly rate × nights + ₵45 service fee + 12% tax` |
| `guests.py` | Guest details and Ghana Card validation; finds or creates the guest record |
| `place.py` | `place_booking()` — locks the room, creates the reservation and invoice (re-uses the guest's own pending booking for the same room and dates) |
| `payments.py` | Applies a payment once per reference (webhook and verify can't double-count), records desk payments, alerts managers |
| `lifecycle.py` | Assign room, check in, check out (blocked while money is owed), cancel / no-show, release expired holds |
| `changes.py` | Move a guest to another room; leave early (quote, request, approve, decline, withdraw) |

Any rule violation raises `BookingError`, which the views turn into a clear message and HTTP status (usually 409).

### Bills, stay changes and accounting

- **Itemised bills** (`apps/billing/ledger.py`): every invoice is a list of lines (room nights, booking fee, VAT, room service, early-departure fee, room change, adjustments). The total is always the sum of the lines. Nothing is deleted; credits are negative lines. Refunds are negative payments, so balances add up on their own.
- **Moving rooms:** if the *hotel* moves the guest (fault, repairs, overbooking), the guest never pays more, and a cheaper room is credited. If the *guest* asks to move, the rate difference is charged or credited for the nights still to come, plus VAT. Mid-stay, the new room must be clean or inspected and empty. The old room goes back to housekeeping as dirty.
- **Leaving early** (standard hotel practice): the guest asks from their stay page and the front desk decides. On approval, the unused nights come off the bill and an early-departure fee of `EARLY_DEPARTURE_FEE_NIGHTS` night(s) (default 1) at the room rate plus VAT is charged, never more than the nights given back. The desk can waive the fee (emergencies, the hotel's fault). Any overpayment appears under "Refunds owed" for accounts.
- **Room service** is charged to the room (plus VAT) when ordered and settled at check-out. Check-out stays blocked while anything is owed. A cancelled order is credited back.
- **Complaints:** a checked-in guest reports a problem (category, details, urgent or not). The front desk and the manager are notified at once. Staff acknowledge it, reply (the guest sees replies on their stay page), can send it to maintenance (which opens a repair task for that room), and resolve it with a final reply.
- **Income statement** (`apps/billing/reports.py`), accrual basis: a room night is revenue on the night it is stayed, and future nights are deposits. Only confirmed, in-house, checked-out and no-show stays count. VAT is a liability, not income. Expenses fall in the period of their bill date. Food and laundry supplies are cost of sales; everything else is operating expense. Revenue − cost of sales = gross profit; − operating expenses = net income.

---

## Web Pages & Flow

The complete page map, navigation flow, and guard rules live in **[`PAGE_FLOW.md`](PAGE_FLOW.md)**. Quick overview:

- **Guest:** `/` (splash) → `/landing/` → `/signin/` or `/create-account/` → `/home/` → `/explore/?category=…&q=…` → `/hotel-details/?hotel=…` → `/booking/` → `/reservation-confirmed/`
- **Staff:** `/staff-login/` → the role's own dashboard (`/admin-dashboard/`, `/manager/`, `/receptionist/`, `/accountant/`, `/housekeeping/`) + `/admin-management/` (admins and managers) + `/staff-profile/`
- **Auth extras:** `/verification-method/` + `/verification/` (2FA), `/password-reset/`, Google OAuth via the sign-in pages
- Unauthorized staff roles get `access_denied.html`; guests who log in as staff are redirected to their dashboard and vice versa.

---

## REST API

Base paths are mounted in `config/urls.py` under `/api/…`. Most resources are full CRUD `ModelViewSet`s with django-filter support.

| Resource | Path | Notes |
|----------|------|-------|
| Token | `POST /api/token/`, `POST /api/token/refresh/` | SimpleJWT |
| Staff | `/api/accounts/staff/` | Role/hotel/department filters |
| Hotels | `/api/hotels/hotels/`, `/api/hotels/departments/` | |
| Rooms | `/api/rooms/rooms/`, `/api/rooms/room-types/`, `/api/rooms/maintenance/` | |
| Guests | `/api/guests/guests/` | Scoped via reservations for branch staff |
| Reservations | `/api/reservations/reservations/`, `/api/reservations/room-reservations/` | |
| Services | `/api/services/services/`, `/api/services/service-requests/` | |
| Billing | `/api/billing/invoices/`, `/api/billing/payments/` | |
| Feedback | `/api/feedback/feedback/` | |
| Mobile | `/api/mobile/rooms/`, `/api/mobile/checkin/`, `/api/mobile/checkout/`, `/api/mobile/housekeeping/update/` | For the RN app |
| Web helpers | `POST /api/auth/login/`, `POST /api/auth/register/`, `POST /api/auth/two-factor/verify/`, `GET /api/auth/google/`, `GET /api/auth/google/callback/`, `GET /api/booking/options/` (supports `?hotel=` scoping for walk-ins), `POST /api/booking/create/`, `GET /api/reservations/<id>/status/`, `GET /api/health/database/` | Session-based (web) |

API docs: `drf-spectacular` is configured as the DRF default schema class. The OpenAPI schema is live at **`/api/schema/`** and Swagger UI at **`/api/schema/swagger-ui/`**.

---

## Payments (Paystack)

1. **Checkout init** — `POST /api/billing/paystack/checkout/` with `{"invoice_id": …}` returns an `authorization_url`. Walk-in bookings pass `payment_method: "mobile_money"` (plus `mobile_money_phone` / `mobile_money_provider` / `callback_url_name`) to restrict the charge to **Ghana mobile money**.
2. **Webhook** — Paystack sends `charge.success` events to `/api/billing/paystack/webhook/`. The endpoint verifies the `x-paystack-signature` (HMAC-SHA512) before recording the payment and updating the invoice status (paid/partial).
3. **Verification** — `GET /api/billing/paystack/verify/<reference>/` polls Paystack as a fallback when webhooks are delayed; on success it records the payment, marks the invoice `PAID`, and confirms the reservation.

Invoices are auto-created at booking time with `(nightly rate × nights) + ₵45 service fee + 12% tax`. Partial payments are supported — an invoice becomes `PAID` only when the sum of payments covers `total_amount`.

---

## Mobile App

The `mobile-app/` directory is an Expo (React Native) app for guests.

```bash
cd mobile-app
npm install
npm start          # Expo dev server; scan the QR with Expo Go
# or: npm run android / npm run ios
```

It uses a stack navigator (Login → SignUp → Main) plus a bottom tab navigator (Home, Search, Bookings, Profile), and talks to the Django backend's `/api/mobile/` endpoints. Point the app at your backend by setting the API base URL in the screens (defaults assume a local Django server at `http://localhost:8000`).

---

## Running Tests

Each Django app has a `tests.py`, and there's a root-level integration test script:

```bash
python manage.py test apps frontend --parallel 4   # all suites
python manage.py test apps.reservations            # or one app
python test_integration.py          # manual/integration smoke checks
```

---

## Deployment Notes

### Vercel + Supabase + S3
1. **Database (Supabase):** create a project, copy the *Transaction pooler* connection string (port 6543) and set it as `DATABASE_URL`. Run migrations once from your machine against it: `DATABASE_URL=... python manage.py migrate`, then `createsuperuser`.
2. **Media (S3):** create a bucket, an IAM user with `s3:GetObject/PutObject/DeleteObject` on it, and set `AWS_STORAGE_BUCKET_NAME`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_REGION_NAME`. (For Supabase Storage instead, also set `AWS_S3_ENDPOINT_URL` to its S3 endpoint.) Vercel's filesystem is read-only, so uploads need this.
3. **Vercel:** import the repo; `vercel.json` routes every request to `config/wsgi.py`. Add the variables from [`.env.example`](.env.example) in *Project → Settings → Environment Variables* (`DEBUG=False`, `SECRET_KEY`, `ALLOWED_HOSTS`, `BASE_URL`, Paystack, Brevo, Google OAuth). Static files are served by WhiteNoise.
4. Point Paystack's webhook and callback URLs and Google's OAuth redirect URI at the Vercel domain.
5. Vercel has no background workers: run `python manage.py release_expired_bookings` from a cron (e.g. Vercel Cron or GitHub Actions) if you want stale holds released between requests.

### General
- **Debug off:** set `DEBUG=False` and a real `SECRET_KEY` before production.
- **Database:** use `DATABASE_URL` (or `DB_ENGINE=postgres` with the `DB_*` variables) for PostgreSQL.
- **Email:** switch `EMAIL_BACKEND` to `django.core.mail.backends.smtp.EmailBackend` (with the `SMTP_*` vars) or to the bundled Brevo backend `frontend.email_backend.BrevoEmailBackend` (with `BREVO_API_KEY`), and configure `DEFAULT_FROM_EMAIL` with a verified sender.
- **Payments:** use Paystack **test keys** for development, live keys for production. Register the deployed webhook URL with Paystack and keep `PAYSTACK_RETURN_URL` pointing at the deployed booking page.
- **Google OAuth:** register the exact deployed callback URI in Google Cloud.
- **Static/media:** static files are served by WhiteNoise; uploaded profile/hotel images go to S3 when `AWS_STORAGE_BUCKET_NAME` is set, otherwise to `MEDIA_ROOT`.
- **Hosts:** `ALLOWED_HOSTS` defaults to `"*"` — tighten it and update `CSRF_TRUSTED_ORIGINS` for your domain (ngrok-friendly by default).

---

## Documentation

| File | Contents |
|------|----------|
| [`PAGE_FLOW.md`](PAGE_FLOW.md) | Full page map, navigation, guards, data model summary, design tokens |
| [`AUTH_AND_PAYMENTS_SETUP.md`](AUTH_AND_PAYMENTS_SETUP.md) | Step-by-step setup for Brevo (email/SMS), Google OAuth, and Paystack |
| [`task_checklist.md`](task_checklist.md) | Optimization plan / development checklist |

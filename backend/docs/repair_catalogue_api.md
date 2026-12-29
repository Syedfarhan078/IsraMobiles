# ISRA MOBILES — Repair Services & Appointment Booking API (Milestones 1–7)

REST endpoints for public repair catalogue browsing, dynamic pricing resolution, `Asia/Kolkata` appointment availability, authenticated customer in-store booking, email notification logging, and Django Admin lifecycle management.

> **Scope note:** All appointments booked through these endpoints are strictly **in-store visits** at the ISRA MOBILES repair bench. Doorstep pickup, courier shipping, online repair payments, and device PIN/passcode storage are not implemented.

---

## Endpoints

All endpoints allow public `GET` (and `HEAD` / `OPTIONS`) access (`AllowAny`) and reject write operations (`POST`, `PUT`, `PATCH`, `DELETE`) with `405 Method Not Allowed`. Inactive brands, models, categories, or unavailable pricing entries are never exposed.

### 1. List Active Device Brands

- **URL:** `GET /api/repairs/brands/`
- **Example PowerShell request:**
  ```powershell
  Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/repairs/brands/" -Method Get
  ```
- **Example JSON response (`200 OK`):**
  ```json
  [
    {
      "id": 1,
      "name": "Apple",
      "slug": "apple",
      "logo_url": "http://127.0.0.1:8000/media/repairs/brands/apple.png",
      "description": "iPhone, iPad, and MacBook repair support"
    },
    {
      "id": 2,
      "name": "Samsung",
      "slug": "samsung",
      "logo_url": "",
      "description": ""
    }
  ]
  ```

---

### 2. List Active Device Models for a Brand

- **URL:** `GET /api/repairs/brands/<brand_slug>/models/`
- **Optional Query Parameter:** `?device_type=smartphone|tablet|laptop|other` (`400 Bad Request` on invalid value)
- **Error Responses:** `404 Not Found` if `<brand_slug>` does not exist or is inactive.
- **Example PowerShell request:**
  ```powershell
  Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/repairs/brands/apple/models/" -Method Get
  ```
- **Example JSON response (`200 OK`):**
  ```json
  [
    {
      "id": 10,
      "name": "iPhone 14",
      "slug": "apple-iphone-14",
      "device_type": "smartphone",
      "device_type_display": "Smartphone",
      "release_year": 2022,
      "image_url": "http://127.0.0.1:8000/media/repairs/models/iphone14.png"
    }
  ]
  ```

---

### 3. List Active Repair Categories

- **URL:** `GET /api/repairs/categories/`
- **Example PowerShell request:**
  ```powershell
  Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/repairs/categories/" -Method Get
  ```
- **Example JSON response (`200 OK`):**
  ```json
  [
    {
      "id": 1,
      "name": "Display Replacement",
      "slug": "display-replacement",
      "description": "Cracked glass, dead touch, or OLED replacement.",
      "icon": "display",
      "image_url": ""
    },
    {
      "id": 2,
      "name": "Battery Replacement",
      "slug": "battery-replacement",
      "description": "Restore battery backup and health.",
      "icon": "battery",
      "image_url": ""
    }
  ]
  ```

---

### 4. Get Repair Services & Resolved Pricing for a Device Model

- **URL:** `GET /api/repairs/models/<model_slug>/services/`
- **Error Responses:** `404 Not Found` if `<model_slug>` is unknown, inactive, or belongs to an inactive brand.
- **Example PowerShell request:**
  ```powershell
  Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/repairs/models/apple-iphone-14/services/" -Method Get
  ```
- **Example JSON response (`200 OK`):**
  ```json
  {
    "brand": {
      "id": 1,
      "name": "Apple",
      "slug": "apple",
      "logo_url": "http://127.0.0.1:8000/media/repairs/brands/apple.png",
      "description": "iPhone, iPad, and MacBook repair support"
    },
    "device_model": {
      "id": 10,
      "name": "iPhone 14",
      "slug": "apple-iphone-14",
      "device_type": "smartphone",
      "device_type_display": "Smartphone",
      "release_year": 2022,
      "image_url": "http://127.0.0.1:8000/media/repairs/models/iphone14.png"
    },
    "services": [
      {
        "repair_category_id": 1,
        "repair_category_name": "Display Replacement",
        "repair_category_slug": "display-replacement",
        "repair_category_icon": "display",
        "repair_category_image_url": "",
        "description": "Model-specific calibrated OLED display assembly.",
        "price_type": "fixed",
        "price": "12499.00",
        "price_label": "₹12,499",
        "estimated_duration_minutes": 60,
        "warranty_days": 90,
        "part_quality": "original",
        "part_quality_display": "Original",
        "pricing_source": "model_specific",
        "is_available": true
      },
      {
        "repair_category_id": 2,
        "repair_category_name": "Battery Replacement",
        "repair_category_slug": "battery-replacement",
        "repair_category_icon": "battery",
        "repair_category_image_url": "",
        "description": "Restore battery backup and health.",
        "price_type": "starting_from",
        "price": "1499.00",
        "price_label": "Starting from ₹1,499",
        "estimated_duration_minutes": 45,
        "warranty_days": 30,
        "part_quality": "compatible",
        "part_quality_display": "Compatible",
        "pricing_source": "device_type_general",
        "is_available": true
      },
      {
        "repair_category_id": 3,
        "repair_category_name": "Water Damage Inspection",
        "repair_category_slug": "water-damage-inspection",
        "repair_category_icon": "water",
        "repair_category_image_url": "",
        "description": "Diagnostic board cleaning and component assessment.",
        "price_type": "inspection_required",
        "price": null,
        "price_label": "Inspection required — final price confirmed after technician check",
        "estimated_duration_minutes": 90,
        "warranty_days": null,
        "part_quality": null,
        "part_quality_display": null,
        "pricing_source": "category_general",
        "is_available": true
      },
      {
        "repair_category_id": 4,
        "repair_category_name": "Motherboard Repair",
        "repair_category_slug": "motherboard-repair",
        "repair_category_icon": "board",
        "repair_category_image_url": "",
        "description": "",
        "price_type": "not_configured",
        "price": null,
        "price_label": "Price not currently available — please contact ISRA MOBILES",
        "estimated_duration_minutes": null,
        "warranty_days": null,
        "part_quality": null,
        "part_quality_display": null,
        "pricing_source": "none",
        "is_available": false
      }
    ]
  }
  ```

---

## Pricing Resolution Priority & Field Semantics

For any active `DeviceModel` and active `RepairCategory`, `repairs.services` resolves pricing in strict order:

1. **`model_specific`** — Active `ModelRepairPrice` (`is_available=True`) matching `(device_model, repair_category)`. An `inspection_required` model-specific entry overrides any numerical general price. Unavailable records (`is_available=False`) do not block fallback.
2. **`device_type_general`** — Active `GeneralRepairPrice` (`is_available=True`) matching `(repair_category, device_type=device_model.device_type)`.
3. **`category_general`** — Active `GeneralRepairPrice` (`is_available=True`) matching `(repair_category, device_type='')`.
4. **`none`** — No active pricing configured; returns `price_type: "not_configured"`, `price: null`, `is_available: false` (never invents an estimate).

### `price_type` Values
- `fixed`: Exact configured catalogue price (`price` contains the numeric string, e.g. `"12499.00"`).
- `starting_from`: General or model starting estimate clearly labeled `"Starting from ₹..."`.
- `inspection_required`: Technician assessment required; `price` is always `null`.
- `not_configured`: Pricing not configured for this device/category; `price` is always `null` and `is_available` is `false`.

### `pricing_source` Values
- `model_specific`: Resolved from `ModelRepairPrice`.
- `device_type_general`: Resolved from `GeneralRepairPrice` matching the device's `device_type`.
- `category_general`: Resolved from category-wide `GeneralRepairPrice` (`device_type=''`).
- `none`: No pricing configured.

### Warranty & Part Quality Rules
- `warranty_days` is returned only when explicitly configured on the matched pricing record; otherwise `null`.
- `part_quality` (`original`, `compatible`, `refurbished`) is returned only when explicitly configured (`not_applicable` and `not_configured` return `null`). Original parts are never claimed unless configured by an administrator.

---

## Repair Appointment & Availability Endpoints (Milestone 4)

In-store appointment scheduling uses `Asia/Kolkata` timezone consistently. All `/api/repairs/appointments/` endpoints require an active Gmail OTP session (`CustomerSessionAuthentication` + `IsActiveCustomer`) and enforce CSRF on unsafe methods.

### 5. Public Slot Availability

- **URL:** `GET /api/repairs/availability/?date=YYYY-MM-DD`
- **Permission:** `AllowAny` (`400 Bad Request` on missing, invalid, past, or out-of-window dates; `200 OK` with `is_open: false, slots: []` on disabled weekdays or holidays).
- **Example JSON Response (`200 OK`):**
  ```json
  {
    "date": "2026-12-31",
    "weekday": "Thursday",
    "timezone": "Asia/Kolkata",
    "min_date": "2026-12-30",
    "max_date": "2027-01-29",
    "booking_window_days": 30,
    "is_open": true,
    "slot_duration_minutes": 30,
    "max_bookings_per_slot": 2,
    "reason": "",
    "slots": [
      {
        "start_time": "10:00:00",
        "end_time": "10:30:00",
        "label": "10:00 AM - 10:30 AM",
        "capacity": 2,
        "booked_count": 1,
        "remaining_capacity": 1,
        "is_available": true
      }
    ]
  }
  ```

### 6. Book an In-Store Repair Appointment

- **URL:** `POST /api/repairs/appointments/` (`IsActiveCustomer` + CSRF required)
- **Request JSON:**
  ```json
  {
    "device_model_id": 10,
    "repair_category_id": 1,
    "appointment_date": "2026-12-31",
    "start_time": "10:00",
    "issue_description": "Cracked screen glass; display flickers intermittently."
  }
  ```
- **Response (`201 Created`):** Returns the created appointment (`reference_number`, `status: "pending"`, immutable `quoted_price` / `price_type` / `pricing_source` snapshot, and schedule details). Returns `409 Conflict` if slot capacity is full or customer already holds an active booking in that slot.

### 7. Customer Appointments & Details

- `GET /api/repairs/appointments/` — paginated list (`page_size=10`) of appointments owned by the authenticated customer.
- `GET /api/repairs/appointments/<reference>/` — detail view (`404 Not Found` if owned by another customer; internal `admin_notes` never exposed).

### 8. Cancel an Appointment

- **URL:** `POST /api/repairs/appointments/<reference>/cancel/` (`IsActiveCustomer` + CSRF required)
- **Request JSON (optional):** `{"reason": "Need to reschedule"}`
- **Response (`200 OK`):** Transitions eligible `pending` / `confirmed` appointments to `cancelled` and releases slot capacity. Rejects already `cancelled`, `completed`, or `no_show` appointments with `400 Bad Request`.

---

## Security, Throttling & Data Privacy

- **Authentication & CSRF:** Customer write endpoints use `CustomerSessionAuthentication` (Gmail/email OTP verified sessions) and `IsActiveCustomer` with standard Django CSRF protection. Passwords, mobile OTPs, and device passcodes/PINs/unlock patterns are never requested or stored.
- **Owner Scoping & Privacy:** Customers can list/view/cancel only their own `RepairAppointment` rows (`404 Not Found` for other customers' references). Internal staff `admin_notes` are excluded from all customer serializers and emails.
- **Price Integrity:** Pricing snapshots (`quoted_price`, `price_type`, `pricing_source`, `warranty_days`, `part_quality`, `estimated_duration_minutes`, and display/brand/category names) are resolved and locked server-side inside `transaction.atomic()` when an appointment is created; frontend pricing values are ignored.
- **Rate Limiting:** Customer write endpoints enforce scoped per-user/IP DRF rate throttles (`repair_booking` on `POST /api/repairs/appointments/` and `repair_cancel` on `POST /api/repairs/appointments/<reference>/cancel/`), while `GET` catalogue, availability, and history reads remain unrestricted.
- **Concurrency Safety:** Slot capacity is enforced inside `transaction.atomic()` using `SELECT ... FOR UPDATE` on `RepairTimeSlot`, preventing overbooking and duplicate active customer bookings for the same `(customer, appointment_date, start_time)`.

---

## Admin Configuration & Appointment Lifecycle

1. **Catalogue & Pricing (`repairs/admin.py`):** Staff manage `DeviceBrand`, `DeviceModel`, `RepairCategory`, `ModelRepairPrice`, and `GeneralRepairPrice`. Only one active pricing row (`is_available=True`) per `(device_model, repair_category)` or `(repair_category, device_type)` is permitted.
2. **Schedule & Closures (never hardcoded):**
   - `RepairScheduleConfig`: active singleton defining `slot_duration_minutes`, `max_bookings_per_slot`, and `booking_window_days`.
   - `RepairWeeklyHours`: per-weekday `is_open`, `opening_time`, `closing_time`, and optional duration/capacity overrides (`Asia/Kolkata`).
   - `RepairClosedDate`: shop holidays/closures that immediately block slot generation and booking.
3. **Allowed Status Transitions (`repairs/booking_services.py`):**
   - `pending` -> `confirmed` or `cancelled`
   - `confirmed` -> `completed`, `cancelled` (releases slot capacity once), or `no_show`
   - Terminal states (`completed`, `cancelled`, `no_show`) reject further transitions, both in individual Admin forms and bulk Admin actions.

---

## Email Notifications, Environment Variables & Operations (Milestone 6)

- **Triggers:**
  - New booking: customer confirmation email + internal staff alert queued via `transaction.on_commit()`.
  - Status updates: customer emails on transitions to `confirmed`, `completed`, `cancelled` (customer or staff), and `no_show`. No duplicate notification is sent when status does not change, and no notification rolls back a committed DB transaction if email delivery fails.
- **Configuration Environment Variable Names:**
  - `EMAIL_OTP_DELIVERY_BACKEND` (uses configured email delivery provider; fails explicitly in production `DEBUG=False` if unconfigured instead of faking success)
  - `SHOP_OWNER_EMAIL` (fallback internal staff recipient list)
  - `REPAIR_STAFF_EMAIL` (optional repair-specific staff recipient override)
  - `STORE_PICKUP_LOCATION` / `STORE_PICKUP_MAP_URL` (optional shop address & Google Maps URL included in UI/emails)
  - `REPAIR_BOOKING_THROTTLE` / `REPAIR_CANCEL_THROTTLE` (optional DRF rate strings, defaulting to `30/hour`)
- **Known Operational Limitation (Synchronous `on_commit` Dispatch):**
  - Emails dispatched from `transaction.on_commit()` run **synchronously** in the web request / Django Admin worker without Celery or Redis. Each attempt records an idempotent `RepairNotificationLog` row (`pending` -> `sending` -> `sent`/`failed`).
  - Failed deliveries or abandoned `sending` locks older than `STALE_SENDING_LOCK_MINUTES` (5 minutes) can be safely retried without duplicates via Django Admin actions (`RepairNotificationLogAdmin` / `RepairAppointmentAdmin`) or:
    ```powershell
    .\.venv\Scripts\python.exe backend\manage.py retry_failed_repair_notifications --limit 100
    ```

---

## Pre-Production Manual Verification Checklist

Before going live with production traffic and PostgreSQL:
1. Configure `RepairScheduleConfig`, all 7 `RepairWeeklyHours` records, and known `RepairClosedDate` holidays in Django Admin.
2. Verify active brands, device models, repair categories, and real store prices (never leave placeholder prices active).
3. Confirm production env vars are set (`EMAIL_OTP_DELIVERY_BACKEND`, `SHOP_OWNER_EMAIL`, optional `REPAIR_STAFF_EMAIL`, `STORE_PICKUP_LOCATION`, `STORE_PICKUP_MAP_URL`).
4. Complete one live Gmail OTP booking on `/repairs/`, confirm customer + staff emails arrive, cancel/transition in Admin to verify slot release and status emails, and test `retry_failed_repair_notifications`.

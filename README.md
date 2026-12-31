# Azzurro 20-Room Autonomous Hotel Operations Console

A local-first autonomous operations platform and human-in-the-loop control console for managing a 20-room hotel across a full day shift. Built with a **Python/FastAPI/SQLite WAL** backend, a dedicated single-writer autonomous worker, a **Next.js 15 + React 19 + TypeScript + Tailwind CSS** live dashboard over Server-Sent Events (SSE), and an accelerated local simulator.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Browser["Operator Browser (127.0.0.1:3000)"]
        UI["Next.js Dashboard\n(HotelConsole.tsx)"]
    end

    subgraph Local["Local Stack (Loopback Only)"]
        API["FastAPI Backend\n127.0.0.1:8000\n(/api/state, /api/stream,\n/api/actions/*)"]
        DB[("SQLite WAL\n./data/hotel_ops.db\n(Events, State, Intents,\nWorker Lock)")]
        WRK["Autonomous Worker\n(hotel_worker)\nSingle-Worker Lock"]
        DISP["Dispatcher +\nMonotonicRateLimiter\n(<= 4.0 req/s)"]
    end

    subgraph Upstream["Hotel API (Mode-Selected)"]
        SIM["Local Simulator\n127.0.0.1:8010\n(HOTEL_MODE=simulator)"]
        LIVE["Azzurro Hotel API\npractice / final\n(Bearer HOTEL_API_KEY)"]
    end

    UI <-->|"Same-origin /api/* + SSE"| API
    API <--> DB
    WRK <--> DB
    WRK --> DISP
    DISP -->|"No key"| SIM
    DISP -->|"Key never leaves backend"| LIVE
```

### Worker Decision & Recovery Flow

```mermaid
flowchart TD
    A["Poll /status"] --> B["Bootstrap or Refresh\n/rooms & /bookings (page=1..N)"]
    B --> C["Drain /events?after=cursor\n(Atomic SQLite TX)"]
    C --> D["Reconcile IN_FLIGHT /\nUNCERTAIN Writes"]
    D --> E["1. Urgent Safety Replies\n(30m SLA, escalate=true)"]
    E --> F{"Notice Deadline\n<= 50 min?"}
    F -->|Yes| G["2. Notice Moves &\nPriority Cleaning"]
    F -->|No| H["Seat Imminent Arrivals\n(<= 20m left) First"]
    H --> G
    G --> I["3. Remaining Waiting Arrivals\n(Joint Allocation)"]
    I --> J["4. Repairs (1 Tech)\n& Guest Replies"]
    J --> K["5. Housekeeping (2 Cleaners)\nLive /rooms Pre-Check"]
```

### Monorepo Structure

| Package / App | Responsibility |
| --- | --- |
| **`packages/hotel_core`** | Shared Pydantic models (`models.py`), SQLite WAL store & event reducer (`db.py`), joint room allocator (`allocator.py`), housekeeping scheduler (`housekeeping.py`), message classifier & reply templates (`messages.py`), notice parser (`notices.py`), monotonic rate limiter (`rate_limiter.py`), and `urllib3` client (`upstream.py`). |
| **`apps/worker`** | Dedicated autonomous process (`worker.py`, `dispatcher.py`) enforcing single-worker locking (`DuplicateWorkerError`), crash-safe intent persistence, live pre-dispatch checks, and deadline-aware scheduling. |
| **`apps/api`** | FastAPI service (`app.py`) exposing `/api/health`, `/api/state`, `/api/stream` (SSE), worker engage/pause controls, and validated manual overrides with `TrustedHostMiddleware`, `CORSMiddleware`, and `X-Hotel-Ops-Request` protection. |
| **`apps/web`** | Next.js App Router + TypeScript + Tailwind CSS console (`HotelConsole.tsx`). Displays live 4×5 room board, deadline-ordered priority queue, clickable message/room details, move preview/execution, notices, action history, and local/official metrics. Never receives `HOTEL_API_KEY`. |
| **`apps/simulator`** | Accelerated local 20-room simulator implementing the hotel endpoints plus simulation controls for offline testing. |
| **`tests/`** | 32 automated tests covering E2E simulator day execution, regression scenarios, day transitions, stale cursor handling, and readiness edge cases. |

### Why Single-Worker + SQLite WAL?

The upstream hotel API enforces a shared **5 requests/second** limit across one API key, and every decision shares global state (20 rooms, 2 cleaners, 1 repair tech, one-time message replies). Running multiple parallel writer agents causes `503` rate-limit starvation, double-bookings, and duplicate replies. A single coordinated worker backed by SQLite WAL transactions and a `4.0 req/s` monotonic rate limiter avoids race conditions while still running both cleaners, repairs, and replies concurrently on the hotel side.

---

## Evaluation Results

### Practice Run Tests

The system progressed from early schema-alignment runs to **96 / 100** on practice tests, achieving full marks on **Rooms for guests (`30/30`)**, **Guest requests (`15/15`)**, **Cleaning (`10/10`)**, and **The notice (`25/25`)** with zero room or guest mistakes.

![Practice run tests](./docs/practice_runs.png)

| Practice Run (31 Dec 2026) | Total Score | Notes |
| --- | :---: | --- |
| `17:29` | `70 / 100` | Fixed event unwrapping and notice cleaning guard |
| `17:47` | `81 / 100` | Added floor-range parsing, multilingual & safety message fixes |
| `18:16` | `76 / 100` | Iterative live practice validation |
| `18:45` | `10 / 100` | Transition / reset run before final pagination hardening |
| **`19:09`** | **`96 / 100`** | **Rooms `30/30`, Requests `15/15`, Cleaning `10/10`, Notice `25/25`, Messages & repairs `15.9/20`** |

### Final Run Evaluation

On the unseen final run, the system scored **50 / 100**, keeping **Cleaning at `10 / 10`** and **Rooms for guests at `28.3 / 30`**, while exposing novel natural-language phrasing and a conditional facility constraint (*broken lift* affecting guests with children).

![Final run evaluation](./docs/final_run.png)

| Category | Max | Practice (`19:09`) | Final Run |
| --- | :---: | :---: | :---: |
| **Total** | **100** | **96** | **50** |
| Rooms for guests | 30 | 30 | 28.3 |
| Guest requests | 15 | 15 | 3.8 |
| Cleaning | 10 | 10 | 10 |
| Messages and repairs | 20 | 15.9 | 7.6 |
| The notice | 25 | 25 | 0 |

**Key issues surfaced in the final run:**
1. **Unseen conditional notice (`0 / 25`):** A broken-lift notice required keeping guests with children off upper floors—at `20:02`–`20:05`, Bella Rossi was repeatedly sent to `303`, `304`, and `404`, and 2 guests had not been moved by `16:50`.
2. **Indirect guest comment paraphrases (`3.8 / 15`):**
   - *"I'm on crutches after knee surgery and can't manage a single step."* → assigned `203` (needed floor 1 / step-free).
   - *"Booked for one but my partner got the days off too, hope that's ok!"* → assigned `302` (needed double or larger).
   - *"Last time the bins and buses outside woke us at 5. Top half of the building this time, please."* → assigned `204` (needed floor 3 or 4).
3. **Messages & repairs (`7.6 / 20`):** Unseen message wording and timing reduced classification/repair accuracy compared to practice (`15.9 / 20`).

---

## Setup & Running Locally

### 1. Environment & Dependencies

```bash
cp .env.example .env
uv sync                          # or install fastapi, uvicorn, pydantic, urllib3 in a venv
cd apps/web && npm install
```

Default `.env` runs safely in **simulator mode** (`HOTEL_MODE=simulator`, `RUN_ID=sim-run-1`, `WORKER_AUTO_ENGAGE=false`, empty `HOTEL_API_KEY`).

### 2. Start All Services

**Git Bash (single command):**
```bash
chmod +x scripts/start.sh
./scripts/start.sh
```

**Windows PowerShell (separate terminals from repo root):**
```powershell
# 1. Local simulator (only needed when HOTEL_MODE=simulator)
$env:PYTHONPATH="packages\hotel_core\src;apps\api\src;apps\worker\src;apps\simulator\src"
.\.venv\Scripts\python.exe -m hotel_simulator

# 2. FastAPI backend (port 8000)
$env:PYTHONPATH="packages\hotel_core\src;apps\api\src;apps\worker\src;apps\simulator\src"
.\.venv\Scripts\python.exe -m hotel_api

# 3. Autonomous worker
$env:PYTHONPATH="packages\hotel_core\src;apps\api\src;apps\worker\src;apps\simulator\src"
.\.venv\Scripts\python.exe -m hotel_worker

# 4. Next.js dashboard (port 3000)
cd apps\web
npm run dev
```

Open **http://127.0.0.1:3000** and click **Engage worker** to start autonomous operations.

### Running Modes

- **`simulator`**: Uses local simulator (`http://127.0.0.1:8010/api/hotel/v1`), no API key required.
- **`practice`**: Set `HOTEL_MODE=practice`, unique `RUN_ID`, and `HOTEL_API_KEY` in `.env`.
- **`final`**: Set `HOTEL_MODE=final`, unique `RUN_ID`, and `HOTEL_API_KEY` in `.env`. Never share `RUN_ID` across modes.

*(Press `Ctrl+C` to stop gracefully; SQLite WAL preserves cursors, intents, and run state for safe resume.)*

---

## Verification

```bash
# Backend tests (32 unit, regression, readiness, day-transition & E2E tests)
python3 -m unittest discover -s tests -v

# Frontend checks
cd apps/web
npm run typecheck
npm run lint
npm run build
```

---

## Further Improvements

1. **Hybrid LLM + Deterministic Constraint Engine:** Retain hard deterministic guardrails in Python (room size, cleanliness, occupancy, rate limits, no refund promises), while adding a structured-output LLM parser to translate indirect guest comments, non-English messages, and unseen notices into validated JSON constraints.
2. **Facility-State & Conditional Notice Modeling:** Introduce a persistent `hotel_constraints` state (e.g., `lift_out_of_service`, `blocked_floors`, and conditional rules like `children > 0 → floor 1 only`) so operational notices continuously govern allocation.
3. **Human-in-the-Loop Safety Gate for Unparsed Notices:** When a notice cannot be mapped cleanly to deterministic actions, pause automated assignments to potentially affected floors and surface an urgent operator decision card in the dashboard.
4. **Booking Attribute Scoring:** Factor `booking.children` directly into floor and room-type suitability alongside `room_type`, `step_free`, and comment requirements.
5. **Replayable Post-Run Regression Harness:** Capture anonymized event/booking traces from live runs so new failure phrasing can be converted straight into automated regression tests.

---

## Known Limitations

- **Ambiguous or novel natural language:** Indirect paraphrases and conditional notices outside explicit floor/room closures expose limits of regex-based extraction.
- **Unverified `POST /reply` after timeout/5xx:** Because `/reply` has no upstream read-back endpoint, ambiguous transport errors surface as `uncertain` instead of blindly resending.

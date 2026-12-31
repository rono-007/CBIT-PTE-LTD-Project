# Demo Video Outline (3–4 Minutes)

1. **The Business Problem (0:00 – 0:45)**
   - Operating a 20-room hotel autonomously under strict SLAs: 30-minute arrival wait limit, 4-hour post-checkout cleaning with 2 cleaners, 2-hour replies (30 minutes for safety), 1 repair technician, and unexpected midday notices.
   - Why naive polling or blind retries fail: 5 req/s rate limits, stale hourly booking snapshots, and unverified POST timeouts.

2. **Architecture & Reliability (0:45 – 2:00)**
   - 4-part monorepo: Next.js console (`apps/web`), FastAPI + SSE (`apps/api`), autonomous worker (`apps/worker`), and shared SQLite WAL core (`packages/hotel_core`).
   - Browser never sees `HOTEL_API_KEY` and talks only same-origin to FastAPI.
   - Single `MonotonicRateLimiter` (4.0 req/s headroom) and unified `Dispatcher` with pre-dispatch rechecks and transactional event-page persistence scoped by `run_id`.

3. **Live Decision Walkthrough in the Dashboard (2:00 – 3:30)**
   - Show the header (hotel time, `simulator` mode badge, worker heartbeat, live SSE stream).
   - Walk through a **simultaneous arrival + step-free preservation** decision on the 4×5 Room Board and Room Detail panel (showing original guest comment, interpreted requirements, and concrete assignment reason).
   - Show the **Midday Notice** workflow (floor 3 closure, automated guest relocation, and Move Preview) and **Action History** showing confirmed vs. uncertain outcomes.

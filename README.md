# Azzurro 20-Room Autonomous Hotel Operations Console

A local-first autonomous operations platform for a 20-room hotel, built with a Next.js + TypeScript dashboard, FastAPI + SSE backend, dedicated Python worker, SQLite WAL persistence, and an accelerated local hotel simulator.

## Architecture

- **`apps/web`** — Next.js App Router, TypeScript, and Tailwind CSS operations console. Communicates exclusively with the local FastAPI backend via same-origin `/api/*` rewrites. Never receives `HOTEL_API_KEY`.
- **`apps/api`** — FastAPI backend providing typed endpoints (`/api/health`, `/api/state`, `/api/stream` SSE, worker engage/pause, and validated manual actions). Protects state-changing browser requests with `TrustedHostMiddleware`, `CORSMiddleware`, and `X-Hotel-Ops-Request`.
- **`apps/worker`** — Dedicated Python process that polls the upstream hotel API, drains event pages transactionally, runs deterministic allocation/housekeeping/reply/repair/notice policies, and dispatches both automatic and manual actions through a single `Dispatcher` and `MonotonicRateLimiter`.
- **`packages/hotel_core`** — Shared Pydantic models, hotel clock utilities, room allocator, message classifier, notice parser, SQLite WAL persistence, and `urllib3`-based `UpstreamClient`.
- **`apps/simulator`** — Controllable accelerated hotel simulator implementing all documented endpoints plus `/sim/advance` and `/sim/reset`.

## Setup

1. **Copy environment template:**
   ```bash
   cp .env.example .env
   ```
2. **Install Python workspace (optional if using system Python 3.12 with `fastapi`, `uvicorn`, `pydantic`, `urllib3`):**
   ```bash
   uv sync
   ```
3. **Install frontend dependencies:**
   ```bash
   cd apps/web && npm install
   ```

## Local Startup Command

Run the entire stack locally (simulator, FastAPI, armed worker, and Next.js dashboard) with one command:

```bash
chmod +x scripts/start.sh
./scripts/start.sh
```

Then open `http://127.0.0.1:3000` in your browser. Click **Engage Worker** when ready.

## Running Modes

- **`simulator`**: Runs against the local simulator (`http://127.0.0.1:8010/api/hotel/v1`) with no `HOTEL_API_KEY` required.
- **`practice`**: Set `HOTEL_MODE=practice`, `RUN_ID=practice-1`, and `HOTEL_API_KEY=<key>` in `.env`.
- **`final`**: Set `HOTEL_MODE=final`, `RUN_ID=final-1`, and `HOTEL_API_KEY=<key>` in `.env`. Never share `RUN_ID` across modes.

## Graceful Stop & Resume

Press `Ctrl+C` (`SIGINT`/`SIGTERM`) to stop `./scripts/start.sh`. All pending intents, event cursors, and local state remain persisted in SQLite (`HOTEL_DB_PATH`). Re-running `./scripts/start.sh` with the same `RUN_ID` and `HOTEL_MODE` resumes cleanly without replaying completed actions.

## Verification

```bash
# Backend regression & E2E simulator day tests
python3 -m unittest discover -s tests -v

# Frontend checks (requires apps/web/node_modules)
cd apps/web
npm run typecheck
npm run lint
npm run build
```

## Known Limitations

- **Ambiguous natural language**: Phrases like *"something nice"*, *"if possible"*, or novel notice instructions outside floor/room closures are surfaced in the dashboard for operator review rather than guessed.
- **Unverified `POST /reply` after timeout/5xx**: Because `/reply` has no documented read-back endpoint, a transport failure after sending a reply is surfaced as `uncertain` instead of blindly resending.

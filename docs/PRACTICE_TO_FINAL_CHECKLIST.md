# Practice-to-Final Readiness Checklist

1. **Verify simulator & regression tests pass:**
   - Run `python3 -m unittest discover -s tests -v` and confirm all 9 tests pass.
2. **Isolate the final run:**
   - Set a fresh, unique `RUN_ID` in `.env` (e.g. `RUN_ID=final-2026-06-01-1`).
   - Confirm `HOTEL_MODE=final` and `HOTEL_API_KEY` is set in `.env` (never in `NEXT_PUBLIC_*`).
   - Confirm `WORKER_AUTO_ENGAGE=false` so the worker starts **armed** and does not poll or mutate prematurely.
3. **Prepare & verify local readiness:**
   - Run `./scripts/start.sh`.
   - Open `http://127.0.0.1:3000` and confirm:
     - Header displays `Mode: final`, `Worker: ARMED`, and `Live Stream`.
     - `RUN_ID` matches your fresh final run ID.
4. **Start the clock on the provider's page:**
   - Only when ready, start the final attempt on the provider's page.
   - Click **Engage Worker** in the dashboard header to begin autonomous operations.
5. **Monitor during the ~30-minute final run:**
   - Watch **Priority Queue** for any safety messages, waiting arrivals, or midday notices.
   - If a notice has `unresolved_detail`, use **Manual Guest Move (Preview Move → Execute Move)** and **Mark Verified**.
   - Inspect **Action History** for any `uncertain` writes.
6. **End of day:**
   - Wait for `22:00` (`day_ended=true`) and record both Local Metrics and any Official Provider Score.

"""Starts a signal cycle on request, for an outside scheduler (a GitHub Actions workflow) instead of a paid cron job."""
import threading
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, Response

from app.security import limit_requests, require_cycle_token
from app.worker import is_market_hours, main as run_cycle_cli

router = APIRouter(prefix="/v1", dependencies=[Depends(limit_requests), Depends(require_cycle_token)])
_running = threading.Lock()  # one cycle at a time; a trigger that arrives mid-cycle is answered "busy"


def _cycle() -> None:
    try:
        run_cycle_cli([])  # the same path as `python -m app.worker`, with its checks and logging
    finally:
        _running.release()


@router.post("/cycle")
def start_cycle(background: BackgroundTasks, response: Response):
    """Runs the cycle after answering, so the scheduler does not wait minutes on rate-limited price fetches."""
    if not is_market_hours(datetime.now(timezone.utc)):
        return {"status": "skipped", "reason": "market closed"}
    if not _running.acquire(blocking=False):
        return {"status": "busy"}
    background.add_task(_cycle)
    response.status_code = 202
    return {"status": "started"}

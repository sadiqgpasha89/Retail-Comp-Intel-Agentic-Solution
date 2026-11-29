"""Collection runs: a durable queue with leases, retries, dead letters, cancellation, a scheduler and a worker.

All state is in the tenant database, so the API and several workers on one machine share it.
"""

import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, List, Optional

from pydantic import BaseModel, Field

from retail_intel.collection.catalog_sync import sync_listings
from retail_intel.collection.cron import is_due
from retail_intel.collection.partner_feed import FeedError, PartnerFeedAdapter, TransientFeedError
from retail_intel.core.config import settings
from retail_intel.core.logging import get_logger
from retail_intel.domain.observations import CollectionMethod
from retail_intel.domain.sources import ComplianceError, ComplianceGate, CompetitorSource, SourceType, import_listings

logger = get_logger("collection.runs")

_RATE_WINDOW = timedelta(seconds=60)


class RunStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"  # a later attempt, after a failure or for the rate limit
    SUCCEEDED = "SUCCEEDED"
    DEAD_LETTER = "DEAD_LETTER"  # failed for good; a person must look and may retry
    CANCELLED = "CANCELLED"


ACTIVE = {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING}


class CollectionRun(BaseModel):
    run_id: str
    source_id: str
    trigger: str  # "manual" or "schedule"
    requested_by: str
    status: RunStatus = RunStatus.QUEUED
    created_at: datetime
    not_before: datetime
    finished_at: Optional[datetime] = None
    worker_id: Optional[str] = None
    lease_until: Optional[datetime] = None
    cancel_requested: bool = False
    failures: int = 0
    pages: int = 0
    cursor: Optional[str] = None  # next page; a later attempt resumes here
    since: Optional[str] = None
    watermark: Optional[str] = None
    rows: int = 0
    observations_stored: int = 0
    observations_duplicate: int = 0
    rows_rejected: int = 0
    rejections: List[str] = Field(default_factory=list)  # why rows were rejected (the first 200)
    rows_quarantined: int = 0
    listings_added: int = 0
    listings_updated: int = 0
    listings_skipped: List[str] = Field(default_factory=list)
    listings_not_comparable: List[str] = Field(default_factory=list)
    error: Optional[str] = None
    history: List[str] = Field(default_factory=list)

    def note(self, now: datetime, text: str) -> None:
        self.history = [*self.history, f"{now.isoformat(timespec='seconds')} {text}"][-50:]


class SourceCursor(BaseModel):
    """Per-source state: the incremental watermark, the last schedule time and recent requests."""

    watermark: Optional[str] = None
    scheduled_from: Optional[datetime] = None
    requests: List[datetime] = Field(default_factory=list)


class CollectionError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CollectionService:
    def __init__(
        self, state, adapter: Optional[PartnerFeedAdapter] = None, clock: Callable[[], datetime] = _now
    ) -> None:
        self.state, self.adapter, self.clock = state, adapter or PartnerFeedAdapter(), clock
        self.runs = state.observations.documents("collection_run", CollectionRun)
        self.cursors = state.observations.documents("collection_source", SourceCursor)

    def _tx(self):
        return self.state.observations.transaction()

    def _collectable(self, source_id: str) -> CompetitorSource:
        """Read again before each request, so that a revocation stops a running collection."""
        source = self.state.source_registry.get(source_id)
        if source is None:
            raise CollectionError(f"Unknown source '{source_id}'")
        if source.source_type != SourceType.PARTNER_FEED or source.feed is None:
            raise CollectionError("Only a PARTNER_FEED source with a feed configuration can be collected")
        ComplianceGate().assert_allowed(source, "read_listing")
        return source

    def _audit(self, actor: str, action: str, run: CollectionRun, **details) -> None:
        self.state.audit_log.record(actor, action, "collection_run", run.run_id, {"source": run.source_id, **details})

    # ---- queue --------------------------------------------------------------------------------------------------
    def enqueue(self, source_id: str, actor: str, trigger: str = "manual") -> CollectionRun:
        """Queues a run. A source has at most one active run, which is returned if it exists."""
        with self._tx():
            self._collectable(source_id)
            for run in self.runs.values():
                if run.source_id == source_id and run.status in ACTIVE:
                    return run
            now = self.clock()
            run = CollectionRun(
                run_id=f"run_{uuid.uuid4().hex}",
                source_id=source_id,
                trigger=trigger,
                requested_by=actor,
                created_at=now,
                not_before=now,
                since=self.cursors.get(source_id, SourceCursor()).watermark,
            )
            run.note(now, f"queued ({trigger})")
            self.runs[run.run_id] = run
            self._audit(actor, "collection_queued", run)
            return run

    def cancel(self, run_id: str, actor: str) -> CollectionRun:
        with self._tx():
            run = self.runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            if run.status not in ACTIVE:
                raise CollectionError(f"A {run.status.value} run cannot be cancelled")
            run.cancel_requested = True
            now = self.clock()
            # A running attempt with a live lease stops before its next request.
            if run.status != RunStatus.RUNNING or run.lease_until <= now:
                self._finish(run, RunStatus.CANCELLED, "cancelled")
            self.runs[run_id] = run
            self._audit(actor, "collection_cancel", run)
            return run

    def retry(self, run_id: str, actor: str) -> CollectionRun:
        """Starts a new run for a dead-lettered one."""
        run = self.runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        if run.status != RunStatus.DEAD_LETTER:
            raise CollectionError("Only a dead-lettered run can be retried")
        return self.enqueue(run.source_id, actor)

    def schedule_due(self) -> List[CollectionRun]:
        """Queues one run for each source whose schedule became due. Missed times give one run, not many."""
        queued = []
        for source in self.state.source_registry.list_all():
            if not source.schedule_cron or source.feed is None:
                continue
            try:
                with self._tx():
                    now = self.clock()
                    cursor = self.cursors.get(source.source_id, SourceCursor())
                    if cursor.scheduled_from is not None:
                        if not is_due(source.schedule_cron, cursor.scheduled_from, now):
                            continue
                        queued.append(self.enqueue(source.source_id, "scheduler", "schedule"))
                        cursor = self.cursors.get(source.source_id, SourceCursor())
                    cursor.scheduled_from = now
                    self.cursors[source.source_id] = cursor
            except (ComplianceError, CollectionError, ValueError) as exc:
                logger.warning("Source not scheduled", source=source.source_id, reason=str(exc))
        return queued

    # ---- worker -------------------------------------------------------------------------------------------------
    def _claim(self, worker_id: str) -> Optional[CollectionRun]:
        with self._tx():
            now = self.clock()
            for run in self.runs.values():
                waiting = run.status in (RunStatus.QUEUED, RunStatus.WAITING) and run.not_before <= now
                abandoned = run.status == RunStatus.RUNNING and run.lease_until <= now  # the worker died
                if not (waiting or abandoned):
                    continue
                if abandoned:
                    run.failures += 1
                    run.note(now, "lease expired")
                    if run.failures >= settings.collection_max_attempts or run.cancel_requested:
                        status = RunStatus.CANCELLED if run.cancel_requested else RunStatus.DEAD_LETTER
                        self._finish(run, status, "the worker stopped during the last attempt")
                        self.runs[run.run_id] = run
                        continue
                run.status, run.worker_id = RunStatus.RUNNING, worker_id
                run.lease_until = now + timedelta(seconds=settings.collection_lease_seconds)
                run.note(now, f"started by {worker_id}")
                self.runs[run.run_id] = run
                return run
        return None

    def _finish(self, run: CollectionRun, status: RunStatus, reason: str) -> None:
        now = self.clock()
        run.status, run.finished_at, run.lease_until, run.worker_id = status, now, None, None
        run.error = None if status == RunStatus.SUCCEEDED else reason
        run.note(now, f"{status.value}: {reason}")

    def _wait(self, run: CollectionRun, seconds: float, reason: str) -> None:
        now = self.clock()
        run.status, run.lease_until, run.worker_id = RunStatus.WAITING, None, None
        run.not_before, run.error = now + timedelta(seconds=seconds), reason
        run.note(now, f"waiting {seconds:.0f}s: {reason}")

    def _rate_limit_wait(self, source: CompetitorSource) -> float:
        """Takes one request slot of the source (shared by all workers), or returns the seconds to wait."""
        now = self.clock()
        cursor = self.cursors.get(source.source_id, SourceCursor())
        recent = [t for t in cursor.requests if now - t < _RATE_WINDOW]
        if len(recent) >= source.policy.rate_limit_per_minute:
            return (min(recent) + _RATE_WINDOW - now).total_seconds()
        cursor.requests = [*recent, now]
        self.cursors[source.source_id] = cursor
        return 0.0

    def _owned(self, run_id: str, worker_id: str) -> Optional[CollectionRun]:
        """The current run, if this worker still holds it. Another worker takes over an expired lease."""
        run = self.runs[run_id]
        return run if run.status == RunStatus.RUNNING and run.worker_id == worker_id else None

    def work_once(self, worker_id: str) -> Optional[CollectionRun]:
        """Claims one due run and processes it until it ends or must wait. Returns None if nothing was due."""
        claimed = self._claim(worker_id)
        if claimed is None:
            return None
        run_id = claimed.run_id
        try:
            while self._page(run_id, worker_id):
                pass
        except TransientFeedError as exc:
            self._fail(run_id, worker_id, str(exc), transient=True, retry_after=exc.retry_after)
        except (FeedError, CollectionError, ComplianceError) as exc:
            self._fail(run_id, worker_id, str(exc), transient=False)
        except Exception as exc:  # an unexpected defect must not stop the worker or lose the run
            logger.error("Collection failed", run=run_id, error=type(exc).__name__)
            self._fail(run_id, worker_id, f"unexpected {type(exc).__name__}", transient=True)
        return self.runs[run_id]

    def _fail(
        self, run_id: str, worker_id: str, reason: str, *, transient: bool, retry_after: Optional[float] = None
    ) -> None:
        with self._tx():
            run = self._owned(run_id, worker_id)
            if run is None:
                return
            run.failures += 1
            if run.cancel_requested:
                self._finish(run, RunStatus.CANCELLED, "cancelled")
            elif transient and run.failures < settings.collection_max_attempts:
                delay = settings.collection_backoff_seconds * 2 ** (run.failures - 1)
                self._wait(run, max(delay, retry_after or 0), reason)
            else:
                self._finish(run, RunStatus.DEAD_LETTER, reason)
                self._audit(worker_id, "collection_dead_letter", run, reason=reason)
            self.runs[run_id] = run

    def _page(self, run_id: str, worker_id: str) -> bool:
        """Collects one page. True means that another page follows."""
        with self._tx():
            run = self._owned(run_id, worker_id)
            if run is None:
                return False
            if run.cancel_requested:
                self._finish(run, RunStatus.CANCELLED, "cancelled")
                self.runs[run_id] = run
                return False
            source = self._collectable(run.source_id)
            if wait := self._rate_limit_wait(source):
                self._wait(run, wait, "rate limit of the source")
                self.runs[run_id] = run
                return False
            run.lease_until = self.clock() + timedelta(seconds=settings.collection_lease_seconds)
            self.runs[run_id] = run

        content, page = self.adapter.fetch(source.feed, self.state.tenant_id, run.cursor, run.since)

        with self._tx():
            run = self._owned(run_id, worker_id)
            if run is None:
                return False
            source = self._collectable(run.source_id)  # revoked during the request: keep nothing
            evidence_uri, _ = self.state.observations.put_evidence(content, "application/json")
            result = import_listings(
                content,
                "json",
                source,
                tenant_id=self.state.tenant_id,
                run_id=run_id,
                evidence_uri=evidence_uri,
                method=CollectionMethod.PARTNER_FEED,
                source_url=source.feed.url,
                parser_version="partner-feed-1",
            )
            stored = sum(self.state.observations.append_observation(o) for o in result.observations)
            report = sync_listings(self.state, source, [o.listing_id for o in result.observations if o.is_usable])
            run.pages += 1
            run.rows += len(page.listings)
            run.observations_stored += stored
            run.observations_duplicate += len(result.observations) - stored
            run.rows_rejected += len(result.rejected)
            run.rejections = (
                run.rejections + [f"page {run.pages} row {r.row}: {r.reason}"[:300] for r in result.rejected]
            )[:200]
            run.rows_quarantined += len(result.quarantined_rows)
            run.listings_added += report.added
            run.listings_updated += report.updated
            run.listings_skipped = (run.listings_skipped + report.skipped_conflict)[:200]
            run.listings_not_comparable = (run.listings_not_comparable + report.not_comparable)[:200]
            run.watermark = page.watermark or run.watermark
            if page.next_cursor is None:
                self._finish(run, RunStatus.SUCCEEDED, f"{run.pages} page(s)")
                cursor = self.cursors.get(source.source_id, SourceCursor())
                cursor.watermark = run.watermark or cursor.watermark  # moves only after a complete run
                self.cursors[source.source_id] = cursor
                self._audit(worker_id, "collection_succeeded", run, stored=run.observations_stored)
            elif page.next_cursor == run.cursor or run.pages >= settings.collection_max_pages:
                self._finish(run, RunStatus.DEAD_LETTER, "the feed pagination does not end")
                self._audit(worker_id, "collection_dead_letter", run, reason=run.error)
            else:
                run.cursor = page.next_cursor
            self.runs[run_id] = run
            return run.status == RunStatus.RUNNING

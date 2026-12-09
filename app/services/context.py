"""`ServiceContext`: everything a use-case needs, injected. No Streamlit, no globals."""
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Callable, Optional

from app.domain.auth import Principal
from app.services.ports import AnswerGenerator, DocumentLoader, Embedder, ExtractFn, JobQueue, UploadStaging, VectorIndex
from app.storage.factory import Repositories
from app.storage.protocols import TenantDirectory


@dataclass(frozen=True)
class ServiceContext:
    """`tenant_id=None` means the configured default tenant (ADR-012). `reviewer_id` is the audit identity: the
    verified caller (`for_principal`), or in header mode an anonymous per-session id."""

    repos: Repositories
    loader: DocumentLoader
    embedder: Embedder
    index: VectorIndex
    answers: AnswerGenerator
    extract_fn: ExtractFn
    user_id: str = ""
    reviewer_id: str = ""
    tenant_id: Optional[str] = None
    today: Callable[[], date] = date.today
    now: Callable[[], datetime] = datetime.now
    sleep: Callable[[float], None] = time.sleep      # the wait of a rate-limited embedding call (ADR 0015); tests inject a fake
    jobs: Optional[JobQueue] = None                  # background jobs (ADR 0003): both ports are needed to submit one
    staging: Optional[UploadStaging] = None
    job_stale_seconds: int = 900                     # a running job with no heartbeat for this long is `worker_lost`
    job_queue_ttl_seconds: int = 3600                # a job still queued after this long is `expired`
    alert_claim_timeout_seconds: int = 900           # a send claimed this long ago with no outcome is `unknown`
    tenants: Optional[TenantDirectory] = None        # for the scheduled run over every tenant only (ADR 0012)

    def for_user(self, user_id: str) -> "ServiceContext":
        return replace(self, user_id=user_id, reviewer_id=user_id)

    def for_principal(self, principal: Principal) -> "ServiceContext":
        """This context for one verified caller (ADR 0009, 0013). Roles stay with the `Principal`: the adapter checks
        them, because worker jobs and the CLI run use-cases without any."""
        return replace(self, tenant_id=principal.tenant_id, user_id=principal.user_id,
                       reviewer_id=principal.reviewer_id)

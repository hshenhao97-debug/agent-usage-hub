"""Mountable, dependency-injected WorkLedger API. No ambient database or auth fallback."""
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictInt

from .service import IdempotencyConflictError, InvalidRequest, RevisionConflictError, UndoConflictError


class RefreshRequest(BaseModel):
    full: bool = False


class RevisionRequest(BaseModel):
    expected_revision: StrictInt
    idempotency_key: str = Field(min_length=1, max_length=256)


class OverrideRequest(RevisionRequest):
    action: str
    payload: dict[str, Any]


def _call(fn, *args):
    try:
        return fn(*args)
    except RevisionConflictError as exc:
        raise HTTPException(409, dict(error='revision_conflict', current_revision=exc.current_revision,
                                      expected_revision=exc.expected_revision)) from exc
    except (IdempotencyConflictError, UndoConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except InvalidRequest as exc:
        raise HTTPException(422, str(exc)) from exc


def create_work_ledger_router(service, verify_read_auth, verify_write_csrf, verify_evidence_auth=None) -> APIRouter:
    router = APIRouter(prefix='/api/v1/work-ledger', dependencies=[Depends(verify_read_auth)])
    write = [Depends(verify_write_csrf)]

    @router.get('')
    def ledger(start_date: str | None = None, end_date: str | None = None, sector: str | None = None,
               month: str | None = None, search: str | None = None):
        return _call(service.get_ledger, start_date, end_date, sector, month, search)

    @router.get('/items/{work_id}')
    def item(request: Request, work_id: str, start_date: str | None = None, end_date: str | None = None,
             include_evidence: bool = False):
        if include_evidence:
            if verify_evidence_auth is not None:
                verify_evidence_auth(request)
            else:
                opt_in = (request.headers.get('x-work-ledger-evidence') or '').strip().lower()
                if opt_in not in ('1', 'true', 'yes'):
                    raise HTTPException(403, 'L4 evidence access requires explicit authorization')
        try:
            return _call(service.get_work_item_detail, work_id, start_date, end_date, include_evidence)
        except KeyError as exc:
            raise HTTPException(404, 'work item not found') from exc

    @router.get('/overrides')
    def overrides():
        return service.list_overrides()

    @router.post('/refresh', dependencies=write)
    def refresh(body: RefreshRequest):
        return service.refresh(full=body.full)

    @router.post('/overrides', dependencies=write)
    def apply(body: OverrideRequest):
        return _call(service.apply_override, body.action, body.payload, body.expected_revision, body.idempotency_key)

    @router.post('/overrides/{override_id}/undo', dependencies=write)
    def undo(override_id: str, body: RevisionRequest):
        return _call(service.undo_override, override_id, body.expected_revision, body.idempotency_key)

    return router

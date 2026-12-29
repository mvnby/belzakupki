"""A dedicated write-only credential for confirmed public listings from HONOR."""
import hashlib
import hmac
import os

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from belzakupki_db.session import SessionLocal
from worker.manual_page import import_page

router = APIRouter()
MAX_BODY = 256 * 1024


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str
    rows: list[dict[str, str]] = Field(min_length=1, max_length=100)
    preview: bool
    vitebsk_confirmed: bool


def _save(page: Page):
    try:
        with SessionLocal.begin() as session:
            return import_page(session, page.source, page.rows, preview=page.preview)
    except ValueError:
        raise HTTPException(422, "Invalid public listing") from None
    except IntegrityError:
        raise HTTPException(409, "Refresh and check duplicates") from None
    except RuntimeError:
        raise HTTPException(503, "Manual import unavailable") from None


@router.post("/api/v1/manual-page", include_in_schema=False)
async def manual_page(request: Request):
    expected = os.getenv("MANUAL_PAGE_KEY_SHA256", "")
    auth = request.headers.get("authorization", "")
    token = auth.removeprefix("Bearer ")
    if (len(expected) != 64 or not auth.startswith("Bearer ") or len(token) != 64
            or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected)):
        raise HTTPException(401, "Unauthorized")
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415, "Expected JSON")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "Page too large")
        body.extend(chunk)
    try:
        page = Page.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid page") from None
    if not page.vitebsk_confirmed:
        raise HTTPException(422, "Confirm Vitebsk region")
    return await run_in_threadpool(_save, page)

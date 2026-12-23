from contextlib import contextmanager
from importlib import import_module
from typing import Annotated

from django.conf import settings
from django.contrib.auth import get_user
from django.core.exceptions import DisallowedHost
from django.db import connections
from django.http import HttpRequest
from fastapi import FastAPI, HTTPException, Path, Request, Security
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict

from catalog.exercise import in_scope
from catalog.models import Photo, ScanJob

API_PREFIX = "/api/v1"
api = FastAPI(
    title="照片资产治理 API",
    version="1.0.0",
    docs_url=f"{API_PREFIX}/docs",
    openapi_url=f"{API_PREFIX}/openapi.json",
    redoc_url=None,
    swagger_ui_oauth2_redirect_url=None,
)
SessionCookie = Annotated[
    str | None,
    Security(
        APIKeyCookie(
            name=settings.SESSION_COOKIE_NAME,
            description="通过项目的登录页面获取 Django 会话。",
            auto_error=False,
        )
    ),
]
RecordId = Annotated[int, Path(ge=1, le=2**63 - 1)]
DATA_ERRORS = {
    401: {"description": "请先登录"},
    404: {"description": "记录不存在"},
}


class ScanStatus(BaseModel):
    id: int
    status: ScanJob.Status
    label: str
    photos_seen: int
    current_path: str
    hashed_files: int
    duration_ms: int


class PhotoInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    relative_path: str
    filename: str
    size: int
    capture_local: str
    capture_status: Photo.CaptureStatus


@api.middleware("http")
async def validate_host(request: Request, call_next):
    host_request = HttpRequest()
    host_request.META["HTTP_HOST"] = request.headers.get("host", "")
    try:
        host_request.get_host()
    except DisallowedHost:
        return JSONResponse({"detail": "无效的主机名"}, status_code=400)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@contextmanager
def authenticated_request(session_key):
    if not session_key:
        raise HTTPException(status_code=401, detail="请先登录")
    request = HttpRequest()
    session_engine = import_module(settings.SESSION_ENGINE)
    request.session = session_engine.SessionStore(session_key)
    try:
        if not get_user(request).is_authenticated:
            raise HTTPException(status_code=401, detail="请先登录")
        yield
    finally:
        # FastAPI 在线程池里执行同步路由，需在原线程关闭连接。
        connections.close_all()


@api.get(f"{API_PREFIX}/healthz", summary="检查 API 服务")
def api_health() -> dict[str, str]:
    return {"status": "ok"}


@api.get(
    f"{API_PREFIX}/scans/{{scan_id}}", summary="查看扫描进度", responses=DATA_ERRORS
)
def scan_status(scan_id: RecordId, session_key: SessionCookie) -> ScanStatus:
    with authenticated_request(session_key):
        try:
            job = ScanJob.objects.get(pk=scan_id, exercise=False)
        except ScanJob.DoesNotExist as exc:
            raise HTTPException(status_code=404, detail="扫描记录不存在") from exc
        return ScanStatus(id=job.pk, **job.status_data())


@api.get(
    f"{API_PREFIX}/photos/{{photo_id}}", summary="查看照片索引", responses=DATA_ERRORS
)
def photo_info(photo_id: RecordId, session_key: SessionCookie) -> PhotoInfo:
    with authenticated_request(session_key):
        try:
            photo = in_scope(Photo.objects.filter(present=True)).get(pk=photo_id)
        except Photo.DoesNotExist as exc:
            raise HTTPException(status_code=404, detail="照片记录不存在") from exc
        return PhotoInfo.model_validate(photo)

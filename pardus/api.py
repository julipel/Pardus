"""
HTTP API и веб-виджет.

    python -m pardus.serve            # так запускает systemd (проверка конфигурации, без заголовка Server)

POST /chat   {message, session_id?, device?, force_device?}  → ответ (см. ChatResponse)
GET  /health                                                → {"status": "ok"}
GET  /                                                      → демо-страница с виджетом

Защита платного API: лимиты на IP и на сессию (в памяти процесса), суточный бюджет вызовов
модели (общий с ботом, в SQLite), CORS только для ALLOWED_ORIGINS. /docs и /openapi.json выключены.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import ROOT, Settings, get_settings
from .devices import BOTH, COMMON, PARDUS_R, PARDUS_U
from .factory import App, create_app
from .limits import RateLimiter, client_key

log = logging.getLogger("pardus.api")
STATIC = ROOT / "static"
VALID_DEVICES = {PARDUS_R, PARDUS_U, BOTH, COMMON}
MAX_MESSAGE = 1000
_SESSION_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")

RATE_LIMITED = "Слишком много вопросов подряд. Подождите немного и попробуйте снова."


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=MAX_MESSAGE)
    session_id: Optional[str] = Field(None, max_length=128)
    device: Optional[str] = Field(None, max_length=16,
                                  description="pardus-r | pardus-u | both | common — выбранный в виджете аппарат")
    force_device: bool = Field(False, description="true — device выбран кнопкой в ответ на уточнение")


class SourceOut(BaseModel):
    n: int
    label: str
    device: str


class ChatResponse(BaseModel):
    answer: str
    device: Optional[str]
    device_label: str
    needs_device: bool
    device_options: List[dict]
    sources: List[SourceOut]
    from_cache: bool
    response_time_ms: int
    session_id: str
    remember_device: Optional[str] = Field(
        None, description="аппарат, который виджет должен запомнить для следующих вопросов (null — не менять)")


DEVICE_OPTIONS = [
    {"id": PARDUS_R, "label": "Пардус-Р"},
    {"id": PARDUS_U, "label": "Пардус-У"},
    {"id": BOTH, "label": "Сравнить оба"},
]


def _valid_text(s: str) -> bool:
    try:
        s.encode("utf-8")       # одиночные суррогаты (\ud800) раньше давали 500
        return True
    except UnicodeEncodeError:
        return False


def create_api(settings: Settings, app_factory=create_app) -> FastAPI:
    state: dict = {}
    by_client = RateLimiter(settings.rate_per_minute, settings.rate_per_day)
    by_session = RateLimiter(settings.session_per_minute, settings.session_per_day)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        state["app"] = app_factory(settings)
        yield
        state.clear()

    api = FastAPI(title="Пардус — консультант по документации", version="2.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    if settings.allowed_origins:
        api.add_middleware(CORSMiddleware, allow_origins=list(settings.allowed_origins),
                           allow_methods=["POST"], allow_headers=["Content-Type"], max_age=3600)

    @api.exception_handler(RequestValidationError)
    async def _bad_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Без эха ввода: раньше 100 КБ на входе давали 100 КБ в ответе 422.
        fields = sorted({str(e.get("loc", ["?"])[-1]) for e in exc.errors()})
        return JSONResponse({"detail": "Некорректный запрос", "fields": fields}, status_code=422)

    @api.exception_handler(Exception)
    async def _internal(_: Request, exc: Exception) -> JSONResponse:
        log.error("Необработанная ошибка: %s", type(exc).__name__, exc_info=exc)
        return JSONResponse({"detail": "Внутренняя ошибка, попробуйте позже"}, status_code=500)

    def _limited(retry: int) -> JSONResponse:
        return JSONResponse({"detail": RATE_LIMITED}, status_code=429, headers={"Retry-After": str(retry)})

    @api.post("/chat", response_model=ChatResponse)
    async def chat(req: ChatRequest, request: Request):
        message = req.message.strip()
        if not message:
            raise HTTPException(400, "Сообщение не может быть пустым")
        if not _valid_text(message):
            raise HTTPException(400, "Сообщение содержит недопустимые символы")
        if req.device and req.device not in VALID_DEVICES:
            raise HTTPException(400, "Неизвестный аппарат")
        session_id = req.session_id if req.session_id and _SESSION_RE.match(req.session_id) else str(uuid.uuid4())

        ip = request.client.host if request.client else "unknown"
        ok, retry = by_client.allow(f"ip:{client_key(ip)}")       # IPv6 — по сети /64 (Н6)
        if not ok:
            log.warning("Лимит запросов по IP")
            return _limited(retry)
        ok, retry = by_session.allow(f"sid:{session_id}")
        if not ok:
            log.warning("Лимит запросов по сессии")
            return _limited(retry)

        a: App = state["app"]
        forced = req.device if req.force_device else None
        ans = await asyncio.to_thread(a.assistant.answer, message, req.device, forced, "web")

        if not ans.needs_device:
            a.storage.log(
                channel="widget", question=message, user_id=session_id, device=ans.device, answer=ans.text,
                sources=[s.label() for s in ans.sources], from_cache=ans.from_cache,
                response_ms=ans.response_ms, error=ans.error, warning=ans.warning,
            )
        return ChatResponse(
            answer=ans.text,
            device=ans.device,
            device_label=ans.device_label,
            needs_device=ans.needs_device,
            device_options=DEVICE_OPTIONS if ans.needs_device else [],
            sources=[SourceOut(n=s.n, label=s.label(), device=s.device) for s in ans.sources],
            from_cache=ans.from_cache,
            response_time_ms=ans.response_ms,
            session_id=session_id,
            remember_device=ans.remember_device,
        )

    @api.get("/health")
    def health() -> dict:
        # Наружу — только факт работы. Подробности (индекс, модель, кеш) — /stats в боте.
        return {"status": "ok" if "app" in state else "starting"}

    @api.get("/", include_in_schema=False)
    def demo() -> FileResponse:
        return FileResponse(STATIC / "widget.html")

    api.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    return api


app = create_api(get_settings())

"""
HTTP API и веб-виджет.

    uvicorn pardus.api:app --host 127.0.0.1 --port 8000

POST /chat   {message, session_id?, device?}  → ответ (см. ChatResponse)
GET  /health                                  → состояние
GET  /                                        → демо-страница с виджетом
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import ROOT, get_settings
from .devices import BOTH, COMMON, PARDUS_R, PARDUS_U
from .factory import App, create_app

log = logging.getLogger("pardus.api")
STATIC = ROOT / "static"
_state: dict = {}
VALID_DEVICES = {PARDUS_R, PARDUS_U, BOTH, COMMON}


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    _state["app"] = create_app(get_settings())
    yield
    _state.clear()


app = FastAPI(title="Пардус — консультант по документации", version="2.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"])


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=2000)
    session_id: Optional[str] = None
    device: Optional[str] = Field(None, description="pardus-r | pardus-u | both | common — выбранный в виджете аппарат")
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


DEVICE_OPTIONS = [
    {"id": PARDUS_R, "label": "Пардус-Р"},
    {"id": PARDUS_U, "label": "Пардус-У"},
    {"id": BOTH, "label": "Сравнить оба"},
]


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest) -> ChatResponse:
    message = req.message.strip()
    if not message:
        raise HTTPException(400, "Сообщение не может быть пустым")
    if req.device and req.device not in VALID_DEVICES:
        raise HTTPException(400, "Неизвестный аппарат")
    a: App = _state["app"]
    session_id = req.session_id or str(uuid.uuid4())

    forced = req.device if req.force_device else None
    ans = await asyncio.to_thread(a.assistant.answer, message, req.device, forced)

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
    )


@app.get("/health")
def health() -> dict:
    a: App = _state["app"]
    return {
        "status": "ok",
        "chunks": len(a.index.chunks),
        "index": a.index.version,
        "hybrid": a.index.emb is not None,
        "model": a.settings.model_name,
        "cache_size": a.storage.stats()["cache_size"],
    }


@app.get("/", include_in_schema=False)
def demo() -> FileResponse:
    return FileResponse(STATIC / "widget.html")


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

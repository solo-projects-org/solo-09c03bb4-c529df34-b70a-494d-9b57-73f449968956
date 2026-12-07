"""FastAPI 应用入口。

启动：

* 容器内：``uvicorn app.main:app --host 0.0.0.0 --port 8000``（见 Dockerfile）；
* 本地：``SOIL_DB_PATH=./data/soil.db /tmp/soil-venv/bin/uvicorn app.main:app --reload``。

启动时自动建表并幂等写入内置版号字典（MSG-V1=表层，MSG-V2=根层）。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .api_routes import router
from .db import connect, init_schema
from .errors import ApiError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("soil_recheck")


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    try:
        init_schema(conn)
        logger.info("SQLite schema ready at %s", conn.execute("PRAGMA database_list").fetchone()[2])
    finally:
        conn.close()
    yield


app = FastAPI(
    title="墒情站 moisture 语义变更 · 复测单服务",
    version="1.0.0",
    description=(
        "换探头后报文 moisture 由表层含水率改指根层。本服务用 FastAPI + SQLite "
        "导入历史报文（按批保存版号/地块/采样分钟/含水率闭区间），"
        "核算复测单并在批次版号更正时原子重核、标记须撤回。"
        "\n\n核心规则见 `GET /api/health` 与仓库 README。"
    ),
    lifespan=lifespan,
)
app.include_router(router)


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    """根路径直接跳到 Swagger UI，方便试跑。"""
    return RedirectResponse(url="/docs")


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    body = {"error": exc.code, "detail": exc.detail}
    if exc.extra:
        body.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=body)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": f"{type(exc).__name__}: {exc}"},
    )

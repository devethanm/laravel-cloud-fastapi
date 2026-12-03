import asyncio
import json
import os
import platform
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path

import fastapi
import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
SITE = json.loads((BASE_DIR / "site.json").read_text())
CONCURRENT_QUERIES = 10
QUERY_SLEEP_S = 0.05


class Timings(BaseModel):
    request: float | None = None
    db: float | None = None
    cache: float | None = None


class Concurrency(BaseModel):
    queries: int
    each_sleeps_ms: float
    wall_ms: float
    summed_ms: float
    speedup: float


class Status(BaseModel):
    app: str = SITE["repo"]
    framework: str = "FastAPI"
    framework_version: str
    language: str = "python"
    runtime_version: str
    environment: str
    commit: str
    instance: str
    uptime_s: int
    memory_rss_mb: float
    database: str
    cache: str
    timings_ms: Timings
    visits: int | None = None
    errors: list[str] = []
    accent: Concurrency | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Laravel Cloud sets DATABASE_URL and REDIS_URL when you attach a database or cache.
    app.state.pool = None
    app.state.cache = None
    if os.environ.get("DATABASE_URL"):
        app.state.pool = AsyncConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=CONCURRENT_QUERIES, open=False)
        await app.state.pool.open(wait=False)
    if os.environ.get("REDIS_URL"):
        app.state.cache = redis.from_url(os.environ["REDIS_URL"])
    try:
        yield
    finally:
        if app.state.pool:
            await app.state.pool.close()
        if app.state.cache:
            await app.state.cache.aclose()


app = FastAPI(title=SITE["title"], lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
started_at = time.time()
table_ready = False


@app.get("/up", response_class=PlainTextResponse, include_in_schema=False)
async def up() -> str:
    return "OK"


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home(request: Request):
    runtime = f"Python {platform.python_version()} · FastAPI {fastapi.__version__}"
    return page(request, "home", runtime=runtime)


@app.get("/performance", response_class=HTMLResponse, include_in_schema=False)
async def performance(request: Request):
    return page(request, "performance", status=await collect(request))


@app.get("/resources", response_class=HTMLResponse, include_in_schema=False)
async def resources(request: Request):
    return page(request, "resources")


@app.get("/api/status")
async def status(request: Request) -> Status:
    return await collect(request)


def page(request: Request, tab: str, **context):
    return templates.TemplateResponse(request, f"{tab}.html", {
        "site": SITE,
        "tab": tab,
        "static": "/static",
        "env": os.environ.get("LARAVEL_CLOUD_ENV_NAME", "local"),
        "commit": os.environ.get("LARAVEL_CLOUD_COMMIT_SHA", "local")[:7],
        "host": socket.gethostname(),
        **context,
    })


async def collect(request: Request) -> Status:
    begin = time.perf_counter()
    errors: list[str] = []
    pool, cache = request.app.state.pool, request.app.state.cache
    timings = Timings()
    visits = accent = None

    if pool:
        visits, timings.db = await attempt("db", errors, record_visit(pool), (None, None))
        accent = await attempt("gather", errors, concurrent_queries(pool), None)
    if cache:
        timings.cache = await attempt("cache", errors, round_trip(cache), None)

    timings.request = ms(begin)

    return Status(
        framework_version=fastapi.__version__,
        runtime_version=platform.python_version(),
        environment=os.environ.get("LARAVEL_CLOUD_ENV_NAME", "local"),
        commit=os.environ.get("LARAVEL_CLOUD_COMMIT_SHA", "local")[:7],
        instance=socket.gethostname(),
        uptime_s=int(time.time() - started_at),
        memory_rss_mb=rss_mb(),
        database="attached" if pool else "not attached",
        cache="attached" if cache else "not attached",
        timings_ms=timings,
        visits=visits,
        errors=errors,
        accent=accent,
    )


async def record_visit(pool: AsyncConnectionPool) -> tuple[int, float]:
    global table_ready
    async with pool.connection() as conn:
        if not table_ready:
            await conn.execute(
                "create table if not exists visits ("
                "id bigserial primary key, created_at timestamptz not null default now())"
            )
            table_ready = True

        begin = time.perf_counter()
        await conn.execute("insert into visits default values")
        row = await (await conn.execute("select count(*) from visits")).fetchone()

    return row[0], ms(begin)


async def round_trip(cache: redis.Redis) -> float:
    begin = time.perf_counter()
    key = os.environ.get("DEMO_KEY_PREFIX", "fastapi:") + "ping"

    await cache.set(key, time.time_ns(), ex=60)
    await cache.get(key)

    return ms(begin)


async def concurrent_queries(pool: AsyncConnectionPool) -> Concurrency:
    async def one() -> float:
        began = time.perf_counter()
        async with pool.connection() as conn:
            await conn.execute("select pg_sleep(%s)", (QUERY_SLEEP_S,))
        return ms(began)

    begin = time.perf_counter()
    durations = await asyncio.gather(*(one() for _ in range(CONCURRENT_QUERIES)))
    wall = ms(begin)
    summed = round(sum(durations), 2)

    return Concurrency(
        queries=CONCURRENT_QUERIES,
        each_sleeps_ms=QUERY_SLEEP_S * 1000,
        wall_ms=wall,
        summed_ms=summed,
        speedup=round(summed / wall, 2) if wall else 0,
    )


async def attempt(what, errors, awaitable, fallback):
    try:
        return await awaitable
    except Exception as error:
        errors.append(f"{what}: {error}")
        return fallback


def rss_mb() -> float:
    try:
        with open("/proc/self/statm") as statm:
            pages = int(statm.read().split()[1])
        return round(pages * os.sysconf("SC_PAGE_SIZE") / 1048576, 2)
    except OSError:
        return 0.0


def ms(begin: float) -> float:
    return round((time.perf_counter() - begin) * 1000, 2)

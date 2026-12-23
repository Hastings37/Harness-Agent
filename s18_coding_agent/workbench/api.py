from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from .cache import Cache
from .config import WorkbenchSettings
from .database import WorkbenchDatabase
from .git import git, visible_path
from .models import ACTIVE, TERMINAL, Approval, Project, Run, Session, record
from .repository import Repository

logger = logging.getLogger(__name__)


class ProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    path: str = Field(min_length=1, max_length=1000)
    description: str = Field(default="", max_length=1000)


class ProjectEdit(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)


class SessionInput(BaseModel):
    title: str = Field(default="新的编程会话", min_length=1, max_length=120)


class RunInput(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000)
    goal: str = Field(default="", max_length=4000)
    mode: Literal["read", "code", "review"] = "code"


class ApprovalInput(BaseModel):
    approved: bool


bearer = HTTPBearer(auto_error=False)


async def authorize(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
) -> None:
    expected = request.app.state.settings.access_token
    supplied = credentials.credentials if credentials else ""
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, "请输入工作台访问口令")
    # Cookie 不参与鉴权；浏览器不能通过跨站表单发起已认证的写请求。


def repository(request: Request) -> Repository:
    return request.app.state.repository


Repo = Annotated[Repository, Depends(repository)]


async def require(repo: Repository, model, identifier: str):
    async with repo.db.sessions() as session:
        value = await session.get(model, identifier)
        if value is None:
            raise HTTPException(404, "记录不存在")
        return value


def create_app(settings: WorkbenchSettings | None = None) -> FastAPI:
    settings = settings or WorkbenchSettings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database, cache = WorkbenchDatabase(settings.database_url), Cache(settings.redis_url)
        app.state.repository = Repository(database, cache)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            yield
        finally:
            await cache.close()
            await database.close()

    app = FastAPI(
        title="Harness Workbench",
        version="0.2.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id, started = uuid.uuid4().hex, time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("request %s failed", request_id)
            response = JSONResponse(
                {"detail": "服务暂时不可用", "request_id": request_id}, status_code=500
            )
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"
        )
        if request.url.path.startswith("/api/docs"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
                "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
                "img-src 'self' data: https://fastapi.tiangolo.com; frame-ancestors 'none'"
            )
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        logger.info(
            "request=%s method=%s path=%s status=%s ms=%.1f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            (time.monotonic() - started) * 1000,
        )
        return response

    @app.exception_handler(ValueError)
    async def invalid(_request: Request, exception: ValueError):
        return JSONResponse({"detail": str(exception)[:2000]}, status_code=422)

    @app.exception_handler(IntegrityError)
    async def conflict(_request: Request, _exception: IntegrityError):
        return JSONResponse(
            {"detail": "记录冲突：路径已注册，或该会话已有执行中的任务"}, status_code=409
        )

    @app.get("/health/live", include_in_schema=False)
    async def live():
        return {"status": "ok"}

    router = APIRouter(prefix="/api", dependencies=[Depends(authorize)])

    @router.get("/health")
    async def health(repo: Repo):
        async with repo.db.sessions() as session:
            await session.execute(text("SELECT 1"))
        workers = []
        try:
            async for key in repo.cache.client.scan_iter(match="wb:worker:*", count=100):
                value = await repo.cache.get(key)
                if value:
                    workers.append(value)
        except RedisError:
            pass
        return {
            "database": "ok",
            "redis": "ok" if await repo.cache.healthy() else "degraded",
            "workers": len(workers),
        }

    @router.get("/settings")
    async def info():
        return {
            "model": settings.model,
            "evaluator_model": settings.evaluator_model,
            "thinking": settings.thinking,
            "demo": settings.demo,
            "model_configured": bool(settings.api_key) or settings.model_available,
            "repo_roots": [str(p) for p in settings.repo_roots],
            "concurrency": settings.concurrency,
            "token_budget": settings.token_budget,
            "run_timeout": settings.run_timeout,
            "version": "0.2.0",
        }

    @router.get("/projects")
    async def projects(repo: Repo):
        async with repo.db.sessions() as session:
            return [
                record(row)
                for row in (
                    await session.scalars(select(Project).order_by(Project.created_at.desc()))
                ).all()
            ]

    @router.post("/projects", status_code=201)
    async def add_project(value: ProjectInput, repo: Repo):
        path = await asyncio.to_thread(Path(value.path).resolve)
        if not any(path.is_relative_to(root) for root in settings.repo_roots):
            raise HTTPException(403, "仓库不在 WORKBENCH_REPO_ROOTS 允许的目录内")
        if not await asyncio.to_thread(path.is_dir):
            raise ValueError("仓库目录不存在")
        top = (await git(path, "rev-parse", "--show-toplevel")).strip()
        if await asyncio.to_thread(Path(top).resolve) != path:
            raise ValueError("请选择 Git 仓库根目录")
        await git(path, "rev-parse", "--verify", "HEAD")
        async with repo.db.sessions.begin() as session:
            project = Project(**value.model_dump(exclude={"path"}), path=str(path))
            session.add(project)
            await session.flush()
            return record(project)

    @router.patch("/projects/{project_id}")
    async def edit_project(project_id: str, value: ProjectEdit, repo: Repo):
        await require(repo, Project, project_id)
        async with repo.db.sessions.begin() as session:
            await session.execute(
                update(Project).where(Project.id == project_id).values(**value.model_dump())
            )
        return record(await require(repo, Project, project_id))

    @router.delete("/projects/{project_id}", status_code=204)
    async def delete_project(project_id: str, repo: Repo):
        async with repo.db.sessions.begin() as session:
            project = await session.get(Project, project_id)
            if project is None:
                raise HTTPException(404, "项目不存在")
            if await session.scalar(
                select(Session.id).where(Session.project_id == project_id).limit(1)
            ):
                raise HTTPException(409, "项目包含会话与工作区，请保留其执行记录")
            await session.delete(project)

    @router.get("/projects/{project_id}/summary")
    async def project_summary(project_id: str, repo: Repo):
        project = await require(repo, Project, project_id)
        key = f"wb:project:{project_id}:summary"
        cached = await repo.cache.get(key)
        if cached:
            return {**cached, "cached": True}
        value = {
            "branch": (await git(Path(project.path), "branch", "--show-current")).strip(),
            "head": (await git(Path(project.path), "rev-parse", "--short", "HEAD")).strip(),
            "status": await git(Path(project.path), "status", "--short"),
            "cached": False,
        }
        await repo.cache.put(key, value, ttl=15)
        return value

    @router.get("/projects/{project_id}/sessions")
    async def sessions(project_id: str, repo: Repo):
        await require(repo, Project, project_id)
        async with repo.db.sessions() as session:
            return [
                record(row)
                for row in (
                    await session.scalars(
                        select(Session)
                        .where(Session.project_id == project_id)
                        .order_by(Session.created_at.desc())
                    )
                ).all()
            ]

    @router.post("/projects/{project_id}/sessions", status_code=201)
    async def add_session(project_id: str, value: SessionInput, repo: Repo):
        await require(repo, Project, project_id)
        async with repo.db.sessions.begin() as session:
            row = Session(project_id=project_id, title=value.title)
            session.add(row)
            await session.flush()
            return record(row)

    @router.get("/sessions/{session_id}")
    async def session_detail(session_id: str, repo: Repo):
        return record(await require(repo, Session, session_id))

    @router.get("/sessions/{session_id}/runs")
    async def runs(
        session_id: str,
        repo: Repo,
        limit: int = Query(50, ge=1, le=100),
        before: float | None = None,
    ):
        await require(repo, Session, session_id)
        async with repo.db.sessions() as session:
            query = select(Run).where(Run.session_id == session_id)
            if before is not None:
                query = query.where(Run.created_at < before)
            return [
                record(row)
                for row in (
                    await session.scalars(query.order_by(Run.created_at.desc()).limit(limit))
                ).all()
            ]

    @router.post("/sessions/{session_id}/runs", status_code=202)
    async def add_run(
        session_id: str,
        value: RunInput,
        repo: Repo,
        idempotency_key: Annotated[str | None, Header(max_length=100)] = None,
    ):
        if not settings.demo and not settings.api_key and not settings.model_available:
            raise HTTPException(409, "尚未配置 DEEPSEEK_API_KEY；可先启用 WORKBENCH_DEMO")
        async with repo.db.sessions() as session:
            if idempotency_key:
                previous = await session.scalar(
                    select(Run).where(
                        Run.session_id == session_id, Run.idempotency_key == idempotency_key
                    )
                )
                if previous:
                    if (previous.prompt, previous.goal, previous.mode) != (
                        value.prompt,
                        value.goal,
                        value.mode,
                    ):
                        raise HTTPException(409, "同一个幂等键对应的请求内容不同")
                    return record(previous)
        if not await repo.cache.rate_limit("owner"):
            raise HTTPException(429, "提交过于频繁，请稍后重试")
        async with repo.db.sessions.begin() as session:
            row = await session.scalar(
                select(Session).where(Session.id == session_id).with_for_update()
            )
            if row is None:
                raise HTTPException(404, "会话不存在")
            if await session.scalar(
                select(Run.id).where(Run.session_id == session_id, Run.status.in_(ACTIVE)).limit(1)
            ):
                raise HTTPException(409, "该会话已有执行中的任务")
            run = Run(session_id=session_id, **value.model_dump(), idempotency_key=idempotency_key)
            if row.title == "新的编程会话":
                row.title = value.prompt[:35]
            session.add(run)
            await session.flush()
            result = record(run)
        await repo.emit(run.id, "queued", {"mode": run.mode})
        return result

    @router.get("/runs/{run_id}")
    async def run_detail(run_id: str, repo: Repo):
        return record(await require(repo, Run, run_id))

    @router.post("/runs/{run_id}/resume", status_code=202)
    async def resume_run(run_id: str, repo: Repo):
        previous = await require(repo, Run, run_id)
        if previous.status not in {"failed", "interrupted", "incomplete", "cancelled"}:
            raise HTTPException(409, "只能显式继续失败、中断、取消或未完成的任务")
        # 新执行记录对应同一会话、工作区与检查点；历史记录保持不可变。
        value = RunInput(
            prompt="先核查上次执行的工作区与工具证据，再继续任务：\n" + previous.prompt,
            goal=previous.goal,
            mode=previous.mode,
        )
        async with repo.db.sessions.begin() as session:
            await session.scalar(
                select(Session).where(Session.id == previous.session_id).with_for_update()
            )
            if await session.scalar(
                select(Run.id)
                .where(Run.session_id == previous.session_id, Run.status.in_(ACTIVE))
                .limit(1)
            ):
                raise HTTPException(409, "该会话已有执行中的任务")
            row = Run(
                session_id=previous.session_id,
                **value.model_dump(),
                workflow_id=previous.workflow_id,
            )
            session.add(row)
            await session.flush()
            result = record(row)
        await repo.emit(result["id"], "resumed", {"previous_run": run_id})
        return result

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, repo: Repo):
        async with repo.db.sessions.begin() as session:
            run = await session.scalar(select(Run).where(Run.id == run_id).with_for_update())
            if run is None:
                raise HTTPException(404, "任务不存在")
            if run.status not in ACTIVE:
                raise HTTPException(409, "任务已经结束")
            run.cancel_requested = True
            if run.status == "queued":
                run.status, run.finished_at = "cancelled", time.time()
        await repo.emit(run_id, "cancel_requested", {})
        return {"status": "cancel_requested"}

    @router.get("/runs/{run_id}/approvals")
    async def approvals(run_id: str, repo: Repo):
        await require(repo, Run, run_id)
        async with repo.db.sessions() as session:
            return [
                record(row)
                for row in (
                    await session.scalars(
                        select(Approval)
                        .where(Approval.run_id == run_id)
                        .order_by(Approval.created_at)
                    )
                ).all()
            ]

    @router.post("/approvals/{approval_id}")
    async def decide(approval_id: str, value: ApprovalInput, repo: Repo):
        async with repo.db.sessions.begin() as session:
            row = await session.scalar(
                select(Approval).where(Approval.id == approval_id).with_for_update()
            )
            if row is None:
                raise HTTPException(404, "审批不存在")
            run = await session.get(Run, row.run_id)
            if (
                run is None
                or row.status != "pending"
                or row.expires_at <= time.time()
                or run.status not in ACTIVE
                or run.cancel_requested
            ):
                raise HTTPException(409, "审批已处理、过期或任务已结束")
            row.status = "approved" if value.approved else "denied"
            row.decided_at = time.time()
            result = record(row)
        await repo.emit(row.run_id, "approval_decided", {"id": row.id, "status": row.status})
        return result

    @router.get("/runs/{run_id}/events")
    async def events(run_id: str, repo: Repo, after: int = Query(0, ge=0)):
        await require(repo, Run, run_id)
        return await repo.events(run_id, after)

    @router.get("/runs/{run_id}/stream")
    async def stream(
        run_id: str,
        request: Request,
        repo: Repo,
        after: int = Query(0, ge=0),
        last_event_id: Annotated[str | None, Header()] = None,
    ):
        await require(repo, Run, run_id)
        if last_event_id:
            try:
                after = max(after, int(last_event_id))
            except ValueError:
                raise HTTPException(422, "Last-Event-ID 必须是整数") from None

        async def generate():
            cursor = after
            pubsub = None
            try:
                try:
                    pubsub = repo.cache.client.pubsub()
                    await pubsub.subscribe(f"wb:run:{run_id}")
                except RedisError:
                    if pubsub:
                        await pubsub.aclose()
                    pubsub = None
                while not await request.is_disconnected():
                    batch = await repo.events(run_id, cursor)
                    for event in batch:
                        cursor = event["id"]
                        payload = json.dumps(event, ensure_ascii=False)
                        yield f"id: {cursor}\nevent: update\ndata: {payload}\n\n"
                    if len(batch) == 200:
                        continue
                    run = await require(repo, Run, run_id)
                    if run.status in TERMINAL:
                        # 终态写入与终态通知存在极短间隔，补读已提交事件后关闭。
                        for event in await repo.events(run_id, cursor):
                            cursor = event["id"]
                            payload = json.dumps(event, ensure_ascii=False)
                            yield f"id: {cursor}\nevent: update\ndata: {payload}\n\n"
                        yield f"event: done\ndata: {json.dumps({'status': run.status})}\n\n"
                        return
                    yield ": heartbeat\n\n"
                    if pubsub:
                        try:
                            await pubsub.get_message(ignore_subscribe_messages=True, timeout=1)
                        except RedisError:
                            await pubsub.aclose()
                            pubsub = None
                    else:
                        await asyncio.sleep(1)
            finally:
                if pubsub:
                    await pubsub.aclose()

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    @router.get("/runs/{run_id}/patch")
    async def patch(run_id: str, repo: Repo):
        run = await require(repo, Run, run_id)
        return Response(
            run.diff,
            media_type="text/x-diff",
            headers={"Content-Disposition": f'attachment; filename="{run.id}.patch"'},
        )

    async def session_path(session_id: str, repo: Repository) -> Path:
        row = await require(repo, Session, session_id)
        project = await require(repo, Project, row.project_id)
        path = await asyncio.to_thread(Path(row.workspace or project.path).resolve)
        if row.workspace and not path.is_relative_to(settings.data_dir / "worktrees"):
            raise HTTPException(403, "工作区路径无效")
        return path

    @router.get("/sessions/{session_id}/files")
    async def file_list(session_id: str, repo: Repo):
        path = await session_path(session_id, repo)
        names = (
            await git(path, "ls-files", "--cached", "--others", "--exclude-standard")
        ).splitlines()
        return [name for name in dict.fromkeys(names) if visible_path(name)][:3000]

    @router.get("/sessions/{session_id}/file")
    async def file_content(
        session_id: str, repo: Repo, path: str = Query(min_length=1, max_length=1000)
    ):
        root = await session_path(session_id, repo)
        target = await asyncio.to_thread((root / path).resolve)
        if (
            not target.is_relative_to(root)
            or not visible_path(path)
            or not visible_path(str(target.relative_to(root)))
        ):
            raise HTTPException(403, "不可读取该路径")

        def read():
            if not target.is_file():
                raise HTTPException(404, "文件不存在")
            if target.stat().st_size > 250_000:
                raise HTTPException(413, "文件过大，请在本地编辑器打开")
            try:
                return target.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                raise HTTPException(415, "仅支持 UTF-8 文本预览") from None

        return {"path": path, "content": await asyncio.to_thread(read)}

    @router.get("/stats")
    async def stats(repo: Repo):
        async with repo.db.sessions() as session:
            rows = (
                await session.execute(select(Run.status, func.count()).group_by(Run.status))
            ).all()
            statuses = {status: count for status, count in rows}
            usages = (await session.scalars(select(Run.usage))).all()
        return {
            "runs": statuses,
            "total_runs": sum(statuses.values()),
            "tokens": sum(
                value.get("input_tokens", 0) + value.get("output_tokens", 0) for value in usages
            ),
        }

    @router.get("/metrics", include_in_schema=False)
    async def metrics(repo: Repo):
        value = await stats(repo)
        lines = ["# HELP workbench_runs Runs by state", "# TYPE workbench_runs gauge"]
        lines.extend(
            f'workbench_runs{{status="{status}"}} {count}'
            for status, count in value["runs"].items()
        )
        lines.append(f"workbench_recorded_tokens {value['tokens']}")
        return Response("\n".join(lines) + "\n", media_type="text/plain")

    app.include_router(router)
    static = Path(__file__).parent / "static"
    if static.is_dir():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def index():
        if (static / "index.html").is_file():
            return FileResponse(static / "index.html")
        return JSONResponse(
            {
                "message": "前端尚未构建，请在 workbench/ui 执行 npm ci && npm run build",
                "docs": "/api/docs",
            }
        )

    return app

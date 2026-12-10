import asyncio
import json
import logging
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from functools import wraps
from inspect import signature
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import APP_DIR, get_settings
from app.database import (
    GenerationRepository,
    InvalidCredentialsError,
    UsernameExistsError,
)
from app.llm_client import LLMConfigurationError, LLMResponseError
from app.live_repository import LiveRepository
from app.live_routes import install_live_routes
from app.models import (
    AgentUpdateRequest,
    GenerateRequest,
    GenerateResponse,
    HistoryListResponse,
    LoginRequest,
    PackDetail,
    PackVersion,
    ProfileUpdateRequest,
    RegisterRequest,
    RulesStatus,
    SpeechExportRequest,
    UserProfile,
)
from app.services.generator import DebateGeneratorService
from app.skills.debate_rules import DebateRulesSkill
from app.tos_repository import PackOperationBusyError, TosGenerationRepository
from app.tos_credentials import VefaasRoleCredentials

SESSION_COOKIE = "debate_buddy_session"
settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

rules_skill = DebateRulesSkill(settings)
generator_service = DebateGeneratorService(settings, rules_skill)


def build_generation_repository():
    if settings.storage_backend == "tos":
        if not settings.tos_ready:
            raise RuntimeError(
                "TOS storage requires TOS_BUCKET, TOS_ENDPOINT, TOS_REGION and "
                "either static credentials or TOS_AUTH_MODE=iam."
            )
        provider = (
            VefaasRoleCredentials(trusted_runtime=settings.vefaas_runtime)
            if settings.effective_tos_auth_mode == "iam"
            else None
        )
        return TosGenerationRepository(
            access_key=settings.byteplus_ak,
            secret_key=settings.byteplus_sk,
            session_token=settings.byteplus_session_token,
            credentials_provider=provider,
            endpoint=settings.tos_endpoint,
            region=settings.tos_region,
            bucket=settings.tos_bucket,
            prefix=settings.tos_prefix,
            retention_days=settings.data_retention_days,
        )
    if settings.storage_backend == "disabled" or not settings.enable_local_history:
        return None
    return GenerationRepository(settings.database_path, settings.data_retention_days)


generation_repository = build_generation_repository()
live_repository = LiveRepository(generation_repository) if generation_repository else None
live_storage_ready = False
storage_ready = False
storage_error: Optional[str] = None
active_pack_operations = set()
storage_initialization_lock: Optional[asyncio.Lock] = None


def storage_credentials_provider():
    if isinstance(generation_repository, TosGenerationRepository):
        return generation_repository.credentials_provider
    return None


def storage_available(request: Optional[Request] = None) -> bool:
    provider = storage_credentials_provider()
    return storage_ready and (
        provider is None
        or (
            provider.available
            and (
                request is None
                or getattr(request.state, "tos_credentials_ready", False)
            )
        )
    )


@contextmanager
def pack_operation(user_id: str, generation_id: str):
    """Reject overlapping writes to one pack without blocking other projects."""
    key = (user_id, generation_id)
    if key in active_pack_operations:
        raise HTTPException(
            409, "This pack is being updated. Wait for it to finish and try again."
        )
    active_pack_operations.add(key)
    try:
        yield
    finally:
        active_pack_operations.discard(key)


def protect_pack_mutation(endpoint):
    endpoint_signature = signature(endpoint)

    @wraps(endpoint)
    async def protected(*args, **kwargs):
        values = endpoint_signature.bind(*args, **kwargs).arguments
        repository, user = require_history(values["request"])
        async with guarded_pack_operation(repository, user.user_id, values["generation_id"]):
            return await endpoint(*args, **kwargs)

    return protected


@asynccontextmanager
async def guarded_pack_operation(repository, user_id: str, generation_id: str):
    with pack_operation(user_id, generation_id):
        if isinstance(repository, TosGenerationRepository):
            try:
                async with repository.pack_operation(user_id, generation_id):
                    yield
            except PackOperationBusyError as exc:
                raise HTTPException(409, str(exc)) from exc
        else:
            yield


def mark_storage_unavailable(exc: Exception) -> None:
    global storage_ready, storage_error
    storage_ready = False
    storage_error = type(exc).__name__


async def periodic_storage_cleanup() -> None:
    if generation_repository is None:
        return
    interval_seconds = settings.database_cleanup_interval_hours * 60 * 60
    while True:
        await asyncio.sleep(interval_seconds if storage_available() else 60)
        provider = storage_credentials_provider()
        if provider is not None and not provider.available:
            continue  # An idle Web function has no documented credential refresh API.
        try:
            if not storage_ready:
                await initialize_storage()
                continue
            deleted = await generation_repository.cleanup()
            if deleted:
                logger.info("Deleted %s expired debate packs", deleted)
        except Exception as exc:
            mark_storage_unavailable(exc)
            logger.exception("Scheduled storage cleanup failed")


async def initialize_storage() -> bool:
    global storage_error, storage_initialization_lock
    provider = storage_credentials_provider()
    if provider is not None and not provider.available:
        if not storage_ready:
            # A normal cold start: credentials arrive with the first platform request.
            storage_error = "TosCredentialsUnavailable"
        return False
    # Python 3.9 binds locks at creation; construct it on the running server loop.
    if storage_initialization_lock is None:
        storage_initialization_lock = asyncio.Lock()
    async with storage_initialization_lock:
        if provider is not None and storage_ready and live_storage_ready:
            return True
        return await _initialize_storage()


async def _initialize_storage() -> bool:
    global storage_ready, storage_error, live_storage_ready
    if generation_repository is None:
        storage_ready = False
        storage_error = None
        return False
    try:
        await generation_repository.initialize()
        try:
            await live_repository.initialize()
            live_storage_ready = True
        except Exception:
            live_storage_ready = False
            logger.exception("Permanent live summary storage initialization failed")
        deleted = await generation_repository.cleanup()
    except Exception as exc:
        mark_storage_unavailable(exc)
        logger.exception(
            "%s storage initialization failed; continuing in degraded mode",
            settings.storage_backend.upper(),
        )
        return False
    storage_ready = True
    storage_error = None
    logger.info(
        "%s storage ready; deleted %s expired packs",
        settings.storage_backend.upper(),
        deleted,
    )
    return True


@asynccontextmanager
async def lifespan(_: FastAPI):
    cleanup_task = None
    if generation_repository is not None:
        await initialize_storage()
        if storage_credentials_provider() is not None and not storage_ready:
            logger.info("TOS IAM storage awaits credentials from a veFaaS request")
        cleanup_task = asyncio.create_task(periodic_storage_cleanup())
    else:
        logger.info("Profile and history storage is disabled")
    try:
        status = await rules_skill.load()
        logger.info(
            "Debate rules loaded from %s (%s characters)",
            status.source,
            status.character_count,
        )
    except Exception as exc:
        logger.warning("Initial debate rules load failed: %s", type(exc).__name__)
    try:
        yield
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task


app = FastAPI(title=settings.app_name, version="2.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")


@app.middleware("http")
async def user_session(request: Request, call_next):
    provider = storage_credentials_provider()
    scope = provider.bind(request.headers) if provider is not None else nullcontext(True)
    with scope as ready:
        request.state.tos_credentials_ready = ready
        if provider is not None and ready and (not storage_ready or not live_storage_ready):
            await initialize_storage()
        return await handle_user_session(request, call_next)


async def handle_user_session(request: Request, call_next):
    if (
        generation_repository is not None
        and storage_available(request)
        and not request.url.path.startswith("/static/")
    ):
        try:
            token = request.cookies.get(SESSION_COOKIE, "")
            profile = await generation_repository.resolve_session(token)
            if profile is None:
                profile, token = await generation_repository.create_guest_session()
            request.state.user = profile
            request.state.session_token = token
        except Exception as exc:
            mark_storage_unavailable(exc)
            logger.exception("Storage session handling failed; entering degraded mode")
    response = await call_next(request)
    token = getattr(request.state, "session_token", None)
    if token and token != request.cookies.get(SESSION_COOKIE):
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=360 * 24 * 60 * 60,
            httponly=True,
            secure=settings.app_env == "production",
            samesite="lax",
        )
    return response


def require_history(request: Request):
    if generation_repository is None or not storage_available(request):
        raise HTTPException(
            status_code=503,
            detail=(
                "Profiles and history are disabled in this deployment."
                if generation_repository is None
                else "Profiles and history are temporarily unavailable."
            ),
        )
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(
            status_code=503,
            detail="Profiles and history are temporarily unavailable.",
        )
    return generation_repository, user


def progress_stream(
    runner: Callable[
        [Callable[[str, int, str, Optional[List[Dict[str, str]]]], None]],
        Awaitable[Any],
    ],
) -> StreamingResponse:
    queue: asyncio.Queue = asyncio.Queue()

    def progress(
        step: str,
        percent: int,
        message: str = "",
        resources: Optional[List[Dict[str, str]]] = None,
    ) -> None:
        queue.put_nowait(
            {
                "type": "progress",
                "step": step,
                "progress": percent,
                "message": message,
                "resources": resources or [],
            }
        )

    async def execute() -> None:
        try:
            result = await runner(progress)
            if hasattr(result, "model_dump"):
                result = result.model_dump(mode="json")
            await queue.put({"type": "result", "result": result})
        except asyncio.CancelledError:
            logger.info("Streaming generation was cancelled by the client")
            raise
        except (LLMConfigurationError, LLMResponseError) as exc:
            await queue.put({"type": "error", "error": str(exc)})
        except HTTPException as exc:
            await queue.put({"type": "error", "error": str(exc.detail)})
        except Exception:
            logger.exception("Streaming generation failed")
            await queue.put(
                {
                    "type": "error",
                    "error": "Generation failed. Check the server logs and try again.",
                }
            )
        finally:
            await queue.put(None)

    async def stream():
        worker = asyncio.create_task(execute())
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            if not worker.done():
                worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    return StreamingResponse(
        stream(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


install_live_routes(
    app, settings, require_history,
    lambda: (live_repository, live_storage_ready and storage_ready),
)


@app.get("/live", response_class=HTMLResponse)
async def live_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request=request, name="live.html", context={})


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "app_name": settings.app_name,
            "webpage_timeout_seconds": settings.webpage_timeout_seconds,
        },
    )


@app.get("/api/health")
async def health(request: Request = None) -> dict[str, object]:
    stored_generations = None
    if generation_repository is not None and storage_available(request):
        try:
            stored_generations = await generation_repository.count()
        except Exception as exc:
            mark_storage_unavailable(exc)
            logger.exception("Storage health check failed")
    ready = storage_available(request)
    provider = storage_credentials_provider()
    return {
        "status": (
            "degraded"
            if generation_repository is not None and not ready
            else "ok"
        ),
        "app": settings.app_name,
        "llm_configured": settings.llm_ready,
        "pack_format": "compact-v1",
        "refine_mode": "section-patch",
        "rules_loaded": rules_skill.status.loaded,
        "history_enabled": generation_repository is not None,
        "storage_ready": ready,
        "storage_error": (
            "TosCredentialsUnavailable"
            if provider is not None and not ready and not provider.available
            else storage_error
        ),
        "tos_auth_mode": (
            settings.effective_tos_auth_mode
            if isinstance(generation_repository, TosGenerationRepository)
            else None
        ),
        "storage_backend": (
            settings.storage_backend
            if generation_repository is not None
            else "disabled"
        ),
        "database_ready": (
            settings.database_path.exists()
            if generation_repository is not None
            and ready
            and settings.storage_backend == "sqlite"
            else False
        ),
        "stored_generations": stored_generations,
        "data_retention_days": settings.data_retention_days,
    }


@app.get("/api/rules/status", response_model=RulesStatus)
async def rules_status() -> RulesStatus:
    if not rules_skill.status.loaded:
        await rules_skill.load()
    return rules_skill.status


@app.post("/api/rules/refresh", response_model=RulesStatus)
async def refresh_rules() -> RulesStatus:
    return await rules_skill.load(force_refresh=True)


@app.get("/api/auth/me", response_model=UserProfile)
async def get_profile(request: Request) -> UserProfile:
    _, user = require_history(request)
    return user


@app.post("/api/auth/register", response_model=UserProfile)
async def register(payload: RegisterRequest, request: Request) -> UserProfile:
    repository, user = require_history(request)
    try:
        profile, token = await repository.register(
            user.user_id,
            payload.username,
            payload.password,
            payload.nickname,
        )
    except UsernameExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    request.state.user = profile
    request.state.session_token = token
    return profile


@app.post("/api/auth/login", response_model=UserProfile)
async def login(payload: LoginRequest, request: Request) -> UserProfile:
    repository, _ = require_history(request)
    try:
        profile, token = await repository.login(payload.username, payload.password)
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    request.state.user = profile
    request.state.session_token = token
    return profile


@app.post("/api/auth/logout", response_model=UserProfile)
async def logout(request: Request) -> UserProfile:
    repository, _ = require_history(request)
    old_token = request.cookies.get(SESSION_COOKIE, "")
    if old_token:
        await repository.revoke_session(old_token)
    profile, token = await repository.create_guest_session()
    request.state.user = profile
    request.state.session_token = token
    return profile


@app.patch("/api/profile", response_model=UserProfile)
async def update_profile(
    payload: ProfileUpdateRequest, request: Request
) -> UserProfile:
    repository, user = require_history(request)
    profile = await repository.update_profile(user.user_id, payload.nickname)
    request.state.user = profile
    return profile


@app.post("/api/generate", response_model=GenerateResponse)
async def generate(payload: GenerateRequest, request: Request) -> GenerateResponse:
    try:
        response = await generator_service.generate(payload)
        if generation_repository is not None and storage_available(request):
            try:
                user = request.state.user
                await generation_repository.save(user.user_id, payload, response)
            except Exception as exc:
                mark_storage_unavailable(exc)
                logger.exception("Could not save generated debate pack")
        return response
    except LLMConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LLMResponseError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Debate pack generation failed")
        raise HTTPException(
            status_code=500,
            detail="Generation failed. Check the server logs and try again.",
        ) from exc


@app.post("/api/generate/stream")
async def generate_stream(
    payload: GenerateRequest, request: Request
) -> StreamingResponse:
    user = getattr(request.state, "user", None)

    async def run(progress):
        response = await generator_service.generate(payload, progress)
        if generation_repository is not None and storage_ready and user is not None:
            try:
                await generation_repository.save(user.user_id, payload, response)
            except Exception as exc:
                mark_storage_unavailable(exc)
                logger.exception("Could not save generated debate pack")
        return response

    return progress_stream(run)


@app.get("/api/history", response_model=HistoryListResponse)
async def list_history(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    sort: str = Query(default="desc", pattern="^(asc|desc)$"),
    q: str = Query(default="", max_length=200),
) -> HistoryListResponse:
    repository, user = require_history(request)
    return await repository.list(
        user.user_id, limit=limit, offset=offset, sort=sort, query=q
    )


@app.get("/api/history/{generation_id}", response_model=PackDetail)
async def get_history(generation_id: str, request: Request) -> PackDetail:
    repository, user = require_history(request)
    pack = await repository.get(user.user_id, generation_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="Debate pack not found or expired.")
    pack.latest.markdown_result = generator_service.markdown.export(pack.latest.structured_result)
    return pack


@app.delete("/api/history/{generation_id}")
@protect_pack_mutation
async def delete_history(generation_id: str, request: Request) -> dict[str, bool]:
    repository, user = require_history(request)
    deleted = await repository.delete(user.user_id, generation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Debate pack not found or expired.")
    return {"deleted": True}


@app.post(
    "/api/history/{generation_id}/agent",
    response_model=PackDetail,
)
@protect_pack_mutation
async def update_history_with_agent(
    generation_id: str,
    payload: AgentUpdateRequest,
    request: Request,
) -> PackDetail:
    repository, user = require_history(request)
    pack = await repository.get(user.user_id, generation_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="Debate pack not found or expired.")
    try:
        latest = await generator_service.update_pack(pack, payload.message, sections=payload.sections)
        updated = await repository.update_latest(
            user.user_id, generation_id, latest, payload.message
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Debate pack not found.")
        result = await repository.get(user.user_id, generation_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Debate pack not found.")
        return result
    except LLMConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LLMResponseError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/history/{generation_id}/agent/stream")
async def update_history_with_agent_stream(
    generation_id: str,
    payload: AgentUpdateRequest,
    request: Request,
) -> StreamingResponse:
    repository, user = require_history(request)
    pack = await repository.get(user.user_id, generation_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="Debate pack not found or expired.")

    async def run(progress):
        async with guarded_pack_operation(repository, user.user_id, generation_id):
            current_pack = await repository.get(user.user_id, generation_id)
            if current_pack is None:
                raise HTTPException(404, "Debate pack no longer exists.")
            latest = await generator_service.update_pack(
                current_pack, payload.message, progress, sections=payload.sections
            )
            updated = await repository.update_latest(
                user.user_id, generation_id, latest, payload.message
            )
            if not updated:
                raise HTTPException(404, "Debate pack no longer exists.")
            result = await repository.get(user.user_id, generation_id)
            if result is None:
                raise HTTPException(404, "Debate pack no longer exists.")
            return result

    return progress_stream(run)


@app.post("/api/pack/speech")
async def export_unsaved_speech(payload: SpeechExportRequest):
    if payload.pack is None:
        raise HTTPException(400, "Please provide a pack.")
    try:
        return await generator_service.export_speech(payload.pack, payload.role.value, payload.sections)
    except (LLMConfigurationError, LLMResponseError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/history/{generation_id}/speech")
async def export_saved_speech(generation_id: str, payload: SpeechExportRequest, request: Request):
    repository, user = require_history(request)
    pack = await repository.get(user.user_id, generation_id)
    if pack is None:
        raise HTTPException(404, "Debate pack not found.")
    try:
        return await generator_service.export_speech(pack.latest.structured_result, payload.role.value, payload.sections)
    except (LLMConfigurationError, LLMResponseError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/audio/transcribe")
async def transcribe_input(request: Request, language: str = Query("zh", pattern="^(zh|en)$")):
    from app.services.live import transcribe_audio
    if not settings.asr_ready:
        raise HTTPException(503, "ASR is not configured.")
    audio = bytearray()
    async for chunk in request.stream():
        audio.extend(chunk)
        if len(audio) > 1_000_000:
            raise HTTPException(413, "Audio is too large; record at most 25 seconds.")
    if len(audio) < 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        raise HTTPException(400, "Please provide WAV audio.")
    try:
        return {"text": await transcribe_audio(settings, bytes(audio), language)}
    except LLMResponseError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post(
    "/api/history/{generation_id}/versions",
    response_model=PackVersion,
)
@protect_pack_mutation
async def save_history_version(generation_id: str, request: Request) -> PackVersion:
    repository, user = require_history(request)
    version = await repository.save_version(user.user_id, generation_id)
    if version is None:
        raise HTTPException(status_code=404, detail="Debate pack not found or expired.")
    return version


@app.post(
    "/api/history/{generation_id}/versions/{version_id}/restore",
    response_model=PackDetail,
)
@protect_pack_mutation
async def restore_history_version(
    generation_id: str, version_id: str, request: Request
) -> PackDetail:
    repository, user = require_history(request)
    pack = await repository.restore_version(user.user_id, generation_id, version_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="Version not found.")
    pack.latest.markdown_result = generator_service.markdown.export(pack.latest.structured_result)
    return pack

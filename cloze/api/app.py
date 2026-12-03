"""FastAPI 앱 조립. 실행: uv run uvicorn --factory cloze.api.app:create_app --reload

import만으로 설정을 읽지 않도록 모듈 수준 app을 두지 않는다.
필수 설정이 없는 CI에서도 테스트가 이 모듈을 import할 수 있어야 한다.

API 라우터는 정적 파일 마운트보다 먼저 등록한다. 마운트가 "/" 아래를 모두 가져가기 때문이다.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from cloze.api import attempts, auth, blank_sets, documents, errors
from cloze.config import Settings, load_settings
from cloze.infra.db import make_engine, make_sessionmaker
from cloze.infra.storage import LocalStorage

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# 모든 응답에 붙이는 보안 헤더(OWASP A02). 웹 페이지와 API가 한 주소라 한곳에서 붙인다.
# - frame-ancestors·X-Frame-Options: 다른 사이트가 iframe으로 감싸 누르게 하는 클릭재킹을 막는다.
# - style-src 'unsafe-inline': Svelte의 style: 지시어(BlankPage의 칸 위치)가 style 속성을 쓴다.
# - img-src data: blob:: 지금은 쓰지 않지만 브라우저가 만드는 미리보기 주소를 막지 않으려고 둔다.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


async def _add_security_headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


# [가설] multipart 경계·필드 헤더·preset 몫. 파일 한도 위로 이만큼만 더 받는다.
MULTIPART_SLACK_BYTES = 64 * 1024


def _reject_upload_early(request: Request, limit: int) -> Response | None:
    """업로드 본문을 읽기 전에 거절할 응답. FastAPI는 multipart 본문을 다 받은 뒤에
    의존성(current_user)을 풀기 때문에, 쿠키 서명과 크기는 여기서 먼저 본다.
    사용자·session_version 확인은 그대로 current_user가 한다."""
    # url.path에는 root_path(--root-path로 띄운 접두사)가 붙어 있어 떼고 비교한다.
    path = request.url.path.removeprefix(request.scope.get("root_path", ""))
    if request.method != "POST" or path != "/documents":
        return None
    if auth.signed_session(request) is None:
        return errors.error_response("unauthorized", "로그인이 필요해요.")
    length = request.headers.get("content-length", "")
    # 길이를 모르는(chunked) 본문은 크기를 미리 볼 수 없어 받지 않는다.
    # 브라우저 FormData 업로드는 늘 보낸다.
    if not length.isdigit():
        return errors.error_response("invalid_request", "요청 형식이 올바르지 않아요.")
    if int(length) > limit:
        return errors.error_response("file_too_large", "파일이 너무 커요.")
    return None


def _signing_keys(settings: Settings) -> tuple[bytes, bytes]:
    # 짧거나 빈 키, 문서에 적힌 예시 값으로는 누구나 세션 쿠키를 위조할 수 있다.
    if settings.session_secret is None or len(settings.session_secret.get_secret_value()) < 32:
        raise RuntimeError("CLOZE_SESSION_SECRET이 없거나 32자보다 짧다. .env.example을 본다.")
    # 이미지 주소 서명 키도 같은 이유로 확인한다. 세션 키와 같으면 하나가 새면 둘 다 위조된다.
    image_key = settings.image_signing_key
    if image_key is None or len(image_key.get_secret_value()) < 32:
        raise RuntimeError("CLOZE_IMAGE_SIGNING_KEY가 없거나 32자보다 짧다. .env.example을 본다.")
    if image_key.get_secret_value() == settings.session_secret.get_secret_value():
        raise RuntimeError("CLOZE_IMAGE_SIGNING_KEY는 CLOZE_SESSION_SECRET과 달라야 한다.")
    return (
        settings.session_secret.get_secret_value().encode(),
        image_key.get_secret_value().encode(),
    )


def _install_middleware(app: FastAPI, settings: Settings) -> None:
    origin = settings.public_origin.rstrip("/")

    # 나중에 등록한 미들웨어가 바깥에서 먼저 돈다. Origin 검사가 먼저 돌도록 이것을 먼저 등록한다.
    upload_limit = settings.upload_max_bytes + MULTIPART_SLACK_BYTES

    @app.middleware("http")
    async def check_upload(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rejected = _reject_upload_early(request, upload_limit)
        return rejected if rejected is not None else await call_next(request)

    @app.middleware("http")
    async def check_origin(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # 상태를 바꾸는 요청은 자기 주소에서 온 것만 받는다.
        # Origin이 없어도 거절한다(데이터 계약 2절).
        if request.method in UNSAFE_METHODS and request.headers.get("origin") != origin:
            return errors.error_response("forbidden_origin", "다른 곳에서 보낸 요청은 받지 않아요.")
        return await call_next(request)

    # 가장 나중에 등록해 가장 바깥에서 돈다. 위 미들웨어가 바로 돌려보낸 오류 응답에도 붙는다.
    app.middleware("http")(_add_security_headers)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    session_secret, image_signing_key = _signing_keys(settings)
    engine = make_engine(settings)  # 연결은 첫 요청 때 맺는다

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    # API 문서(/docs·/redoc·/openapi.json)는 공개 주소에서 열지 않는다
    # (OWASP A02, 엔드포인트 목록 노출). 계약은 docs/api.md가 기준이다.
    app = FastAPI(title="cloze", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.session_secret = session_secret
    app.state.image_signing_key = image_signing_key
    app.state.storage = LocalStorage(settings.storage_dir)
    app.state.sessions = make_sessionmaker(engine)
    errors.install(app)
    _install_middleware(app, settings)

    # 라우터는 여기에 추가한다(마운트보다 앞).
    auth.install(app, settings)
    app.include_router(documents.router)
    app.include_router(blank_sets.router)
    app.include_router(attempts.router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        # 프로세스가 요청을 받는지만 본다(DB·Redis는 보지 않는다). compose 상태 확인과
        # Tailscale Serve·Funnel 접속 확인(#83)에 쓴다.
        return {"status": "ok"}

    if settings.static_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.static_dir, html=True), name="frontend")
    return app

# PDF 빈칸 학습 서비스

수업 PDF를 올리면 중요한 단어를 가려 빈칸 문제로 만들어 주는 서비스.

브랜치·커밋·PR·완료 기준 같은 팀 작업 방식은 [작업 규칙](CONTRIBUTING.md)에 있다.

## 설계 문서

| 문서 | 담는 것 | 담당 |
|---|---|---|
| [아키텍처 정의서](docs/architecture.md) | 부품과 연결, 확정된 결정의 요약, 처리 흐름 | 공동 |
| [아키텍처 결정 기록(ADR)](docs/decisions/) | 결정마다 배경·검토한 선택지·결과 | 결정한 사람 |
| [상세 설계 — 데이터 계약](docs/design/data-contract.md) | core 데이터 모양, API 요청·응답, 오류 코드, 테이블 필드 | 공동 |
| [상세 설계 — PDF 처리·좌표 추출](docs/design/pdf-extraction.md) | 렌더링, 좌표 규약, 폰트 필드, OCR 경로 | PDF 처리 |
| [상세 설계 — 단어 선택·자료 분석·품질 게이트](docs/design/selection-and-quality-gate.md) | 자동 모드 분석, 품질 게이트 기준과 보정 절차, LLM 출력 검증, 프롬프트 입력 형식, 운영 지표 | LLM·검증 |
| [상세 설계 — 채점·입력칸 표시](docs/design/grading-and-overlay.md) | 채점 판정 순서, 정답 공개·다시 풀기 기록, 입력칸 글자 크기·색과 입력 규칙 | 서버·워커, 프론트 |
| [상세 설계 — 신뢰성](docs/design/reliability.md) | 실패 담당, 재시도 층, 시간 설정, 멱등성, 한도 | 서버·워커 |
| [이슈 해설서](docs/이슈-해설서.md) | 초기 이슈(#12~#61, 11월 기준)마다 왜 필요한지·지금 상태·할 일 풀이·확인 방법, 구현 후 부품 사이 데이터 흐름 그림 | 공동 |

## 문서 규칙

1. **한 사실은 한 곳에만 쓴다.** 숫자·절차·필드 목록은 한 문서에만 두고, 다른 문서는 요약 한 줄과 링크만 둔다.
2. **어디에 쓰나:** 한 모듈 안의 동작은 그 모듈 문서에, 여러 모듈에 걸친 규칙은 주제 문서(데이터 계약, 신뢰성)에 쓴다. 결정의 "왜"는 ADR에 쓴다.
3. **새 파일은 새 담당 영역이 생겼을 때만** 만든다. 그 밖에는 기존 문서에 절을 추가한다.
4. **구현되면 코드가 기준이다.** 데이터 모양은 pydantic 모델과 FastAPI가 만드는 OpenAPI 문서가, 한도 값은 설정 파일이 기준이 된다. 그때 문서의 해당 표는 지우고 코드로 링크한다. 상세 설계서는 구현이 진행될수록 줄어드는 것이 정상이다.
5. **ADR은 고치지 않는다.** 결정이 바뀌면 새 ADR을 쓰고, 옛 ADR의 상태를 "대체됨(ADR-번호)"으로 바꾼다. 새 ADR에는 "관련 드라이버" 절을 두고 [아키텍처 정의서 0장](docs/architecture.md#0-아키텍처-드라이버와-품질-목표)의 ID(D1~D8)를 적는다.
6. 문서를 추가하거나 지우면 위 표도 함께 고친다.

## 개발 환경

Python 버전과 라이브러리 버전은 팀 전체가 같게 쓴다. `uv`가 `.python-version`(3.13)과 `uv.lock`을 보고 똑같이 맞춰 준다.

1. [uv](https://docs.astral.sh/uv/) 설치
2. `uv sync` — Python 3.13이 없으면 uv가 받아 오고, 잠금 파일 그대로 의존성을 설치한다
3. `.env.example`을 복사해 `.env`를 만들고 값을 채운다(`.env`는 커밋하지 않는다)

| 명령 | 하는 일 | CI에서도 실행 |
|---|---|---|
| `uv run ruff check .` | 린트(순환 복잡도 10 초과도 실패) | 예 |
| `uv run ruff format .` | 자동 포맷(CI는 `--check`로 확인만) | 예 |
| `uv run mypy cloze tests` | 타입 검사(strict) | 예 |
| `uv run bandit -r cloze -q` | 보안 취약점 검사 | 예 |
| `uv run pytest` | 테스트 | 예 |

PR을 올리면 CI(`.github/workflows/ci.yml`)가 위 다섯 가지와 마이그레이션(`uv run alembic upgrade head`), 프론트 빌드(`frontend/`에서 `npm ci`·`npm run build`)를 실행한다. 모두 통과해야 머지한다. 의존성을 추가할 때는 `uv add <패키지>`로 넣어 `uv.lock`도 함께 커밋한다.

### API 키 없이 시연 결과 재현

같은 커밋과 `uv.lock`에서 같은 PDF를 두 번 처리하고, 페이지 JSON과 가림 WebP가 바이트 단위로 같은지 확인한다. 아래 PowerShell 예시에서 `$pdf`는 레포 밖에 보관한 시연 자료 경로다. 출력 디렉터리는 비어 있는 경로를 사용한다.

```powershell
uv run --locked python -m cloze.cli pipeline $pdf --rule-only --dump-stages --seed 0 --density 5 --out out/demo-a
uv run --locked python -m cloze.cli pipeline $pdf --rule-only --dump-stages --seed 0 --density 5 --out out/demo-b
$first = Get-ChildItem out/demo-a -File | Select-Object Name, @{Name='SHA256';Expression={(Get-FileHash -LiteralPath $_.FullName).Hash}}
$second = Get-ChildItem out/demo-b -File | Select-Object Name, @{Name='SHA256';Expression={(Get-FileHash -LiteralPath $_.FullName).Hash}}
Compare-Object $first $second -Property Name,SHA256
```

비교 결과가 비어 있으면 모든 결과 파일이 같다. 결과 JSON의 `selection.source`는 처리 경로를 보여 주고, `selection.attempts`는 Gemini 선택 시도 횟수를 보여 준다. 가림이 있는 학습 페이지와 표지처럼 빈칸이 없는 페이지를 하나씩 보여 준다. 이 절차는 PDF 처리와 이미지 재현을 확인한다. 발표 기기에서의 업로드·워커·채점 리허설은 [시연 기기 점검](https://github.com/best-vibing/cloze/issues/83)과 [발표 리허설](https://github.com/best-vibing/cloze/issues/61)을 따른다.

### API 서버

```
uv run uvicorn --factory cloze.api.app:create_app --loop asyncio:SelectorEventLoop --reload
# API 목록은 docs/api.md (FastAPI 기본 /docs는 열지 않는다)
uv run python -m cloze.cli.accounts create-user <아이디> --display-name <이름>   # 계정 만들기
```

- `.env`에 `CLOZE_SESSION_SECRET`(32자 이상)이 없으면 서버가 뜨지 않는다. 로컬도 `.env.example`에 적힌 명령으로 각자 만들어 넣고, `CLOZE_COOKIE_SECURE=false`로 둔다(http라 Secure 쿠키가 돌아오지 않는다).
- `--loop asyncio:SelectorEventLoop`: Windows에서 uvicorn은 Proactor 루프를 쓰는데, psycopg 비동기 모드는 이 루프에서 돌지 않는다(DB를 쓰는 요청이 500). Linux에서는 원래 기본값이라 붙여도 같다.
- 상태를 바꾸는 요청(POST·DELETE 등)은 `Origin` 헤더가 `CLOZE_PUBLIC_ORIGIN`(기본 `http://localhost:8000`)일 때만 받는다. curl로 시험할 때는 `-H "Origin: http://localhost:8000"`을 붙인다.
- 웹 페이지는 `frontend/`에서 `npm run build`로 만든 `frontend/dist/`를 같은 주소(`/`)로 내보낸다. 빌드 전에는 API만 뜬다.

### DB (PostgreSQL)

[Docker](https://docs.docker.com/get-started/get-docker/)로 내 컴퓨터에 띄운다. 주소는 `config.py` 기본값과 같아서 `.env`에 따로 적지 않아도 된다.

```
docker compose up -d postgres     # 띄우기 (데이터는 볼륨 pgdata에 남는다)
uv run alembic upgrade head       # 테이블을 최신 마이그레이션까지 맞추기
docker compose down               # 끄기 (-v를 붙이면 데이터도 지운다)
```

- 5432 포트를 이미 다른 PostgreSQL이 쓰고 있으면 `docker-compose.yml`의 왼쪽 포트를 바꾸고, `.env`의 `CLOZE_DATABASE_URL` 주석을 풀어 같은 포트로 고친다.
- DB가 꺼져 있으면 DB 테스트는 건너뛴다. CI는 PostgreSQL을 함께 띄우므로 건너뛰지 않고, 연결에 실패하면 테스트가 실패한다.
- 테이블을 추가하거나 바꿀 때는 `uv run alembic revision --autogenerate -m "설명"`으로 파일을 만들고, 생성된 내용을 꼭 읽어 본다(이름 바꾸기를 지우고 새로 만들기로 잘못 읽는 경우가 있다). 마이그레이션은 **추가만** 한다(새 테이블·빈 값 허용 컬럼·인덱스).
- 테이블은 `cloze/infra/db/<테이블>.py`에 두고, 새 모듈은 `cloze/infra/db/migrations/env.py`에 import를 더한다. 빠뜨리면 autogenerate가 그 테이블을 보지 못하고, `test_alembic_env_imports_every_table_module`이 실패한다.
- 다른 사람과 동시에 마이그레이션을 만들면 기록이 두 갈래가 되어 CI의 `test_migrations_have_single_head`가 실패한다. 늦게 머지하는 쪽이 `develop`을 합친 뒤 `uv run alembic merge heads -m "merge"`로 합친다.

### 큐 (Redis·워커)

```
docker compose up -d redis              # 띄우기 (AOF가 켜져 있어 재시작해도 쌓인 작업이 남는다)
uv run taskiq worker cloze.worker:broker --max-async-tasks 1  # 워커
```

- `--max-async-tasks 1`: 워커 프로세스 하나가 작업을 하나씩만 처리한다([신뢰성 설계 5절](docs/design/reliability.md#5-한도)). taskiq 기본값은 100이라, 빠뜨리면 한 프로세스가 PDF 여러 개를 동시에 메모리에 올리고 Gemini 동시 호출 상한도 나눠 쓴다.
- 브로커도 Redis에서 하나씩만 가져온다(`xread_count=1`, `unacknowledged_batch_size=1`, `cloze/worker/__init__.py`). 기본값 100이면 쌓인 작업이 한 워커의 대기 목록(PEL)으로 한꺼번에 넘어가, 시작도 안 한 작업의 idle 시계가 돈다. 확인: 작업 3개를 먼저 넣고 워커를 띄운 뒤 `docker exec <redis 컨테이너> redis-cli XPENDING taskiq taskiq`가 1이어야 한다(기본값이면 3).

- 작업 제한 시간(`CLOZE_TASK_TIMEOUT_S`)은 `CLOZE_QUEUE_IDLE_TIMEOUT_MS`보다 짧아야 한다. 어기면 설정을 읽을 때 실패한다([신뢰성 설계 2절](docs/design/reliability.md#2-시간-설정-초기값)).
- 처리 중에 죽은 워커의 작업은 `idle_timeout`이 지난 **뒤 새 작업이 하나 들어올 때** 다른 워커가 넘겨받는다. 새 작업이 없으면 넘겨받지 않는다(PR의 재배달 실험).
- 재배달 실험: idle을 줄여 워커를 띄우고(`CLOZE_TASK_TIMEOUT_S=30 CLOZE_QUEUE_IDLE_TIMEOUT_MS=60000 uv run taskiq worker cloze.worker:broker scripts.redelivery_experiment --max-async-tasks 1`), `uv run python -m scripts.redelivery_experiment B`로 등록한 뒤 "받음" 로그가 나오면 워커를 강제 종료한다.

### 배포 (시연 기기)

`develop`에 머지되면 `.github/workflows/image.yml`이 이미지를 `ghcr.io/best-vibing/cloze:develop`(과 `:sha-<커밋>`)으로 올린다. 시연 기기는 레포를 받아 두고 `deploy/compose.yml`로 그 이미지를 띄운다([ADR-007](docs/decisions/ADR-007-deploy-demo-machine-tailscale.md), 아키텍처 7장). 이미지는 비공개다(GHCR 조직 패키지의 기본값). 시연 기기는 `read:packages` 권한만 있는 classic 토큰으로 한 번 로그인해서 받는다(#60). fine-grained 토큰은 GHCR에서 쓸 수 없다.

처음 한 번:

```
copy deploy\.env.example deploy\.env          # 값을 채운다(비밀번호·세션 키·Gemini 키·공개 주소)
docker login ghcr.io -u <GitHub 아이디>       # Password에 read:packages 토큰을 붙여 넣는다(-p로 넘기지 않는다)
docker compose -f deploy/compose.yml up -d     # migrate가 먼저 돌고 api·worker가 뜬다
docker compose -f deploy/compose.yml run --rm api python -m cloze.cli.accounts create-user <아이디> --display-name <이름>
```

새 이미지로 바꿀 때(이때도 migrate가 먼저 돈다):

```
docker compose -f deploy/compose.yml pull
docker compose -f deploy/compose.yml up -d
```

운영 Compose는 Docker 게이트웨이 한 주소를 Uvicorn의 전달 헤더 신뢰 대상으로 설정한다. 네트워크 대역이 겹치면 `deploy/.env`에서 `CLOZE_PROXY_SUBNET`과 `CLOZE_PROXY_GATEWAY`를 함께 변경한다. 기존 Compose 네트워크의 IPAM이 달라지는 경우 `docker compose -f deploy/compose.yml down`으로 네트워크를 내린 뒤 다시 올린다. named volume은 유지된다.

웹 회원가입을 켜기 전에 실제로 쓸 Serve 또는 Funnel HTTP 주소를 서로 다른 IP의 기기 두 대에서 호출해 API 접근 로그의 클라이언트 주소가 각각 다르게 표시되는지 확인한다. 확인한 환경에는 `deploy/.env`에 `CLOZE_SIGNUP_ENABLED=true`를 설정한다.

- API는 `127.0.0.1:8000`에만 열린다. 바깥 노출은 호스트의 Tailscale이 맡는다. 개발 중에는 `tailscale serve --bg 8000`(같은 tailnet의 팀원만), 발표·리허설 때만 `tailscale funnel --bg 8000`(누구나), 끝나면 `tailscale funnel --bg off`.
- 확인: `curl http://127.0.0.1:8000/health`가 `{"status":"ok"}`이고, 다른 팀원 기기에서 `https://<기기>.<tailnet>.ts.net/health`가 열리면 된다.
- 되돌리기: `deploy/.env`의 `CLOZE_IMAGE_TAG`를 `sha-<이전 커밋>`으로 바꾸고 `up -d`. 마이그레이션은 추가만 하므로 옛 이미지도 새 테이블에서 돈다.
- 데이터(`pgdata`·`storage` 볼륨)는 `down`으로는 남고 `down -v`를 붙이면 지워진다. 발표 뒤에 지운다.

수업 PDF 같은 기준 자료는 저작권 때문에 레포에 넣지 않는다. 로컬 폴더에 두고 `CLOZE_SAMPLES_DIR`로 가리킨다. 테스트용으로 직접 만든 작은 PDF만 `tests/fixtures/`에 커밋한다.

## 실험 코드

- `frontend/spike/`: 프론트 프레임워크를 고를 때 만든 시제품. [ADR-012](docs/decisions/ADR-012-frontend-framework-svelte.md)의 근거이고 앱 빌드에는 쓰지 않는다.
- `scripts/gemini_429_probe.py`: Gemini 한도 초과(429) 응답의 구조를 확인한 일회성 스크립트(#120). 실행하면 실제 API 할당량을 쓴다.

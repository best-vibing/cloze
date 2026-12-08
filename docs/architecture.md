# 아키텍처 정의서 — PDF 빈칸 학습 서비스

- 작성일: 2026-10-27
- 수정: 2026-11-11 D2를 정답 보호(보안)에서 풀이 중 정답 노출 방지(학습 품질)로 바로잡음. 2026-10-28 아키텍처 드라이버·품질 목표·스타일·패턴·택틱(0장) 추가. 2026-10-27 제작 방식 선택·자료 분석·품질 게이트 추가, 출처를 공식 문서로 교체. 같은 날 결정은 ADR로, 세부는 상세 설계서로 분리. 코드 구조·식별자·API·데이터 모델·재사용·한도 추가(3.1~3.5). 이후 데이터 계약 보강(단계 계약, 정책, 오류 구분, 요청 키), 끝나지 않는 상태·삭제 후 재업로드·추출 버전·LLM 호출 기록 보강
- 상태: **아키텍처 확정, 구현됨.** 세부 동작은 코드([`cloze/`](../cloze/))가 기준이다.
- 결정의 배경·검토한 선택지는 [아키텍처 결정 기록(ADR)](decisions/)에 결정마다 한 파일로 둔다. 이 문서의 결정 표는 요약이다.
- 표기: **[확인]** = 출처로 확인함. **[미확인]** = 구현 전에 확인 필요. **[권장]** = 제안했으나 팀 확정 전.

---

## 0. 아키텍처 드라이버와 품질 목표

구조와 주요 결정을 바꾼 요구만 모았다. 구조를 바꾸지 않고 더할 수 있는 요구(프리셋 개수, 힌트 모양, 입력칸 색 등)는 드라이버가 아니다.

### 0.1 드라이버

| ID | 종류 | 드라이버 | 그래서 정해진 것 |
|---|---|---|---|
| D1 | 핵심 기능 | PDF 원본 위 정확한 위치에 단어를 가린다 | 좌표 추출, 래스터 가림 → [ADR-002](decisions/ADR-002-pdf-library-pdfplumber.md), [ADR-003](decisions/ADR-003-raster-redaction.md) |
| D2 | 품질: 학습 품질 | 풀이 중에 정답이 우연히 보이면 안 된다. 사용자가 일부러 찾아보는 것(개발자 도구 등)은 막지 않는다 — 손해 보는 사람이 본인뿐이고, 정답 공개 기능이 이미 있다 | 래스터 채우기로 원문 제거, 품질 게이트의 정답 노출 검사 → [ADR-003](decisions/ADR-003-raster-redaction.md), [단어 선택·품질 게이트](design/selection-and-quality-gate.md) |
| D3 | 품질: 신뢰성 | 30쪽 처리에 수 분 걸리고, 워커가 죽어도 작업이 사라지면 안 된다 | API·워커 분리, Redis Stream ack, Postgres가 상태 기준 → [ADR-001](decisions/ADR-001-task-queue-taskiq.md), [ADR-008](decisions/ADR-008-database-postgresql.md) |
| D4 | 품질: 보안 | 신뢰할 수 없는 PDF를 받고, PDF 본문이 프롬프트로 들어간다(인젝션) | 파서 격리(하위 프로세스·컨테이너), LLM은 토큰 id만 고름, 출력 검증 → [단어 선택·품질 게이트](design/selection-and-quality-gate.md) |
| D5 | 품질: 학습 품질 | LLM이 엉뚱한 단어를 골라도 최소 품질은 지킨다 | 결정적 품질 게이트, 규칙 기반 폴백 → [단어 선택·품질 게이트](design/selection-and-quality-gate.md) |
| D6 | 제약 | 비용 0 | Gemini 무료 티어, 시연 기기 배포, 서비스 전체 하루 호출 상한 → [ADR-007](decisions/ADR-007-deploy-demo-machine-tailscale.md), [ADR-010](decisions/ADR-010-llm-gemini.md) |
| D7 | 제약 | 4명, 6주 | 모듈러 모놀리스, 에이전트 프레임워크 미사용, 원래 앱 코드 재사용 → [ADR-005](decisions/ADR-005-no-agent-framework.md), [ADR-009](decisions/ADR-009-web-framework-fastapi.md) |
| D8 | 제약 | 수업 자료 저작권, 사용자 자료 보호 | 사용자 간 공유 캐시 없음, 남의 리소스는 404, PDF는 레포에 넣지 않음 → [ADR-006](decisions/ADR-006-ids-and-not-found.md) |

ADR-004(업로드할 때 제작 방식 선택)는 D3의 "작업 하나·상태 한 벌" 구조를 지키려는 결정이다.

### 0.2 품질 목표

막연한 말을 측정할 수 있는 목표로 바꾼다. **값은 모두 가설이고 팀 회의에서 정한다.** 정해진 값은 구현 뒤 테스트나 실측으로 확인한다.

| 드라이버 | 막연한 말 | 목표 [가설] | 확인 방법 |
|---|---|---|---|
| D3 | 업로드가 빨라야 한다 | 업로드 응답(작업 등록까지) P95 1초 이내 | 시연 기기에서 실측 |
| D3 | 오래 기다리면 안 된다 | 10쪽 PDF 처리 P95 10초 이내 | 기준 PDF 세트로 실측 |
| D3 | 작업이 멈추면 안 된다 | 모든 세트가 끝 상태(`done`·`partial`·`failed`)에 도착: 100% | 워커를 강제로 죽이는 테스트 |
| D2 | 풀다가 정답이 보이면 안 된다 | 가린 자리에 원문 글자 0, 같은 쪽 가리지 않은 곳에 정답 단어 0건(`answer_group`으로 함께 가린 것 제외) | redact 테스트(가린 자리의 어두운 픽셀 비율), 게이트 테스트 |
| D4 | PDF로 조종당하면 안 된다 | 인젝션을 넣은 기준 PDF에서 검증을 통과하는 조작 0건 | 악성 PDF 테스트 |
| D5 | 빈칸이 쓸 만해야 한다 | 기준 세트에서 품질 게이트 통과율 ○○% 이상(라벨링 후 정함) | 기준 세트 측정 |
| D6 | 돈이 나가면 안 된다 | Gemini 유료 호출 0건, 하루 호출이 상한 이하 | `llm_calls` 집계 |
| — | 누구나 쓸 수 있어야 한다 | Lighthouse 접근성 90 이상, 콘솔 오류 0 | 공개 주소에서 측정 |

### 0.3 쓰고 있는 스타일·패턴·택틱

| 구분 | 이름 | 이 서비스에서 | 위하는 것 |
|---|---|---|---|
| 스타일 | 모듈러 모놀리스 | 코드베이스 하나, 프로세스 둘(API + 워커). 주기 작업 쪽지만 넣는 스케줄러 하나를 따로 띄운다([ADR-011](decisions/ADR-011-periodic-jobs-scheduler.md)). v1은 정리 작업을 뺐으므로([#30](https://github.com/best-vibing/cloze/issues/30)) 스케줄러를 아직 띄우지 않는다 | D7 |
| 스타일 | 파이프 앤 필터 | 추출 → 분석 → 선택 → 게이트 → 가림(`core/pipeline`) | D5, D7 |
| 스타일 | 포트·어댑터 | `core`는 DB·네트워크·큐를 모르고 `infra`가 붙인다(3.4) | D7(CLI로 DB 없이 검증) |
| 패턴 | 큐 기반 부하 평준화, 경쟁 소비자 | Redis Stream에 쌓고 워커 여러 개가 나눠 가짐 | D3 |
| 패턴 | 멱등 소비자 | 같은 작업이 두 번 돌아도 결과가 같음, `run_count` 상한 | D3 |
| 택틱 | 재시도 → 폴백(기능 낮춰 계속) | 검증 실패 시 1회 재시도, 그다음 규칙 기반 선택 | D5, D3 |
| 택틱 | 격리 | PDF 파서를 하위 프로세스·컨테이너에서 실행 | D4 |
| 택틱 | 입력 검증 | LLM 출력은 토큰 id·스키마·`variants`·`hint` 검사 | D4, D5 |
| 택틱 | 자원 한도 | 사용자·서비스 단위 한도, 업로드당 쪽수 상한 | D6, D3 |

새 ADR에는 "관련 드라이버" 절을 두고 위 ID(D1~D8)를 적는다. 드라이버를 추가하거나 바꾸면 이 표부터 고친다.

---

## 1. 한눈에 보기

```mermaid
flowchart TB
    B[사용자 웹 브라우저]

    subgraph API[FastAPI 서버 · 웹 페이지와 API를 한 주소로]
        L[로그인<br/>세션 쿠키]
        U[PDF 업로드<br/>검사 → 저장 → 큐]
        S[세트 상태 조회<br/>DB 상태 읽기]
        Q[문제 조회<br/>빈칸 위치·서명된 이미지 경로]
        G[채점·오답노트<br/>DB 정답과 비교]
        I[이미지 제공<br/>서명·만료·소유자 확인]
    end

    R[(Redis Stream<br/>ack·재배달, AOF)]
    OS[(파일 저장소<br/>로컬 디스크 기본 · S3 호환)]
    PG[(PostgreSQL<br/>정답·좌표·상태·오답)]
    GM[Gemini API<br/>무료 티어]
    SC[스케줄러<br/>정리 작업 쪽지만 등록]

    subgraph W[Taskiq 워커 · 처리 파이프라인]
        P1[PDF 분석 / OCR] --> P2[좌표 추출·후보 필터]
        P2 --> PA{제작 방식}
        PA -->|자동| P2A[자료 분석<br/>대표 페이지로 방식 결정]
        PA -->|사용자 지정| P3
        P2A --> P3[Gemini 단어 선택]
        P3 --> P4[형식 검증·품질 게이트<br/>정답 생성]
        P4 --> P5[원문 제거 이미지]
        P5 --> P6[멱등 저장·상태 갱신 → ack]
        P4 -. 미달 시 사유 붙여 1회 재시도 .-> P3
        P4 -. 재시도도 미달 .-> FB[규칙 기반 선택기]
        FB -. 같은 게이트 통과분만 .-> P4
    end

    B --> L & U & S & Q & G
    U -->|원본 PDF| OS
    U -->|상태 queued| PG
    U -->|세트 ID만| R
    SC -->|주기적으로 정리 작업| R
    R <-->|배달 · ack| W
    P2A <--> GM
    P3 <--> GM
    P6 --> PG
    P6 --> OS
    L --> PG
    S --> PG
    Q --> PG
    G --> PG
    B -->|서명된 경로| I
    I -->|가린 이미지만| OS
```

핵심 구조는 **코드베이스 하나, 프로세스 둘(API + 워커)인 모듈러 모놀리스**다. API는 요청을 빠르게 받고 돌려주는 일만 하고, 수 초~수 분 걸리는 PDF 처리는 전부 워커가 한다. 정리 작업 같은 주기 작업은 스케줄러가 정해진 시각에 쪽지만 넣고, 실행은 워커가 한다([ADR-011](decisions/ADR-011-periodic-jobs-scheduler.md)).

---

## 2. 확정된 결정

| 항목 | 결정 | 이유 |
|---|---|---|
| 프로세스 구성 | API 서버와 워커를 같은 패키지에서 프로세스만 분리 | PDF 파서 격리, 긴 작업이 API를 막지 않게. 이 규모에서 마이크로서비스는 불필요 |
| 작업 큐 | **Taskiq + taskiq-redis `RedisStreamBroker`** | asyncio 기반, ack로 워커가 죽어도 작업이 남음. arq는 유지보수 전용이라 제외 → [ADR-001](decisions/ADR-001-task-queue-taskiq.md) |
| 작업 재배달 | 재시작한 워커가 자기 대기 목록을 **바로 다시 읽고**, 실행 횟수 상한으로 독 메시지를 끊는다 | 처리 중에 죽은 작업이 15~75분 멈추지 않게. 상한 없이 빠르게만 하면 큰 PDF가 크래시 루프가 됨 → [ADR-013](decisions/ADR-013-fast-redelivery-with-run-limit.md) |
| 웹 프레임워크 | **FastAPI** | pydantic 계약에서 API 문서 자동 생성, asyncio 기본, 원래 앱 코드 재사용 → [ADR-009](decisions/ADR-009-web-framework-fastapi.md) |
| LLM | **Gemini API 무료 티어**, 모델은 설정으로 교체 | 비용 0, 한·영과 구조화 출력 지원. 무료 티어 입력은 제품 개선에 쓰임 → [ADR-010](decisions/ADR-010-llm-gemini.md) |
| 작업 상태의 기준 | **PostgreSQL** | Redis가 재시작돼도 진행 상태·부분 성공 정보가 남아야 함. Redis는 전달만 담당. SQLite 대신 고른 이유 → [ADR-008](decisions/ADR-008-database-postgresql.md) |
| 결과 백엔드 | 붙이지 않는다(브로커에 결과 백엔드 설정 없음, [`cloze/worker/__init__.py`](../cloze/worker/__init__.py)) | 상태 조회 API는 Postgres만 읽음 |
| 주기 작업 | 스케줄러(`taskiq scheduler`) 한 개가 쪽지만 등록하고 워커가 실행. v1에는 등록할 정리 작업이 없어 스케줄러를 띄우지 않는다([#30](https://github.com/best-vibing/cloze/issues/30), [`deploy/compose.yml`](../deploy/compose.yml) 주석) | 워커 수를 늘려도 정리 작업이 중복 실행되지 않음 → [ADR-011](decisions/ADR-011-periodic-jobs-scheduler.md) |
| 원본 PDF 경로 | 업로드 API가 검사 후 파일 저장소에 저장, 큐에는 세트 ID만 | 큐 메시지에 파일을 싣지 않음 |
| 식별자 | 작업 ID = 빈칸 세트 ID, 모든 ID는 무작위 UUID, 남의 리소스는 404 | 멱등성·상태 조회 키가 하나, 존재 여부를 숨김 → [ADR-006](decisions/ADR-006-ids-and-not-found.md) |
| 코드 구조 | `cloze/core`는 계산만 하고 바깥(DB·네트워크·큐)을 모른다(3.4) | CLI로 DB 없이 파이프라인 검증, 담당별 병렬 작업 |
| 재사용 | 같은 사용자 안에서만 문서·추출·세트·페이지 결과를 재사용. 전역 캐시 없음(3.5) | 비용 절감. 사용자 간 공유는 프라이버시·저작권 위험 |
| 정답 공개·다시 풀기 | 제출 횟수와 정답 공개에 제한 없음. 시도마다 정답을 본 뒤인지 기록해 처음 풀이와 복습을 나눠 본다. 다른 빈칸은 원할 때 다시 만들기로 | 복습도 학습이다. 기록을 남기면 제한 없이도 학습 경과를 볼 수 있다 |
| 비용 상한 | 서비스 전체 하루 Gemini 호출 상한을 넘으면 작업을 등록하지 않고 거절. 판정 함수([`core/usage_limits`](../cloze/core/usage_limits.py))만 있고 API 연결은 아직 없다 | 핵심 기능 개발에 집중. 상한 초과 시 품질을 낮춰 계속 처리하는 방식은 채택하지 않음 |
| 실패 처리 | 검증 실패 → 오류 붙여 1회 재시도 → 규칙 기반 선택기로 폴백. LLM 영구 오류(키·설정)도 규칙 기반으로 폴백하고 즉시 경보 | Gemini 장애에도 서비스가 멈추지 않음 |
| 업로드 검사 | API는 PDF 파서를 자기 프로세스에서 돌리지 않는다. 쪽수·암호화·JS 포함 여부는 제한 시간·메모리 상한을 건 하위 프로세스에서 읽는다 | 파서 격리를 지키면서 업로드 직후 바로 거절하고 하루 쪽수 한도를 셀 수 있다 |
| 제작 방식 선택 | 업로드할 때 함께 고른다. 자동(기본)과 프리셋 4종(어휘 문맥, 개념 용어, 수치·날짜, 정의) | 작업 하나·상태 한 벌 구조 유지 → [ADR-004](decisions/ADR-004-preset-at-upload.md) |
| 자료 분석 | "자동"일 때만 파이프라인 안에서 Gemini 1회로 자료 유형을 판단해 방식을 정한다. 분석할 페이지는 시스템이 고른다(5.3) | 사용자는 문서 전체를 올리기만 하면 되고, 페이지를 고르는 부담을 지지 않는다 |
| 품질 게이트 | 형식 검증 뒤에 결정적 코드로 품질의 바닥을 검사한다(5.3). LLM 판정은 바닥에 쓰지 않는다 | 형식만 맞고 쓸모없는 빈칸을 막는다. 실패할 수 있는 검사기에 기대면 바닥이 보장되지 않는다 |
| 흐름 제어 도구 | LangGraph 같은 에이전트 프레임워크는 쓰지 않는다 | 다음 단계를 코드가 정하는 고정 파이프라인 → [ADR-005](decisions/ADR-005-no-agent-framework.md) |
| 후보 필터 | 좌표 추출과 Gemini 호출 사이 | 불용어·머리글/바닥글·저신뢰 OCR 단어 사전 제거 |
| 이미지 전달 | 가린 이미지만. API가 서명·만료·소유자를 확인해 직접 내보냄(`GET /images/{key}`) | 원본 이미지 노출 차단. 기본 저장소가 로컬 디스크라 스토리지 서명 URL을 쓰지 않음 → [ADR-007](decisions/ADR-007-deploy-demo-machine-tailscale.md) |
| 리댁션 방식 | 렌더링한 이미지에 사각형을 칠하는 래스터 채우기로 통일 | 텍스트 PDF와 스캔본이 같은 경로 → [ADR-003](decisions/ADR-003-raster-redaction.md) |
| PDF 라이브러리 | **pypdfium2(렌더링) + pdfplumber(단어·글자 좌표)** | 라이선스 부담 없음 → [ADR-002](decisions/ADR-002-pdf-library-pdfplumber.md) |
| Gemini 요금제 | 개발 중 무료 티어, 다른 사람 자료를 받기 전에 유료 전환 | 무료 티어 입력은 Google 제품 개선에 쓰이고 사람이 검토할 수 있음 [확인] |
| 배포 | 시연 기기 + Docker Compose. Tailscale로 노출(개발 중 Serve, 발표 때 Funnel). FastAPI가 웹 페이지·API를 한 주소로, Caddy 없음 | 발표 시연까지면 충분하고 비용이 없음. 같은 출처라 쿠키·CORS가 단순 → [ADR-007](decisions/ADR-007-deploy-demo-machine-tailscale.md) |
| 인증 | 아이디·비밀번호와 서명된 세션 쿠키. 기본은 CLI 발급, `CLOZE_SIGNUP_ENABLED=true`면 웹 가입 가능 | 사용자별 문서·한도·시도 기록이 성립. Google 로그인은 후속 → [ADR-014](decisions/ADR-014-optional-web-signup.md) |
| 프론트 구조 | **Svelte 5 + Vite**, 빌드 결과(정적 파일)를 FastAPI가 같은 주소로 내보냄 | 상태가 많은 화면(폴링·결과·다시 풀기·업로드)을 만들기 쉽고, 텍스트 출력이 기본으로 이스케이프됨. 한글 조합 처리는 직접 구현 → [ADR-012](decisions/ADR-012-frontend-framework-svelte.md) |
| 개발 환경 | 파이썬 버전과 라이브러리 버전을 팀 전체가 통일 | 10/27 팀 미팅 결정. 구체 버전은 레포 생성 시 고정 |

### 2.1 권장안 (팀 확정 필요)

| 검토 항목 | 권장 | 비고 |
|---|---|---|
| 서비스 규모 | (b) 지인·소규모 | 배포 구성(VPS)이 이 전제를 따름 |
| 비용 부담 | 운영자 부담 + 사용자별 일일 한도 | 인증 방식은 결정됨(2장 인증 행). BYOK는 후속 옵션 |
| 자료 열람 범위 | (a) 본인이 올린 자료를 본인만 열람 | 공유 기능은 v2. 접근 제어가 "업로더 본인" 한 줄 규칙으로 끝남 |

---

## 3. 구성 요소

### 3.1 FastAPI 서버
| API | 하는 일 | 읽고 쓰는 곳 |
|---|---|---|
| `POST /auth/login`, `POST /auth/logout` | 아이디·비밀번호 확인 후 세션 쿠키 발급 / 삭제. 실패가 반복되면 잠시 막음 | Postgres(읽기) |
| `GET /auth/signup`, `POST /auth/signup` | `CLOZE_SIGNUP_ENABLED=true`일 때만 등록. 가입 가능 여부 확인 / 계정 생성. 시도가 반복되면 잠시 막음 | Postgres(쓰기) |
| `GET /images/{key}` | 서명·만료·소유자를 확인한 뒤 가린 이미지를 내보냄 | 파일 저장소(읽기) |
| `POST /documents` | PDF와 제작 방식(`preset`, 기본 `auto`)을 받는다. 같은 요청 키면 기존 세트를 돌려줌. 업로드 검사(쪽수·암호화·JS는 제한 걸린 하위 프로세스에서)·한도 검사 → 원본 저장(같은 PDF면 기존 문서 재사용) → 첫 세트 `queued` 기록 → 작업 등록 | Storage(쓰기), Postgres(쓰기), Redis(작업 등록) |
| `POST /documents/{id}/blank-sets` | 다른 방식이나 새 seed로 다시 만들기. 같은 요청 키(`Idempotency-Key`)면 기존 세트 ID를 돌려줌 | Postgres(쓰기), Redis(작업 등록) |
| `GET /documents` | 내 문서 목록과 세트 요약 | Postgres(읽기) |
| `GET /blank-sets/{id}` | 상태·진행률(폴링 겸용). 완료되면 빈칸 목록(`blank_id`, bbox, type, hint), 가린 이미지의 서명 URL, 적용된 방식과 이유. **정답은 포함하지 않음** | Postgres(읽기), 서명 URL 생성 |
| `POST /blank-sets/{id}/attempts` | 전체 답안 일괄 제출 → 칸별 결과·점수 기록. 횟수 제한 없음, 정답을 본 뒤의 시도인지 함께 기록 | Postgres(읽기·쓰기) |
| `GET /blank-sets/{id}/attempts` | 내 시도 목록(처음 풀이와 복습 구분) | Postgres(읽기) |
| `POST /attempts/{id}/reveal` | 제출한 시도의 정답 공개. 공개 시각 기록 | Postgres(읽기·쓰기) |
| `DELETE /documents/{id}` | 삭제 표시 후 응답. 실제 삭제는 정리 작업(v1에는 없음, [#30](https://github.com/best-vibing/cloze/issues/30)) | Postgres, Storage |

인증과 한도 검사는 모든 API 앞단의 공통 의존성으로 둔다.

- **공개 경로:** 웹 페이지(정적 파일), 헬스 체크(`GET /health`), `POST /auth/login`, 활성화된 `/auth/signup`만. 나머지 API와 `/images`는 세션이 필요하고, 없으면 `unauthorized`.
- **세션 확인:** 쿠키의 서명만 믿지 않는다. 요청마다 사용자가 존재하고 쿠키의 `session_version`이 `users`의 값과 같은지 확인한다. 계정을 지우거나 버전을 올리면 그 계정의 모든 세션이 바로 끊긴다.
- **CSRF 방어:** 상태를 바꾸는 요청은 POST·DELETE만 쓰고, SameSite=Lax 쿠키에 더해 `Origin` 헤더가 자기 주소인지 확인한다.
- **보안 헤더:** 모든 응답(웹 페이지·API·오류)에 CSP(`frame-ancestors 'none'` 포함)·`X-Frame-Options: DENY`·`X-Content-Type-Options: nosniff`·`Referrer-Policy: same-origin`을 붙여 클릭재킹과 MIME 추측을 막는다. 값은 [`cloze/api/app.py`](../cloze/api/app.py)의 `SECURITY_HEADERS`가 기준이다. FastAPI 기본 API 문서(`/docs`·`/redoc`·`/openapi.json`)는 열지 않는다. API 목록은 [API 문서](api.md)가 기준이다. 요청·응답 모양, 오류 형식과 코드 목록은 [데이터 계약](design/data-contract.md). 채점 규칙과 입력칸 표시는 [채점·입력칸 표시](design/grading-and-overlay.md).

### 3.2 Taskiq 워커
- 실행: API와 같은 패키지, 별도 컨테이너. 메모리 제한을 건다(PDF 파서 격리).
- 작업 단위: 빈칸 세트 하나(= 문서 하나 + 정책 하나 + 시드). 작업 ID는 세트 ID다.
- 동시성: 워커 프로세스 하나가 작업 하나씩 처리한다. PDF 파싱·이미지 처리는 CPU 계산이고 pdfplumber는 순수 파이썬이라 스레드로는 빨라지지 않기 때문이다. 처리량은 워커 프로세스 수(`--workers`)로 늘린다(컨테이너를 늘리지 않는 이유 → [ADR-013](decisions/ADR-013-fast-redelivery-with-run-limit.md)). 작업 안에서 Gemini 응답 대기는 여러 페이지를 동시에 기다린다(3.5).
- 파이프라인 단계는 입력·출력이 명확한 함수로 만들고, 바뀔 수 있는 부분만 어댑터로 뺀다.

| 어댑터 | 현재 구현 | 교체 후보 |
|---|---|---|
| PDF 백엔드 | pypdfium2 + pdfplumber | PyMuPDF(상용 라이선스 또는 AGPL 공개 시) |
| 선택기 | Gemini | 규칙 기반 선택기(폴백 겸용) |
| 렌더러 | strict(서버에서 가린 이미지 생성) | local(개발·디버그 전용, 정답을 클라이언트에 전달) |
| 스토리지 | 로컬 디스크(기본) | S3 호환(되면 좋음) |

이 경계 덕분에 로드맵 0~3단계(박스 뷰어 → 랜덤 가림 → LLM 선택 → 오버레이)는 API·워커 없이 CLI 스크립트로 파이프라인만 돌려 검증하고, 4단계에서 함수들을 워커 작업으로 감싸면 된다.

### 3.3 저장소
| 저장소 | 담는 것 | 비고 |
|---|---|---|
| PostgreSQL | users, documents, pages, blank_sets, blank_set_pages, blanks(정답은 서버 전용), attempts, llm_calls | 상태의 유일한 기준. 한도 집계도 여기서 조회 |
| 파일 저장소 | 원본 PDF, 페이지 원본 이미지, 가린 이미지, 페이지별 토큰 JSON | 기본은 Compose 볼륨(로컬 디스크). 이미지는 API가 확인 후 내보내고, 원본 이미지는 내보내지 않음 |
| Redis | Taskiq Stream(작업 전달), 하루 한도 플래그([`infra/quota_flags`](../cloze/infra/quota_flags.py)) | AOF(`appendonly yes`)로 재시작 시 대기 작업 보존. 캐시·카운터 용도로는 쓰지 않음 |

```
users 1─N documents 1─N blank_sets 1─N blanks
              │              ├─1─N blank_set_pages
              │              ├─1─N llm_calls
              └─1─N pages    └─1─N attempts N─1 users
```

`pages`(원본 이미지·토큰)는 문서에 붙여 세트끼리 재사용하고, 가린 이미지는 세트마다 다르므로 `blank_set_pages`에 둔다. 테이블별 필드는 [데이터 계약](design/data-contract.md) 4절.

### 3.4 코드 구조

언어는 Python, 패키지 이름은 `cloze`다.

```
cloze/
  core/        파이프라인 본체. 계산만 한다
    models     단계 사이 데이터 모양(데이터 계약)      pydantic
    errors     LLM 오류 종류(일시적·응답 불량·영구). infra가 이 종류로 바꿔 던진다
    extract/   렌더링, 토큰 추출                        pypdfium2, pdfplumber
    filter     후보 필터
    noncontent 표지·마무리 슬라이드 제외(판정 규칙은 cover_rules, 줄 모양 계산은 line_shape)
    question_region 문제·예시 슬라이드 제외
    phrase     구(여러 토큰 칸) 모양 규칙
    analyze    자료 분석(자동 모드)
    select/    선택기: gemini(프롬프트·응답 해석), rule
    gate       형식 검증·품질 게이트·정답 생성
    redact     래스터 채우기                            Pillow
    grade      채점 판정(정규화·변형·숫자·근사 일치)
    usage_limits 한도 판정(순수 함수)
    quality_calibration 게이트 기준값 보정 계산
    pipeline   위 단계를 페이지 단위로 호출, 재시도·폴백 흐름
  infra/       바깥과 연결
    gemini     실제 API 호출, 타임아웃, 동시 호출 상한   google-genai
               (오류 분류는 gemini_errors, 응답 스키마 검증은 gemini_schema)
    quota_flags 하루 한도 플래그(Redis)
    storage    로컬 디스크(S3 호환은 미구현)
    signed_url 이미지 서명 URL
    pdf_probe  업로드 검사 하위 프로세스
    passwords  비밀번호 해시
    db/        테이블(SQLAlchemy), 쿼리 함수, 마이그레이션(Alembic)
  config       환경 변수에서 한도·모델 이름·타임아웃을 읽음. 신뢰성 설계 5절의 값이 기본값
  worker/      Taskiq 작업: DB·스토리지에서 읽고 → core.pipeline → 저장·상태 갱신 → ack. requeue는 멈춘 세트 수동 재등록
  api/         FastAPI 라우터, 요청·응답 스키마, 인증·한도 의존성, 웹 페이지(정적 파일)·이미지 제공
  cli/         로드맵 0~3단계용: 파일 경로 → core.pipeline → 로컬 폴더에 JSON·이미지. 계정 관리(create-user, set-password. delete-user는 미구현), 라벨 시트(label_sheet), 보정 보고서(quality_calibration_report)
frontend/
tests/         직접 만든 작은 PDF만 커밋. 기준 PDF 세트는 CLOZE_SAMPLES_DIR 경로에서 읽고, 없으면 건너뜀
```

**의존 규칙: `core`는 `infra`·`worker`·`api`·`cli`를 import하지 않고, 네트워크·DB·큐와 직접 통신하지 않는다.** pdfplumber·Pillow처럼 메모리 안에서 계산만 하는 라이브러리는 써도 된다. Gemini 호출처럼 바깥이 필요한 곳은 `core`가 함수 모양(`ask_llm`)만 정하고, 실제 구현은 부르는 쪽(`worker`·`cli`·테스트)이 넘겨준다. 단계 사이 입력·출력과 `ask_llm`의 모양은 [데이터 계약](design/data-contract.md) 1절.

| 이 규칙이 없으면 | 이 규칙이 있으면 |
|---|---|
| 박스 뷰어를 돌리려면 Postgres·Redis를 먼저 띄워야 한다 | `cli`에 PDF 파일 하나만 주면 된다 |
| 품질 게이트 테스트마다 Gemini를 실제로 불러 비용이 들고 결과가 매번 다르다 | 가짜 `ask_llm`으로 같은 입력에 같은 결과 |
| DB 테이블을 바꾸면 PDF·LLM 담당 코드까지 고친다 | `infra`·`worker`만 고친다 |

| 담당 | 폴더 |
|---|---|
| PDF 처리 | `core/extract`, `core/redact` |
| LLM·검증 | `core/select`, `core/analyze`, `core/gate` |
| 서버·워커 | `infra`, `worker`, `api`, `core/grade` |
| 프론트 | `frontend` |
| 공동 소유 | `core/models`(데이터 계약), `core/errors`, `core/pipeline`. 바꿀 때는 PR 리뷰 필수 |

### 3.5 재사용과 한도

재사용은 **한 사용자 안에서만** 한다. 따로 캐시 저장소를 두지 않고 3.3의 테이블로 처리한다.

| 층 | 무엇을 | 키 | 효과 |
|---|---|---|---|
| L1 문서 | 같은 PDF를 다시 올리면 기존 문서를 씀 | `(owner_id, sha256)`, 삭제 표시 없는 문서만 | 업로드 저장 생략. 삭제한 뒤 다시 올리면 새 문서 |
| L2 추출 | 페이지 이미지·토큰은 문서당 한 번 | `(document_id, extract_version)` | 다시 만들기에서 렌더링·추출 생략. 추출 코드가 바뀌면 다시 추출 |
| L3 세트 | 같은 요청 키로 다시 오면 새로 만들지 않고 기존 세트를 돌려줌 | `(requested_by, idempotency_key)` | 중복 클릭·재전송 방지. 클라이언트가 동작 한 번마다 키 하나를 만든다 |
| L4 페이지 | 재실행 시 `blank_set_pages`에 있는 페이지는 건너뜀 | `(set_id, page_no)` | 워커 장애 후 재실행해도 Gemini 비용이 두 번 들지 않음 |

추출 코드를 고치면 `core`의 `extract_version`을 올려 L2 재사용을 끊는다. 프롬프트를 고치면 `prompt_version`을 올린다. `prompt_version`은 재사용 키가 아니라 어느 프롬프트로 만든 세트인지 남기는 기록이다.

한도는 작업 등록 전에 `api`에서 검사하고(업로드 크기·쪽수, 사용자 하루 쪽수, 사용자 진행 중 세트 수, 서비스 전체 하루 Gemini 호출 수. 지금 API가 검사하는 것은 업로드 크기·쪽수뿐이고 나머지는 판정 함수 [`core/usage_limits`](../cloze/core/usage_limits.py)만 있다), 작업 안에서는 `infra/gemini`가 동시 호출 수를 제한한다. 서비스 전체 상한을 넘으면 `service_limit_exceeded`로 거절한다. Gemini 호출은 `llm_calls`에 한 건씩 기록하고 이 기록으로 센다. 한도 초기값은 [신뢰성 설계](design/reliability.md) 5절, Gemini 오류의 재시도 층은 같은 문서 1절.

---

## 4. PDF 라이브러리와 좌표

pypdfium2로 렌더링하고 pdfplumber로 좌표·폰트를 얻는다([ADR-002](decisions/ADR-002-pdf-library-pdfplumber.md)). 저장 좌표는 페이지 기준 0~1, 좌상단 원점이다. 좌표 규약과 필드 이름은 [상세 설계서 — PDF 처리·좌표 추출](design/pdf-extraction.md).

---

## 5. 작업 처리 흐름

### 5.1 정상 흐름
1. 브라우저가 PDF 업로드.
2. API가 업로드·한도 검사 → 원본을 Storage에 저장(같은 PDF면 기존 문서 재사용) → Postgres에 빈칸 세트 상태 `queued` 기록 → 세트 ID만 담아 작업 등록 → 세트 ID 반환.
3. 워커가 Stream에서 작업을 받음. Postgres 상태를 `running`으로 갱신.
4. 문서의 페이지 이미지·토큰이 이미 있으면 재사용하고(L2), 없으면 페이지별로 텍스트 레이어 추출(부족하면 OCR) → 좌표 정규화 → 후보 필터. 제작 방식이 `auto`면 이 시점에 자료 분석([상세](design/selection-and-quality-gate.md))으로 방식을 정한다.
5. 이미 끝난 페이지는 건너뛰고(L4), 나머지 페이지별로 Gemini 선택 → 형식 검증·품질 게이트([상세](design/selection-and-quality-gate.md))·정답 생성 → 래스터 채우기로 가린 이미지 생성. 페이지마다 진행률을 Postgres에 기록.
6. 정답·좌표는 Postgres, 이미지는 Storage에 멱등 저장. 상태 `done` 또는 `partial`(일부 페이지 실패).
7. 워커가 ack.
8. 브라우저는 상태 조회 API를 폴링하다가 완료되면 문제 조회 API로 빈칸 목록과 서명 URL을 받고, 이미지는 Storage에서 직접 받는다.
9. 전체 답안 제출 → 채점 API가 Postgres의 정답과 비교 → 결과 기록 → 원하면 정답 공개 → 다시 풀기(같은 칸) 또는 다시 만들기(다른 칸).

### 5.2 상태 값
`queued` → `running` → `done` / `partial` / `failed`. `failed`일 때는 사용자에게 사유(예: "인식이 잘 안 됐어요, 다시 올려 주세요")를 함께 저장한다. 품질 게이트를 끝내 통과하지 못해 빈칸 없이 내보낸 페이지가 있으면 `partial`로 둔다.

### 5.3 자료 분석과 품질 게이트

- 자료 분석: 제작 방식이 `auto`일 때만 대표 페이지로 Gemini 1회 호출해 방식을 정한다. 실패하면 기본 방식으로 진행한다.
- 품질 게이트: 형식 검증 뒤에 결정적 코드로 칸 단위·페이지 단위 바닥을 검사한다. 미달이면 재시도 → 규칙 기반 폴백 경로를 탄다.

기준값, 대표 페이지 규칙, 보정 절차, 운영 지표는 [상세 설계서 — 단어 선택·자료 분석·품질 게이트](design/selection-and-quality-gate.md).

---

## 6. 신뢰성 원칙

- 워커 장애는 Stream ack·재배달이, Redis 재시작은 AOF가, 일시적 오류는 `SimpleRetryMiddleware`가 맡는다.
- **작업이 예외를 던지는 경우는 일시적 오류뿐이다.** 검증 실패·품질 미달·분석 실패·인식 실패는 파이프라인 안에서 처리하고 상태와 사유를 기록한다.
- **작업 제한 시간 < `idle_timeout`.** 어기면 처리 중인 작업이 두 번 실행된다.
- 같은 작업이 두 번 돌아도 결과가 같게 저장한다(멱등성). 상태 `done`은 모든 저장이 끝난 뒤에 쓰고, 그다음 ack.
- **모든 세트는 결국 끝 상태(`done`/`partial`/`failed`)에 도착한다.** 실행 횟수는 Postgres의 `run_count`로 세고, 상한을 넘으면 `failed`로 끝낸다. 재시도 미들웨어나 재배달이 몇 번 일어나든 이 규칙이 우선한다.

실패 담당 표, 시간 설정 초기값, 멱등성 절차는 [상세 설계서 — 신뢰성](design/reliability.md).

---

## 7. 배포 구성 (Docker Compose)

| 서비스 | 역할 | 메모 |
|---|---|---|
| `api` | FastAPI. 웹 페이지·API·이미지를 한 주소로 | 무상태. 같은 출처라 CORS 설정이 필요 없음 |
| `migrate` | 한 번 실행하고 끝남: `alembic upgrade head` | `api`·`worker`는 이게 성공한 뒤에 시작. 마이그레이션은 추가만(새 테이블·nullable 컬럼·인덱스) |
| `worker` | Taskiq 워커 | 메모리 제한, 파서 격리. 발표 때는 메모리가 허락하는 만큼 늘림 |
| `scheduler` | Taskiq 스케줄러. 정리 작업 쪽지를 주기적으로 등록 | v1에는 정리 작업이 없어 [`deploy/compose.yml`](../deploy/compose.yml)에 아직 없다([#30](https://github.com/best-vibing/cloze/issues/30)). 넣을 때는 **항상 한 개만** 띄운다. 늘리면 정리 작업이 그 수만큼 등록된다 → [ADR-011](decisions/ADR-011-periodic-jobs-scheduler.md) |
| `redis` | Stream 브로커 | AOF 켬 |
| `postgres` | DB | 시연 기기 데이터는 발표 후 지움. 백업·복구 절차는 클라우드로 옮길 때(9.1) |
| 파일 | Compose 볼륨(로컬 디스크) | S3 호환은 어댑터로 교체(되면 좋음) |

비밀값(API 키, DB 비밀번호, 세션 서명 키, 이미지 서명 키)은 환경 변수로 주입하고 레포에는 예시 파일(`deploy/.env.example`)만 둔다. 구성 파일은 [`deploy/compose.yml`](../deploy/compose.yml)이다.

- **노출:** 시연 기기(팀원 기기)의 호스트에 Tailscale을 설치하고 `api` 포트를 노출한다. 개발 중에는 Serve(같은 tailnet의 팀원만), 발표·리허설 때만 Funnel(누구나). HTTPS는 Tailscale이 맡는다.
- **CD(끌어오기):** `develop` 머지 → CI 통과 → GitHub Container Registry에 이미지 → 시연 기기에서 새 이미지로 교체한다(이때 `migrate`가 먼저 돈다). 레포는 공개다(2026-11-11 확인). 이미지는 비공개로 올라간 것이 2026-12-02에 확인돼(익명 조회 403), 시연 기기는 `read:packages` 권한만 있는 토큰으로 `docker login ghcr.io` 한 뒤 받는다([#60](https://github.com/best-vibing/cloze/issues/60), 명령은 README 배포 절). 교체는 시연 기기에서 `pull` → `up -d`를 손으로 실행한다. 상시 운영이 아니라서 자동 확인은 두지 않는다. 개인 기기에서 GitHub 실행기(self-hosted runner)는 돌리지 않는다.
- **발표 설정:** 발표 때는 환경 변수로 한도를 바꿔 다시 띄운다(값은 [신뢰성 설계](design/reliability.md) 5.1). 서비스 전체 Gemini 한도는 그대로 둔다.
- **클라우드 이전:** 평가 기준이 요구하면 같은 Compose를 VPS로 옮긴다. 공개 주소는 Funnel을 그대로 쓰거나 Caddy를 앞에 둔다. 근거와 검토한 대안은 [ADR-007](decisions/ADR-007-deploy-demo-machine-tailscale.md).

---

## 8. 이번 정리로 해소된 미확인 항목

| 항목 | 결과 |
|---|---|
| PyMuPDF 라이선스 | AGPL-3.0 또는 상용 [확인] → 사용하지 않음 |
| pypdfium2·pdfplumber·pdfminer.six 라이선스 | Apache-2.0/BSD-3, MIT, MIT [확인] |
| pdfplumber 좌표 원점 | 포인트 단위, top/bottom은 페이지 위쪽 기준 [확인] |
| pdfplumber 폰트 크기·색 필드 | `fontname`, `size`, `non_stroking_color`, `stroking_color` [확인] |
| Gemini 무료 티어 데이터 정책 | 무료 티어 입력은 제품 개선에 사용·사람 검토 가능, 유료는 사용 안 함. 결제 계정 연결 시 모든 사용량 과금 [확인] |

## 9. 남은 확인 사항

모듈별 확인 사항은 각 상세 설계서의 마지막 절에 있다.

| 항목 | 상태 |
|---|---|
| 2.1 권장안 3건 팀 확정 | 미결정 |
| 파이썬·라이브러리 구체 버전 | 레포 생성 시 고정 |
| Tesseract·PaddleOCR 라이선스 | [미확인], 7단계 전 확인 |

### 9.1 일부러 미룬 항목

지금 정하면 다시 고치게 될 것들이다. "언제 정하나"는 날짜가 아니라 **조건**으로 적는다. 그 단계에 들어설 때 이 표를 확인한다.

| 항목 | 왜 미뤘나 | 언제 정하나(조건) | 지금 정해진 것 |
|---|---|---|---|
| Google 로그인 | v1은 아이디·비밀번호로 충분 | 시연 경로가 끝난 뒤(되면 좋음) | 아이디·비밀번호, 세션 쿠키(ADR-007) |
| 보관 기간·자동 삭제 | 2.1(자료 열람 범위)에 따라 달라짐 | 로드맵 6단계 | 삭제 표시 → 정리 작업이 실제 삭제. 정리 작업은 v1에서 뺐다([#30](https://github.com/best-vibing/cloze/issues/30)) |
| 관측성(로그·오류 추적·지표 수집 위치) | 서버 코드가 없음 | 로드맵 5단계(워커·저장소 착수) | 운영 지표 목록, `llm_calls` 기록, 폴백·영구 오류 경보 |
| 클라우드 배포(VPS 이전) | 시연까지는 시연 기기로 충분 | 평가 기준이 클라우드 배포를 요구할 때 | 같은 Compose, 공개 주소는 Funnel 또는 Caddy(ADR-007) |
| DB 백업·복구 절차 | 시연 기기 데이터는 발표 후 지움 | 클라우드로 옮길 때 | Alembic 마이그레이션은 결정됨(7장 `migrate`, DB가 처음 생기는 PR부터 적용) |
| CI(자동 검사) | 검사할 코드가 아직 없음 | **레포 골격과 같은 시기(1주차)**. 처음부터 모든 PR이 정적 분석을 통과하게 | 다섯 가지 검사([README 개발 환경](../README.md#개발-환경)). DB를 쓰는 테스트는 CI의 PostgreSQL 서비스 컨테이너에서 돌린다. 표시를 달아 건너뛰면 워커의 멱등 저장 테스트가 CI에서 한 번도 돌지 않기 때문이다. `ci.yml`에는 DB 세팅([#81](https://github.com/best-vibing/cloze/pull/81))에서 반영했다 |

## 10. 다음 행동

1. 2.1의 권장안 3건을 팀에서 확정한다.
2. 레포 골격과 파이썬·라이브러리 버전 고정(레포는 생성됨).
3. 모듈별 역할 분담: PDF 처리·좌표 추출 / LLM 선택·검증 / 프론트 오버레이·채점 화면 / 서버·DB·워커·개발 환경.
4. 로드맵 0단계(박스 뷰어)부터 CLI로 구현.
5. 로드맵 2단계를 마칠 때 품질 게이트 기준값을 보정한다([상세](design/selection-and-quality-gate.md) 2.5). 라벨 작업에 2명 이상 참여.

---

## 11. 출처

- PyMuPDF 라이선스: https://pypi.org/project/PyMuPDF/1.19.0/
- pypdfium2 라이선스: https://pypi.org/project/pypdfium2/
- pdfplumber 좌표 규약·글자 필드: https://github.com/jsvine/pdfplumber/blob/stable/README.md
- pdfplumber 라이선스(MIT): https://github.com/jsvine/pdfplumber/blob/stable/LICENSE.txt
- Gemini API 약관(무료/유료 데이터 사용): https://simonwillison.net/2024/Oct/17/gemini-terms-of-service
- Gemini 결제 연결 후 과금: https://discuss.ai.google.dev/t/clarification-on-gemini-api-free-tier-vs-paid-tier-after-billing-activation/96995
- arq 유지보수 전용 모드: https://github.com/python-arq/arq
- Taskiq 미들웨어(SimpleRetryMiddleware): https://taskiq-python.github.io/available-components/middlewares.html
- RedisStreamBroker 파라미터(`idle_timeout` 기본값, `XAUTOCLAIM`): https://github.com/taskiq-python/taskiq-redis/blob/master/taskiq_redis/redis_broker.py
- RedisStreamBroker 장시간 작업 재배달 이슈: https://github.com/taskiq-python/taskiq-redis/issues/101

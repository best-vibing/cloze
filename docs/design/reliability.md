# 상세 설계서 — 신뢰성(재시도·시간 설정·멱등성·한도)

- 상위 문서: [아키텍처 정의서](../architecture.md) 6장
- 관련 결정: [ADR-001 작업 큐](../decisions/ADR-001-task-queue-taskiq.md)

## 1. 실패 종류별 담당

| 상황 | 담당 | 동작 |
|---|---|---|
| 워커가 처리 중 죽음(배포, 메모리 초과) | RedisStreamBroker의 ack·재배달 | ack가 없으면 `idle_timeout` 후 다른 워커가 넘겨받아 재실행 [확인] |
| Gemini 5xx·408·타임아웃·네트워크 | `infra/gemini` | 대기 시간을 점점 늘리며(지수 백오프 + 무작위 지연) 같은 호출을 재시도. 최초 포함 최대 3회 [가설] |
| Gemini 429 분당 한도(RPM·TPM), 또는 어느 한도인지 모름 | `infra/gemini` | 응답의 `RetryInfo.retryDelay`만큼(없으면 지수 백오프) 기다린 뒤 재시도. 횟수와 대기 합계 상한은 [`Settings.gemini_rate_limit_*`](../../cloze/config.py). 끝내 실패하면 분당 한도는 `LLMTransientError`, 모르는 한도는 하루 한도로 보고 `LLMQuotaExhausted` [확인, 무료 등급 실측]. 모르는 한도로 끝난 경우는 아래 한도 플래그를 `Settings.gemini_unknown_quota_block_s`(기본 15분 [가설]) 동안 세운다 |
| Gemini 429 하루 한도(RPD) | `infra/gemini` → 파이프라인 | `QuotaFailure.quotaId`에 `PerDay`가 있으면 재시도하지 않고 `LLMQuotaExhausted`(`LLMPermanentError`의 하위 타입)로 올린다(오류 분류는 [`infra/gemini_errors`](../../cloze/infra/gemini_errors.py)의 `classify_api_error`). 파이프라인은 아래 영구 오류 줄과 같이 처리하고, 그만 부른 쪽부터 `PageResult.fallback_reason`에 `llm_quota`를 싣는다([`core/pipeline`](../../cloze/core/pipeline.py), 회귀 테스트 [`test_pipeline.py`](../../tests/test_pipeline.py)). 워커는 이 값을 세트의 `fallback_reason`에 저장하고 세트 조회가 내보낸다(아래 영구 오류 줄). 하루 한도는 프로젝트·모델마다 세고 태평양 시간 자정에 초기화된다(출처의 Rate limits) [가설: 하루 한도 응답은 아직 실측하지 못함. 실측은 하지 않기로 함, [#148](https://github.com/best-vibing/cloze/issues/148)] |
| 한도 플래그(위 두 줄의 `LLMQuotaExhausted` 뒤) | `infra/gemini` | 생성 요청이 `LLMQuotaExhausted`로 끝나면 모델 이름을 키로 플래그를 세운다. 만료는 하루 한도면 다음 태평양 시간(`America/Los_Angeles`) 자정, 모르는 한도면 위의 짧은 시간이다. 만료 전의 `ask_llm`은 전송 없이 바로 `LLMQuotaExhausted`를 올리고 `on_attempt`도 부르지 않는다(실제 요청이 아니므로 `llm_calls`에 남지 않는다). 재시도를 기다리던 요청도 다시 보내기 전에 플래그를 보고, 그사이 다른 요청이 플래그를 세웠으면 더 보내지 않고 `LLMQuotaExhausted`로 끝난다. `count_tokens`는 막지 않는다. 그래서 다음 세트와, 자동 분석이 한도에 걸린 세트의 쪽 선택도 Gemini를 부르지 않고 규칙 기반으로 간다. 저장소는 주입받는다([`QuotaFlagStore`](../../cloze/infra/gemini.py)). 주지 않으면 그 클라이언트만 쓰는 메모리 저장소(CLI·테스트용)다. 워커가 여러 프로세스에서 플래그를 함께 보는 저장소는 [`RedisQuotaFlagStore`](../../cloze/infra/quota_flags.py)다. 키 `cloze:gemini:quota:<모델 이름>`에 만료 시각을 두고 같은 시각까지 TTL을 걸며, 늦은 만료를 남기는 비교와 쓰기는 Lua 스크립트 하나로 원자적으로 한다. Redis가 멈추거나 끊기면 0.5초 [가설] 안에 포기하고 재시도하지 않으며, 플래그가 없는 것으로 보고 Gemini를 부른다(예외를 올리지 않고 WARNING 로그에 예외 종류만 남긴다). 워커는 세트마다 이 저장소를 만들어 `GeminiClient`에 넘기고 작업이 끝나면 닫는다([`cloze/worker/__init__.py`](../../cloze/worker/__init__.py)의 `process_set`). 그래서 앞 세트가 세운 플래그를 다음 세트와 다른 워커 프로세스가 본다. 테스트 [`test_gemini_quota_flag.py`](../../tests/test_gemini_quota_flag.py)(서머타임 시작·종료일 포함), [`test_quota_flags_redis.py`](../../tests/test_quota_flags_redis.py)(실제 Redis. CI는 Redis를 함께 띄운다), 워커 연결은 [`test_worker_run.py`](../../tests/test_worker_run.py) |
| 위 재시도가 모두 실패, 네트워크 끊김 | `SimpleRetryMiddleware` | `LLMTransientError` 같은 일시적 오류 예외를 던지면 같은 인자로 작업을 다시 보냄. `retry_on_error=True` 라벨이 붙은 작업에만 적용 [확인]. 몇 번까지 다시 할지는 1.1의 `run_count`가 정한다. 재실행 시 끝난 페이지는 건너뛴다(3절 5번) |
| 인증 실패·설정 오류·없는 모델 | 파이프라인 내부 | `LLMPermanentError`. 그 세트의 남은 페이지는 규칙 기반 선택기로 만든다(분석이면 기본 방식). 운영 경보 수단은 아직 없어서, Gemini를 그만 부르기로 한 쪽에서 세트마다 로그를 한 번 남긴다(하루 한도는 WARNING, 그 밖은 ERROR. [`core/pipeline`](../../cloze/core/pipeline.py)). 그만 부른 쪽부터 `PageResult.fallback_reason`에 `llm_unavailable`을 싣는다. 워커는 쪽을 저장하는 트랜잭션에서 세트의 `fallback_reason`이 비어 있을 때만 이 값을 쓴다. 처음 정해진 값은 같은 실행에서도, 재실행·겹친 실행에서도 바꾸지 않는다([`worker/run`](../../cloze/worker/run.py)의 `_save_fallback_reason`, 테스트 [`test_worker_run.py`](../../tests/test_worker_run.py)). 사용자에게는 `GET /blank-sets/{id}`의 코드값으로 알린다([데이터 계약](data-contract.md) 2절). 자료 분석 단계의 실패(응답 형식·허용값 오류 포함)는 기본 방식으로 넘어가며 예외 종류만 WARNING 로그로 남기고, 사용자에게 나가는 이유(`preset_reason`)는 고정 문장이다([`core/analyze`](../../cloze/core/analyze.py)의 `CALL_FAILED_REASON`). 다시 해도 같으므로 재시도하지 않는다. "LLM 장애로 서비스가 멈추지 않는다"는 원칙을 따른다 |
| Gemini 응답이 검증 실패, 응답 불량(`LLMInvalidResponse`) | 파이프라인 내부 | 오류를 붙여 1회 재시도 → 규칙 기반 폴백. **예외를 던지지 않는다**(던지면 미들웨어가 작업 전체를 다시 돌린다) |
| OCR 인식 실패, 잘못된 파일 | 파이프라인 내부 | 상태 `failed` + 사유 기록. 재시도할 의미가 없으므로 예외를 던지지 않음 |
| 자료 분석 실패 | 파이프라인 내부 | 기본 방식으로 진행하고 사유 기록([선택·품질 게이트](selection-and-quality-gate.md) 1절). 예외를 던지지 않음 |
| 품질 게이트 미달 | 파이프라인 내부 | 형식 검증 실패와 같은 경로([선택·품질 게이트](selection-and-quality-gate.md) 2.3). 예외를 던지지 않음 |
| Redis 재시작 | Redis AOF | 대기 중 작업 보존 |

정리하면 **작업이 예외를 던지는 경우는 "다시 하면 될 수도 있는" 일시적 오류뿐**이다.

참고: `SimpleRetryMiddleware`는 "Redis가 죽었을 때 재시도"가 아니라 "작업 실행 중 예외가 났을 때 재시도"다. 워커·Redis 장애 대응은 위 표의 Stream ack와 AOF가 맡는다.

### 1.1 모든 세트를 끝 상태로 보내는 규칙

위 표의 재시도와 재배달은 각자 횟수를 세므로, 그대로 두면 세트가 `running`에 남는 경로가 생긴다. 그래서 **실행 횟수의 기준을 Postgres 하나로 둔다.**

1. 작업을 시작하면 `blank_sets.run_count`를 1 올린다.
2. `run_count`가 상한(4회 [가설]: 첫 실행 + 재시도 2 + 재배달 여유 1)을 넘으면 처리하지 않고 `failed`(`processing_failed`)로 기록한 뒤 ack한다. 매번 워커를 죽이는 PDF가 끝없이 재배달되는 것(독 메시지)을 이 규칙이 끊는다. `run_count`는 무거운 처리 **전에** 커밋한다. 재시작한 워커가 수 초 안에 다시 읽으므로, 커밋 전에 죽으면 횟수가 오르지 않아 상한이 동작하지 않는다([ADR-013](../decisions/ADR-013-fast-redelivery-with-run-limit.md)).
3. 일시적 오류(`LLMTransientError`)나 작업 제한 시간 초과가 나면, `run_count`가 상한에 닿았으면 `failed`(`processing_failed`)로 기록하고 정상 종료한다. 아니면 예외를 다시 던져 재시도에 맡긴다. 미들웨어의 재시도 횟수는 이 상한보다 크게 둬서 판단을 Postgres 쪽이 하게 한다.
4. 정리 작업이 `queued`·`running`인 채로 `updated_at`이 30분 [가설] 넘게 멈춘 세트를 찾는다. Redis에서 작업이 사라진 경우(AOF가 저장하기 전의 재시작 등)다. 다시 등록하고, `run_count`가 상한이면 `failed`로 끝낸다. 같은 정리 작업이 DB 행이 없는 원본 파일(저장 뒤 DB 기록에 실패한 업로드)도 지운다. **재등록은 정리 작업 한 곳에서만 한다.** 워커 작업은 재등록하지 않는다. 정리 작업은 스케줄러 한 개가 주기적으로 등록한다([ADR-011](../decisions/ADR-011-periodic-jobs-scheduler.md)).

   **v1(12/9 시연)에는 정리 작업이 없다(#30).** 세트가 `running`·`queued`에 멈춘 채 진행률이 오르지 않으면(워커가 죽은 뒤 새 업로드가 없어 재배달이 일어나지 않는 경우 등) 사람이 보고 아래 명령으로 다시 등록한다. 끝 상태인 세트는 건너뛰고, 횟수 상한은 다시 받은 워커가 `run_count`로 판단한다. `--older-than`은 고르면서 `updated_at`을 지금으로 바꾸므로, 곧바로 다시 돌려도 같은 세트를 또 등록하지 않는다. 세트 ID로 돌리면 시간 조건이 없어 돌릴 때마다 등록한다. 등록이 중간에 실패하면 등록하지 못한 세트 ID를 출력하고 1로 끝나므로, 그 ID로 다시 실행한다.

   ```
   uv run python -m cloze.worker.requeue <세트 ID>         # 화면이나 로그에서 본 세트
   uv run python -m cloze.worker.requeue --older-than 30   # 30분 넘게 멈춘 queued·running 전부
   ```

   `queued` 세트의 `updated_at`은 만든 시각이다. 워커 하나가 8분짜리 세트를 차례로 처리하면 정상적으로 기다리는 세트도 금방 기준을 넘는다. `--older-than`을 쓰기 전에 대기열 길이(`redis-cli xlen taskiq`)와 워커 로그로 워커가 실제로 멈췄는지 먼저 본다. `running` 세트는 작업 제한 시간(8분)과 재배달 대기(15분)를 지나도 진행률이 그대로면 멈춘 것이다.

   시연 기기의 compose에서는 `docker compose exec worker` 뒤에 붙여 실행한다.

## 2. 시간 설정 (초기값)

| 설정 | 초기값 | 근거 |
|---|---|---|
| 업로드당 페이지 상한 | 30쪽 | 비용 통제 |
| 업로드 검사 하위 프로세스 | 제한 시간 5초, 메모리 256MB [가설] | API가 쪽수·암호화·JS 포함 여부를 읽을 때 파서를 API 프로세스 안에서 돌리지 않는다(파서 격리) |
| 작업 제한 시간 (Taskiq `timeout` 라벨) | 8분 | 30쪽 처리 시간을 측정한 뒤 조정 |
| `idle_timeout` (RedisStreamBroker) | 15분 | 기본값은 `600000`(밀리초, 10분). 이 시간 동안 ack가 없으면 `XAUTOCLAIM`으로 다른 워커가 넘겨받는다 [확인]. 단, **그 뒤 새 작업이 들어올 때** 넘겨받는다 [확인, [PR #91](https://github.com/best-vibing/cloze/pull/91)]. 같은 워커가 재시작하면 바로 다시 읽는다([ADR-013](../decisions/ADR-013-fast-redelivery-with-run-limit.md)) |
| Gemini 호출당 타임아웃 | 60초 | [설정 기본값](../../cloze/config.py). 실측 후 조정 |
| 이미지 서명 URL 만료 | 15분 [가설] | 만료되면 프론트가 세트를 다시 조회해 새 URL을 받는다. 설정 `CLOZE_IMAGE_URL_TTL_S`(기본 900) |

**규칙: 작업 제한 시간 < `idle_timeout`.** `idle_timeout`이 지나면 워커가 살아서 아직 처리 중이어도 작업이 다른 워커에 다시 넘어가 두 번 실행된다(장시간 작업에서 실제로 보고된 사례) [확인]. 30쪽 처리가 8분을 넘는 것으로 측정되면 작업을 페이지 묶음 단위로 쪼갠다.

30페이지를 동시 호출 4개, 호출당 60초로 처리하면 재시도 없이도 최악 약 8분(8묶음 × 60초)이 걸릴 수 있다. 재시도가 추가되면 작업 제한 시간을 초과할 수 있으므로 실측 후 조정해야 한다.

동시 호출 수는 `Settings.gemini_max_concurrency`(기본 4, 양수)로 설정한다. 세마포어는 실제 전송 중에만 점유하며 백오프 중에는 반납한다. 종료는 새 전송을 차단하고 진행 중 전송이 끝나면 연결을 닫는다. 대기 중인 호출은 재시도 시 영구 오류로 종료하며 연결을 다시 만들지 않는다.

생성과 토큰 계산은 같은 [GeminiClient 호출 경로](../../cloze/infra/gemini.py)를 공유한다. `count_tokens(prompt)`는 생성과 같은 설정 모델·인증으로 SDK의 비동기 `models.count_tokens(model=..., contents=...)`를 호출한다. `total_tokens` 검증, 오류 분류, 동시성 및 종료 정책은 코드가 기준이다. 재시도는 생성과 같다. 408·5xx·전송 오류는 최초 호출 포함 최대 3회, 429는 `Settings.gemini_rate_limit_attempts`회까지(기본 5회) 시도하고, 대기는 바로 아래 문단의 규칙을 따른다. 하루 한도 429는 재시도하지 않는다(1절 표). 계산 호출은 생성 호출과 별도로 기록해야 하며, 현재 운영 호출부와 기록 연결은 미구현이다.

429 재시도는 408·5xx와 따로 센다. 무료 등급에서 실측한 429는 분당 15회를 넘긴 요청에 `retryDelay` 59초를 돌려줬다. 1분 창이 풀리려면 1분 가까이 기다려야 하므로, 기본값은 한 호출이 429로 기다리는 합계를 1분 창 두 개(120초)까지로 두고 최초 포함 5회 시도, `retryDelay`가 없을 때의 백오프를 4·8·16·32초(합 60초)로 둔다. 값은 [`Settings`](../../cloze/config.py)가 기준이다. 남은 대기 한도보다 긴 `retryDelay`는 기다리지 않는다. 기다려도 실패가 정해져 있어 작업 제한 시간만 쓰기 때문이다. 한 호출의 대기가 상한에 묶여도 작업 하나는 여러 쪽을 처리하므로 작업 제한 시간(8분)을 넘을 수 있다. 그때는 작업 재실행이 끝난 페이지를 건너뛰고 이어서 처리한다(3절 5번).

## 3. 멱등성

Stream 방식은 "최소 한 번 실행"이므로 같은 작업이 두 번 돌 수 있다. 두 번 돌아도 결과가 같게 만든다.

1. 작업 시작 시 Postgres에서 빈칸 세트 상태를 확인하고, 이미 끝 상태(`done`·`partial`·`failed`)면 아무것도 하지 않고 종료(ack).
2. 빈칸·정답 저장은 빈칸 세트 ID 기준 upsert(또는 삭제 후 삽입을 한 트랜잭션으로).
3. 이미지 키를 `documents/{문서 ID}/blank_sets/{세트 ID}/{번호}.webp`([`storage.redacted_key`](../../cloze/infra/storage.py))로 고정해서 덮어써도 무해하게.
4. 모든 저장이 끝난 뒤에 상태를 `done`으로 바꾸고, 그다음 ack.
5. 페이지 하나가 끝날 때마다 그 페이지의 빈칸과 `blank_set_pages` 행을 한 트랜잭션으로 저장한다. 재실행 시 `blank_set_pages`에 행이 있는 페이지는 건너뛴다. 그래서 중복 실행되어도 Gemini는 아직 끝나지 않은 페이지만 부른다.
6. 페이지를 저장하기 전에 문서의 `deleted_at`을 확인한다. 삭제 표시가 있으면 저장하지 않고 `failed`(`document_deleted`)로 기록한 뒤 작업을 끝낸다(ack). 실제 삭제는 정리 작업이 맡는다(실행 주기는 보관 기간과 함께 결정). v1에는 정리 작업이 없다(#30).
7. 자동 모드의 분석 결과(`preset_applied`, `analysis`)는 **페이지를 처리하기 전에** 세트에 저장한다. 재실행 때는 분석을 다시 부르지 않고 저장된 값을 쓴다. 다시 부르면 LLM 결과가 달라져, 앞서 끝난 페이지와 남은 페이지가 서로 다른 방식으로 만들어질 수 있다.

## 4. 결과 백엔드

결과 백엔드는 붙이지 않았다([`cloze/worker/__init__.py`](../../cloze/worker/__init__.py)의 브로커에 결과 백엔드 설정이 없다). 그래서 Redis에 작업 결과가 쌓이지 않는다. 상태 조회 API는 Postgres만 읽는다.

## 5. 한도

순수 판정 함수는 [`cloze/core/usage_limits.py`](../../cloze/core/usage_limits.py)에 구현되어 있다. 호출자가 집계값과 양의 정수 한도를 제공하며, 함수는 환경 변수나 DB를 읽지 않는다. 집계량은 0 이상, 신규 요청 쪽수는 1 이상이어야 하며 bool은 허용하지 않는다. 한도와 같으면 허용하고 초과하면 해당 오류 코드를 반환한다. DB 집계·API·워커 연결과 한도 설정 로딩은 아직 구현되지 않았다.

아래 초기값은 `cloze/config`의 기본값으로 두고 환경 변수로 바꾼다. 수를 세는 곳은 모두 Postgres 조회로 한다. 이 규모에서는 Redis 카운터를 따로 두지 않는다. 동시에 들어온 두 요청이 한도를 한 번 넘길 수 있지만 감수한다.

| 층 | 한도 | 초기값 [가설] | 검사 위치 | 넘으면 |
|---|---|---|---|---|
| 업로드 | 파일 크기, 쪽수 | 20MB, 30쪽 | `api` | `file_too_large`, `too_many_pages` |
| 로그인 | 같은 아이디의 실패 횟수. IP 기준은 Funnel이 실제 접속 IP를 헤더로 넘겨준다는 것이 확인될 때만 더한다(아니면 모든 사용자가 한 IP로 보여 한 사람이 틀리면 전원이 막힘) | 1분에 5회 [가설] | `api`(프로세스 메모리. 인스턴스가 하나라 충분) | `too_many_login_attempts` |
| 사용자 하루 사용량 | 하루 처리 쪽수: 오늘 만든 모든 세트(다시 만들기·실패 포함)의 쪽수 합 + 이번 요청 쪽수 | 300쪽 | `api`(작업 등록 전) | `daily_limit_exceeded` |
| 사용자 동시 작업 | 진행 중(`queued`·`running`) 세트 수 | 2개 | `api` | `too_many_running` |
| 서비스 전체 비용 | 하루 Gemini 호출 수(`llm_calls`의 오늘 기록 + 진행 중 세트의 남은 쪽수 + 이번 요청 쪽수) | 실측 후 결정 | `api`(작업 등록 전) | `service_limit_exceeded`로 거절. 처리 도중에 끊지 않도록 등록 단계에서만 막는다 |
| 폴링 | 클라이언트 조회 간격 | 2초 | `frontend` | — |
| 워커 | 프로세스 하나당 동시 작업 | 1개(`--max-async-tasks 1`). 늘리려면 `--workers`로 프로세스를 늘린다. 컨테이너를 늘리면 컨슈머 이름이 겹친다([ADR-013](../decisions/ADR-013-fast-redelivery-with-run-limit.md)) | `worker` 설정 | 큐에서 대기 |
| 작업 안의 Gemini 호출 | 동시에 보내는 페이지 수 | 4개 | `infra/gemini`(세마포어) | 순서대로 대기 |

### 호출 기록과 페이지 예약량의 차이

현재 서비스 판정식은 `recorded_calls + remaining_pages + requested_pages`다. 뒤의 두 항은 **페이지당 호출 1회로 환산한 예약 추정치**이며 실제 호출 수의 상한을 보장하지 않는다. 자동 분석, 형식·품질 재시도, infra의 일시적 오류 재시도로 한 페이지에 여러 생성 호출이 생길 수 있고, 규칙 기반 처리에서는 생성 호출이 없을 수도 있다. 판정 함수는 전달받은 정수만 합산하며 이 차이를 보정하지 않는다.

- [PR #64](https://github.com/best-vibing/cloze/pull/64)의 `LLMAttempt`/`on_attempt`는 완료된 생성 시도별 기록이다. 일시적 오류 뒤 성공해도 각 시도(`transient`, `ok`)를 모두 집계해야 하며, `invalid`·`permanent`·`quota`도 성공 기록만으로 걸러서는 안 된다. `quota`는 하루 한도 429 시도이며 재시도하지 않는다. SDK 내부 재시도는 꺼져 있고 클라이언트는 408·5xx·전송 오류는 최초 포함 최대 3회, 429는 `Settings.gemini_rate_limit_attempts`회까지 시도한다(2절). 그래서 429가 이어지면 한 페이지에 생성 시도 기록이 3건보다 많이 생길 수 있다. 429 시도도 제공자가 요청 한도에 센 요청이므로 기록에서 빼지 않는다. [PR #69](https://github.com/best-vibing/cloze/pull/69)는 이 클라이언트의 회귀 검증을 보완한다.
- [PR #70](https://github.com/best-vibing/cloze/pull/70)의 `count_tokens()`는 생성 전용 `on_attempt`에 기록되지 않는다. 계산한 입력 토큰 수, 생성 응답의 실제 `usage_metadata`, 생성 시도 건수는 서로 다른 지표다. 토큰 수를 호출 수 대신 더하지 않는다. 토큰 계산 API 요청을 서비스 한도에 포함할지는 미정이며 별도 기록 저장도 후속 작업이다.
- `on_attempt`는 선택적 콜백이며 DB 저장 자체가 아니다. 전송 중 취소·프로세스 종료, 콜백 누락·저장 실패 시 실제 요청과 저장 건수가 달라질 수 있다. 제공자에 도달했는지 불명확한 실패까지 제공자의 과금·쿼터 건수와 같다고 보장하지 않는다.
- 이미 완료된 페이지를 남은 쪽수에 계속 넣으면 과다 예약한다. 반대로 호출 기록이 먼저 저장되고 페이지 완료가 아직 저장되지 않은 구간에는 해당 페이지의 기록과 예약량이 함께 포함될 수 있다. 재시도 기록을 페이지 단위로 합치면 실제 시도는 누락된다. 집계의 일관된 조회 시점, 완료 페이지 제외, 멱등 저장과 취소·저장 실패 처리는 #52 및 API 연결에서 검증한다.
- 날짜 경계·시간대, 분석·재시도 예약량, 토큰 계산 호출 포함 여부, 실제 호출 기록과 예약 해제 시점의 정책은 후속 합의가 필요하다. 이번 PR에서는 환산 계수나 추가 예약량을 임의로 확정하지 않는다. 동시에 같은 집계값을 읽은 요청들이 각각 허용될 수 있으며, 위 설계가 감수하는 경합은 순수 함수로 방지할 수 없다.

입력 계약은 모든 공개 함수에서 동일하다. bool을 포함한 비정수는 `TypeError`, 음수와 허용되지 않는 0은 `ValueError`다. Python 정수에는 임의의 상한을 추가하지 않으며 큰 정수도 같은 계산식으로 판정한다. 집계값이 실제 DB 상태를 반영하는지는 호출자의 책임이다.

### 5.1 발표 설정

발표 때는 청중이 시연 계정 하나를 같이 쓰거나 각자 로그인해 업로드까지 해 본다. 한도가 계정 단위라 그대로 두면 몇 명만 올려도 막히고, 워커가 하나라 대기열이 길어진다. 환경 변수로 아래처럼 바꿔 다시 띄운다.

| 설정 | 평소 | 발표 때 [가설] | 이유 |
|---|---|---|---|
| 사용자 진행 중 세트 | 2 | 20 | 계정을 같이 써도 막히지 않게 |
| 사용자 하루 쪽수 | 300 | 1,000 | 같은 이유 |
| 업로드당 쪽수 상한 | 30 | 5 | 대기열을 짧게. 체험에는 몇 쪽이면 충분 |
| 워커 수 | 1 | 시연 기기 메모리가 허락하는 만큼(2~3) | 동시에 처리 |
| 서비스 전체 하루 Gemini 호출 | 실측 후 결정 | **그대로** | 비용 상한은 발표 때도 유지 |

계정을 같이 쓰면 "내 문서"에 다른 청중의 업로드가 보인다. 발표 때 샘플 PDF만 쓰도록 안내하고, 끝나면 시연 계정을 지운다. 문서와 세션까지 정리할 `delete-user`는 아직 구현되지 않았다([`cloze/cli/accounts.py`](../../cloze/cli/accounts.py)).

**제약:** 동시 호출 상한 4 × 워커 수가 사용하는 Gemini 요금제의 분당 요청 한도(RPM)보다 작아야 한다.

## 6. 남은 확인 사항

| 항목 | 상태 |
|---|---|
| `RedisAsyncResultBackend` 만료 설정 방법 | 해당 없음(결과 백엔드를 쓰지 않음, 4절) |
| 30쪽 처리 시간 실측 → 작업 제한 시간·`idle_timeout` 조정 | 로드맵 5단계에서 측정 |
| 사용할 Gemini 요금제의 분당 요청 한도(RPM) | [미확인] |
| taskiq 워커의 동시 작업 수 설정 옵션 이름 | `--max-async-tasks`([`deploy/compose.yml`](../../deploy/compose.yml)의 `worker`) |
| 한도 초기값(5절) | 스파이크 실측 후 조정 |
| Funnel이 실제 접속 IP를 헤더로 넘기는지 | [확인 필요] 1주차 Funnel 시험 때 |
| Secure 쿠키가 로컬 개발(`http://localhost`)에서 붙는지 | [확인 필요] 안 되면 `CLOZE_COOKIE_SECURE`를 끔 |
| 시연 기기에서 워커 몇 개까지 돌릴 수 있는지 | 5주차에 실측 |

## 출처

- Taskiq 미들웨어(SimpleRetryMiddleware): https://taskiq-python.github.io/available-components/middlewares.html
- RedisStreamBroker 파라미터(`idle_timeout` 기본값, `XAUTOCLAIM`): https://github.com/taskiq-python/taskiq-redis/blob/master/taskiq_redis/redis_broker.py
- RedisStreamBroker 장시간 작업 재배달 이슈: https://github.com/taskiq-python/taskiq-redis/issues/101
- Gemini 요청 한도(한도 종류, 프로젝트 단위, 하루 한도 초기화 시각): https://ai.google.dev/gemini-api/docs/rate-limits

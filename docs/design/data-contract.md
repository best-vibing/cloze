# 상세 설계서 — 데이터 계약(core 데이터 모양·API·오류 코드)

- 상위 문서: [아키텍처 정의서](../architecture.md) 3장
- 관련 결정: [ADR-006 식별자와 접근 노출](../decisions/ADR-006-ids-and-not-found.md)
- 상태: **버전 0.** 스파이크(로드맵 0~2단계)가 끝나면 한 번 고친다. 필드를 더하기는 쉽고 빼기는 어려우므로 확실히 쓰는 것만 넣었다.
- 소유: `cloze/core/models`는 팀 공동 소유. 바꿀 때는 PR 리뷰를 받는다.

## 1. core 계약

### 1.1 정책(Policy): 파이프라인의 입력

| 필드 | 값 | 기본값 |
|---|---|---|
| `preset` | `auto` / `vocab`(어휘 문맥) / `concept`(개념 용어) / `number`(수치·날짜) / `definition`(정의) | `auto` |
| `density` | 단어 100개당 빈칸 수 | 프리셋별 기본값 [가설] |
| `language` | `auto` / `en` / `ko` | `auto` |
| `include_numbers` | 숫자를 빈칸 후보에 넣을지 | `number` 프리셋만 `true` |
| `seed` | 정수. 서버가 무작위로 정한다 | — |

머리글·바닥글 같은 제외 영역은 정책이 아니라 `filter` 규칙으로 둔다.

### 1.2 단계 사이 계약

| 단계 | 입력 | 출력 | 담당 |
|---|---|---|---|
| `extract` | PDF 바이트 | 페이지마다 `{page 정보, 이미지(메모리), tokens}` | PDF 처리 |
| `filter` | **문서 전체 페이지**의 tokens, 정책 | 페이지마다 `{후보 token id 목록, 제외한 id와 사유}` | LLM·검증 |
| `analyze` | 대표 페이지 tokens, `ask_llm` | `{doc_type, preset, reason, source: llm / default}` | LLM·검증 |
| `select` | 페이지 tokens, 후보 id, 정책, `ask_llm`, 직전 실패 사유(재시도 때), 피할 token id(같은 문서의 이전 세트에서 쓴 것) | `{spans: [[token id…]], 칸별 type·hint·variants, source: gemini / rule}` | LLM·검증 |
| `gate` | 페이지 tokens, select 결과, 정책 | `{blanks, 탈락 칸과 사유, quality, passed}`. blanks마다 `order`(페이지 안 읽는 순서: 줄 → x좌표), `answer_group`(**같은 페이지 안**에서 같은 정답인 칸끼리), 토큰에서 가져온 글자 크기를 채운다. 색 처리 단계는 아래 설명 참조 | LLM·검증 |
| `redact` | 페이지 이미지, blanks의 bbox | 가린 이미지, 칸마다 칠한 색(`style.bg_color`로 들어감). 빈칸이 없어도 가린 이미지를 만든다 | PDF 처리 |
| `pipeline.prepare` | PDF 바이트 | 문서 추출 결과(페이지별 page 정보·이미지·tokens). 워커는 이것을 L2로 저장한다 | 공동 |
| `pipeline.build` | 문서 추출 결과(새로 만든 것 또는 저장된 것), 정책, `ask_llm`, 건너뛸 페이지 번호, 저장된 분석 결과(있으면), 피할 token id | 페이지별 결과(1.4)를 **한 페이지씩 차례로 내보낸다.** 워커는 받는 대로 저장한다(L4) | 공동 |

규칙 기반 선택기(`select/rule`)는 `ask_llm` 대신 문서 통계(`doc_stats`: 정규화한 단어의 빈도, 제목급 줄의 단어)를 받는다.

`spans`의 칸 하나는 토큰 하나이거나, 같은 줄에서 id가 이어진 여러 토큰(구)이다. 규칙 기반 선택기와 Gemini 선택기 모두 구를 만든다. 게이트는 구를 받되 같은 줄에서 id가 이어지지 않거나 최대 길이([`MAX_PHRASE_TOKENS`](../../cloze/core/phrase.py))를 넘으면 `invalid_span`으로, 문장 조각이면(구를 끊는 조건, [#130](https://github.com/best-vibing/cloze/issues/130)) `phrase_break`로 버린다([선택 3절](selection-and-quality-gate.md#3-프롬프트-입력-형식)).

추출 토큰(`Token`)과 선택기 출력(`Selection`)의 필드·허용값은 [`core/models.py`](../../cloze/core/models.py)가 기준이다. 선택기 출력의 `source`는 `gemini / rule`이며, 페이지 결과의 `selection.source`와는 구분한다(1.4절). 빈칸이 없을 때의 `none`은 파이프라인이 붙이며 `Selection` 모델에는 포함하지 않는다.

`Token`에는 `font_color`, `conf`, `block_id`를 두지 않는다([Issue #41 팀 합의](https://github.com/best-vibing/cloze/issues/41#issuecomment-6818882350)). 색은 토큰 필드가 아니라 `blanks[].style`을 채우는 별도 처리 단계에서 다루며, redact가 칠할 때 계산한다. 구체적인 style 조립 방식은 [PR #94](https://github.com/best-vibing/cloze/pull/94)의 후속 합의 사항이다.

[게이트](../../cloze/core/gate.py)는 같은 페이지의 후보·제외 사유도 받는다. 게이트가 반환한
`GateBlank`의 스타일에는 글자 크기 비율만 있다. 최종 `Blank`에는 이미지 처리에서 얻은
글자색과 redact가 반환한 배경색을 채워야 한다.

[`pipeline`](../../cloze/core/pipeline.py)의 `prepare`는 다시 만들기에 재사용할 페이지를 반환하고(L2), `analyze_document`는 워커가 페이지 생성 전에 저장할 자동 분석 결과를 반환한다. `build`는 완료된 페이지를 건너뛰고(L4), 페이지별 이전 토큰 ID와 호출 기록기가 적용된 `ask_llm_for`를 사용한다. 워커는 결과를 받은 순서대로 저장할 수 있다.

`pipeline.analyze_document`는 호출자가 전달한 `count_tokens`를 [자동 분석기의 토큰 예산 검사](selection-and-quality-gate.md#1-자료-분석-제작-방식이-auto일-때)에 사용한다. 계산과 생성 호출의 기록은 호출자가 맡는다.

`filter`가 문서 전체를 받는 이유: 머리글·바닥글은 여러 페이지에서 같은 위치에 반복되는 글로 판정하므로 한 페이지만 봐서는 알 수 없다. 기준을 넘는 위치 묶음은 모두 뺀다(두 장 모아찍기 PDF는 바닥글이 한 쪽에 두 번 나온다). 그렇게 확인된 바닥글 문구로 문서의 다른 곳(표지 등)에서 **줄 전체가 바닥글 구절로만 이루어져 있으면** 그 줄의 토큰도 `footer_phrase`로 뺀다. 본문 문장 속에 같은 구절이 나오면("Vibe coding is a way …") 학습 내용이므로 후보로 남긴다. 구절은 바닥글 줄을 구분 기호나 큰 간격으로 나눈 것이고, 토큰 두 개 이상인 구절만 맞춘다. 한 단어로 맞추면 본문의 정상 단어까지 빠지기 때문이다. 비교는 `word_key`(대소문자·앞뒤 부호·조사 무시)로 한다. 값과 규칙은 [`core/filter`](../../cloze/core/filter.py)가 기준이다.

문제·예시 슬라이드의 토큰은 `question_region`으로 뺀다([`core/question_region`](../../cloze/core/question_region.py)). 줄 첫 토큰이 표시 단어(`Example`, `Exercise`, `Q1`, `문제`, `예제` 등)이고 줄 전체이거나 `:`·`.`·`)`로 끝나거나 번호가 따라올 때만 맞춘다("for example, …"처럼 문장 안의 단어는 아니다). 판별은 쪽이 아니라 슬라이드 영역 단위다. 경계는 반복 머리글·바닥글 중 글자가 가장 작은 줄의 세로 위치이고, 한 쪽에 슬라이드가 한 장이면 쪽 전체가 영역이다. 표시 줄이 영역의 첫 줄(제목 자리, 반복 머리글·바닥글 줄은 건너뜀)일 때만 영역 전체를 뺀다. 본문 중간의 표시 줄("Example: learning rate …")이나 경계 단서가 없을 때는 표시 줄과 바로 이어지는 문단만 뺀다. 개념 슬라이드의 빈칸을 잃지 않기 위해 덜 빼는 쪽을 택했다. `question_region`과 `noncontent` 제외 수는 품질 게이트와 규칙 선택기가 목표 개수의 분모에서 뺀다([선택·게이트 2.2](selection-and-quality-gate.md#22-페이지-단위)).

`python -m cloze.cli pipeline <pdf> --out <dir> --dump-stages`는 중간 결과 JSON과 결과 이미지를 저장한다. `--rule-only`를 추가하면 외부 호출 없이 규칙 기반으로 확인할 수 있다.

### 1.3 `ask_llm` 인터페이스와 오류 구분

```
ask_llm(prompt: 문자열, schema: 응답 JSON 스키마, image: 선택) → 파싱된 dict
```

Gemini 선택기는 선택적 키워드 `seed`와 `temperature`를 함께 넘긴다. 기존 분석 호출은
이 값을 생략하며, 생성 기록·오류 분류·토큰 계산은 같은 클라이언트를 계속 사용한다.

오류 종류는 `cloze/core/errors`에 정의하고, `infra/gemini`가 실제 오류를 이 종류로 바꿔 던진다(infra가 core를 import하는 방향이라 의존 규칙에 맞는다).

| 오류 | 언제 | `pipeline`의 처리 | 작업 결과 |
|---|---|---|---|
| `LLMTransientError` | 5xx·408·타임아웃이 infra 재시도(3회) 뒤에도 계속되거나, 분당 한도 429가 대기 상한까지 계속됨([신뢰성 설계](reliability.md) 1·2절) | 잡지 않고 올려 보낸다 | 작업 재실행(끝난 페이지는 건너뜀) |
| `LLMQuotaExhausted` (`LLMPermanentError`의 하위 타입) | 하루 한도 429, 또는 어느 한도인지 모르는 429가 대기 상한까지 계속됨. 또는 앞선 호출이 세운 한도 플래그가 아직 살아 있음(이때는 전송하지 않고 `on_attempt`도 부르지 않는다. [신뢰성 설계](reliability.md) 1절) | `LLMPermanentError`와 같다. 그만 부른 쪽부터 `PageResult.fallback_reason = "llm_quota"` | 계속 진행. 세트의 `fallback_reason`이 `llm_quota`(아래 2절). WARNING 로그 |
| `LLMInvalidResponse` | 응답을 파싱할 수 없거나 스키마와 다름 | 검증 실패로 취급: 사유를 붙여 1회 재시도 → 규칙 기반 | 계속 진행 |
| `LLMPermanentError` | 인증 실패, 설정 오류, 없는 모델 | 그 세트의 남은 페이지는 LLM을 부르지 않고 규칙 기반으로 만든다. 그만 부른 쪽부터 `PageResult.fallback_reason = "llm_unavailable"`. 분석이면 기본 방식(사용자용 `reason`은 고정 문장, 예외 종류는 로그에만) | 계속 진행. 세트의 `fallback_reason`이 `llm_unavailable`(아래 2절). ERROR 로그(경보 수단은 아직 없음, [신뢰성 설계](reliability.md) 1절) |

#### 생성 시도 기록 (선택)

`GeminiClient.ask_llm(prompt, schema, image=None, *, on_attempt=None)`의 반환값은
기존과 같은 검증된 dict다. `on_attempt: Callable[[LLMAttempt], None] | None`은
완료된 전송 시도마다 한 번 호출되는 동기 콜백이며, 자료형의 기준은
[`LLMAttempt`와 `GeminiResponse`](../../cloze/infra/gemini.py)다.
`attempt`는 ask_llm 호출마다 1부터 시작하고 `outcome`은 `ok`, `invalid`,
`transient`, `permanent`, `quota`다. 파싱·스키마 실패도 `invalid`로 기록한다.
`quota`는 그 응답이 하루 한도라고 밝힌 429다. 분당 한도와 어느 한도인지 모르는 429는
시도 당시 `transient`로 기록하며, 모르는 429가 계속되어 최종 예외가 `LLMQuotaExhausted`가
되어도 앞선 기록은 바꾸지 않는다.
`latency_ms`는 단조 시계로 잰 시도 시간이며 슬롯 대기·백오프·콜백 시간은 제외한다.
`model`은 설정된 생성 모델이다. `input_tokens`/`output_tokens`는 SDK의 실제
`usage_metadata.prompt_token_count`/`candidates_token_count`이며 추론 토큰은 합산하지 않는다.
누락·비정상 값은 None, 실제 0은 0이다. `count_tokens()`의 사전 추정값을 사용하지 않는다.
기존 문자열 Fake Transport도 지원하며 그 사용량은 None이다.
취소는 그대로 전파하고 취소된 전송·입력 검증·종료 후 요청 거절에는 완료 기록을 만들지 않는다.
콜백 예외는 그대로 전파하며 추가 전송하지 않는다. 워커 콜백은 빠르게 기록을 수집해야 한다.

#### 오류 보호와 종료 경계

`ask_llm()`과 `aclose()`가 변환하는 알려진 Gemini 오류는 원본 `__context__`,
`__cause__`, 전송 traceback을 분리한다. 체인을 직접 읽는 로거에도 키·본문을 전달하지 않는다.
콜백과 예상하지 못한 프로그래밍 오류는 호출자 책임이며 로컬 변수 전체 덤프는 보호 범위가 아니다.
요청 구성 단계의 오류는 영구 오류, 응답 검증은 invalid로 유지한다. 단, SDK의
`generate_content()` 내부 ValueError/ValidationError는 요청/응답 발생 단계를 판별할 수 없어
기존 `LLMInvalidResponse` 분류를 유지한다. 단계별 SDK 지원 없이 전부 영구 오류로 바꾸지 않는다.

`aclose()`는 활성 전송을 기다리고 새 요청을 거절한다. 백오프·슬롯 대기는 기다리지 않으며
다음 진입 시 기존 `LLMPermanentError("Gemini client is closed")`로 끝난다.
종료와 인증 오류를 별도 타입으로 구분하는 계약은 팀 합의가 필요하다.
전송·종료 안의 같은 Task에서 재진입한 종료는 영구 오류로 즉시 거절한다.
별도 Task를 만든 뒤 서로 기다리는 간접 순환은 탐지하지 못하므로 외부 수명 코드에서 종료한다.
종료의 API 상태 코드는 기존 분류, 네트워크·타임아웃은 transient, 종료 설정 ValueError는
permanent로 전달한다. 종료는 자동 재시도하거나 생성 기록을 추가하지 않는다.
실패·취소 후 연결을 남겨 명시적 `aclose()` 재호출로 정리할 수 있다.

### 1.4 페이지 결과(최종 출력)

`pipeline`의 출력이다. `cli`는 이 모양을 JSON 파일로 저장하고, 프론트 스파이크는 이 파일을 가짜 데이터로 쓴다.

`tokens`의 필드 정의와 `word_bbox`의 의미·기본값은 [`Token`](../../cloze/core/models.py)이 기준이다. 토큰 id는 페이지 안에서만 고유하며 LLM과도 이 id로 주고받는다. `word_bbox`가 없는 옛 추출 결과는 추출 버전이 달라 L2에서 재사용하지 않는다([PR #74](https://github.com/best-vibing/cloze/pull/74)).

```json
{
  "schema_version": 2,
  "page": {"page_no": 3, "width_pt": 720, "height_pt": 540, "source": "textlayer"},
  "tokens": [
    {"id": 12, "text": "Mitochondria,", "bbox": [0.12, 0.31, 0.30, 0.35], "word_bbox": [0.12, 0.31, 0.29, 0.35],
     "line_id": 4, "font_size": 18.0, "fontname": "Helvetica-Bold"}
  ],
  "blanks": [
    {"token_ids": [12], "answer": "Mitochondria", "bbox": [0.115, 0.305, 0.295, 0.355],
     "type": "term", "hint": "세포 소기관", "variants": [], "near_variants": [], "answer_group": null,
     "style": {"font_size_ratio": 0.025, "font_color": "#1a1a1a", "bg_color": "#ffffff"}}
  ],
  "selection": {"source": "gemini", "attempts": 1, "quality": {"survival_ratio": 0.8}}
}
```

| 필드 | 뜻 |
|---|---|
| `schema_version` | 계약 버전. 현재 값은 [`core/models.py`의 `SCHEMA_VERSION`](../../cloze/core/models.py)이 기준이다. 2: `tokens[].word_bbox` 추가([PR #74](https://github.com/best-vibing/cloze/pull/74)). 이번 문서 수정에서는 바꾸지 않는다 |
| `page.source` | `textlayer` 또는 `ocr` |
| `bbox` | `[x0, y0, x1, y1]`, 페이지 기준 0~1, 좌상단 원점 |
| `blanks[].answer` | 묶인 토큰마다 원문에서 앞뒤 문장 부호를 떼고 공백으로 이은 글자. 구 빈칸이면 `"oxidative phosphorylation"`처럼 여러 단어다. 한국어 조사는 떼지 않는다(어절 단위, [채점 1.1](grading-and-overlay.md#11-판정-순서)) |
| `blanks[].bbox` | 묶인 토큰 `word_bbox`(없으면 `bbox`)의 합집합 + 패딩. 문장 부호는 칠하지 않는다. 부호를 뗀 변에는 패딩을 붙이지 않는다(패딩이 글자와 부호 사이 여백보다 커서 부호를 덮기 때문) |
| `blanks[].type` | `text`, `number`, `term` |
| `blanks[].style` | 입력칸 표시 정보(글자 크기 비율·글자색·배경색). [채점·입력칸 표시](grading-and-overlay.md) 3.1 |
| `selection.source` | `gemini`, `rule`(규칙 기반), `none`(게이트 미달 등으로 빈칸이 없을 때 파이프라인이 부여) |

[`PageResult`](../../cloze/core/pipeline.py)에는 위 파일에 쓰지 않는 `fallback_reason`(`null`·`"llm_quota"`·`"llm_unavailable"`)이 있다. 그 세트에서 Gemini를 영구 오류로 그만 부른 이유이고, 그만 부른 쪽부터 남은 모든 쪽에 같은 값이 들어간다(1.3 표). `selection.source`의 뜻은 그대로다. 워커가 처음 나온 값을 세트에 저장하고, `GET /blank-sets/{id}`가 내보낸다(2절).

## 2. API

모든 ID는 무작위 UUID다. 작업 ID와 빈칸 세트 ID는 같다(ADR-006).

**중복 요청 방지:** 세트를 만드는 두 요청(`POST /documents`, `POST /documents/{id}/blank-sets`)은 `Idempotency-Key` 헤더를 받는다. 클라이언트가 사용자 동작 한 번마다 UUID 하나를 만들어 보내고, 같은 키로 다시 오면 서버는 새로 만들지 않고 기존 세트를 돌려준다. 다시 만들기의 seed는 서버가 무작위로 정하므로, seed로는 중복 클릭을 막을 수 없기 때문이다. 같은 키에 **다른 내용**(다른 파일, 다른 방식)이 오면 `invalid_request`로 거절한다. 이를 위해 요청 내용의 지문(업로드는 파일 sha256과 방식, 다시 만들기는 문서 ID와 방식)을 세트에 함께 저장한다.

| API | 요청 | 성공 응답 |
|---|---|---|
| `POST /auth/login` | `{login_id, password}` | `204`. 서명된 세션 쿠키(HttpOnly, Secure, SameSite=Lax, 7일 [가설]) 발급. 틀리면 `invalid_credentials` |
| `GET /auth/signup` | 없음 | 회원가입이 활성화됐으면 `204`, 비활성화 상태이면 `404` |
| `POST /auth/signup` | `{login_id, display_name, password}` | `201 {login_id}`. 가입 후 로그인으로 세션을 발급받는다. 중복 아이디는 `login_id_taken` |
| `POST /auth/logout` | — | `204`. 쿠키 삭제 |
| `GET /images/{key}` | 쿼리 `exp`(만료 시각), `sig`(서명) | `200` 가린 이미지(`image/webp`). 서명이 맞고 만료 전이며, 요청자가 소유자이고 문서가 삭제 표시되지 않았을 때만. 아니면 `not_found`. `blank_set_pages`에 있는 키만 내보내므로 원본 PDF·원본 쪽 이미지는 서명이 맞아도 `not_found` |
| `POST /documents` | multipart: `file`, `preset`(기본 `auto`). 헤더 `Idempotency-Key` | `202` `{document_id, blank_set_id}`. 같은 사용자가 같은 PDF를 올리면 기존 `document_id`를 돌려준다 |
| `POST /documents/{id}/blank-sets` | `{preset}`. 헤더 `Idempotency-Key` | `202` `{blank_set_id}`. 같은 요청 키면 기존 세트 ID |
| `GET /documents` | — | `200` 내 문서 목록 `[{document_id, filename, blank_sets}]`. `blank_sets`는 그 문서의 세트 요약 배열(`blank_set_id`, `preset_applied`, `status`, `created_at`). 세트가 하나도 없는 문서(작업 등록에 실패해 세트를 지운 문서)는 넣지 않는다 |
| `GET /blank-sets/{id}` | — | `200` 아래 예시. 폴링 겸용 |
| `POST /blank-sets/{id}/attempts` | `{answers: {blank_id: 입력}}` | `200` `{attempt_id, results: {blank_id: correct / near / wrong}, score, after_reveal}`. 횟수 제한 없음 |
| `GET /blank-sets/{id}/attempts` | — | `200` 내 시도 목록 `[{attempt_id, submitted_at, score, after_reveal, revealed_at}]`. 처음 풀이와 복습을 나눠 볼 때 쓴다 |
| `POST /attempts/{id}/reveal` | — | `200` `{answers: {blank_id: 정답}}`. 제출한 시도라면 언제든. 공개 시각을 그 시도에 기록하므로 `GET`이 아니다(미리 불러오기나 새로고침으로 공개 기록이 생기지 않게) |
| `DELETE /documents/{id}` | — | `204`. 삭제 표시(`deleted_at`)를 하고 바로 응답한다. 이후 목록·조회에서 보이지 않고, 세트·빈칸·시도·이미지의 실제 삭제는 정리 작업이 한다. **v1(12/9)에는 정리 작업이 없어(#30) 행과 파일이 디스크에 남는다.** 같은 요청 키로 다시 보낸 업로드·다시 만들기도 `not_found`다 |

`GET /blank-sets/{id}` 응답 예시(완료 시). **정답은 들어 있지 않다.**

```json
{
  "blank_set_id": "6f1c…",
  "document_id": "3b7d…",
  "status": "done",
  "progress": {"done": 12, "total": 12},
  "preset_requested": "auto",
  "preset_applied": "concept",
  "preset_reason": "강의 슬라이드로 보여 개념 용어 방식을 골랐어요",
  "fallback_reason": null,
  "pages": [
    {"page_no": 1, "image_url": "/images/…?exp=…&sig=…(짧게 만료되는 서명 URL)", "width_pt": 720, "height_pt": 540,
     "blanks": [{"blank_id": "9a2e…", "order": 1, "bbox": [0.115, 0.305, 0.295, 0.355], "type": "term", "hint": "세포 소기관",
                 "style": {"font_size_ratio": 0.025, "font_color": "#1a1a1a", "bg_color": "#ffffff"}}]}
  ]
}
```

`partial` 예시. 12쪽 중 2쪽(2쪽·7쪽)이 실패한 경우다. `pages`에는 성공한 쪽 10개가 들어가고, 실패한 쪽이 빠져 `page_no`가 이어지지 않는다(아래는 앞의 두 항목만 보였다). 처리 중에 Gemini 하루 한도에 걸려 일부 쪽을 규칙 기반으로 만들었다(`fallback_reason`).

```json
{
  "blank_set_id": "6f1c…",
  "document_id": "3b7d…",
  "status": "partial",
  "progress": {"done": 12, "total": 12},
  "preset_requested": "auto",
  "preset_applied": "concept",
  "preset_reason": "강의 슬라이드로 보여 개념 용어 방식을 골랐어요",
  "fallback_reason": "llm_quota",
  "pages": [
    {"page_no": 1, "image_url": "/images/…", "width_pt": 720, "height_pt": 540, "blanks": [/* … */]},
    {"page_no": 3, "image_url": "/images/…", "width_pt": 720, "height_pt": 540, "blanks": [/* … */]}
  ]
}
```

`failed` 예시. 결과가 없으므로 `pages`는 비어 있고 `error`가 들어간다. `preset_applied`·`preset_reason`은 분석 전에 끝났으면 `null`이다.

```json
{
  "blank_set_id": "6f1c…",
  "document_id": "3b7d…",
  "status": "failed",
  "progress": {"done": 12, "total": 12},
  "preset_requested": "auto",
  "preset_applied": null,
  "preset_reason": null,
  "fallback_reason": null,
  "pages": [],
  "error": {"code": "unreadable_pdf", "message": "인식이 잘 안 됐어요, 다시 올려 주세요."}
}
```

**인증:** 웹 페이지, 헬스 체크, `/auth/login`, 활성화된 `/auth/signup`은 세션 없이 접근할 수 있다. 인증이 필요한 요청은 서버가 사용자의 존재와 쿠키의 `session_version`을 확인한다. 상태를 바꾸는 요청은 `Origin`이 자기 주소(설정 `CLOZE_PUBLIC_ORIGIN`)일 때만 받는다(CSRF 방어). 헤더가 없거나 다르면 `forbidden_origin`. 쿠키의 Secure 속성은 설정 `CLOZE_COOKIE_SECURE`(기본 켬)로 로컬 개발에서만 끌 수 있다.

**계정 관리:** 기본값은 CLI 발급이다([ADR-014](../decisions/ADR-014-optional-web-signup.md)). `CLOZE_SIGNUP_ENABLED=true`로 회원가입을 켜면 IP별 가입 시도를 제한한다. 횟수는 `CLOZE_SIGNUP_LIMIT`, 시간은 초 단위의 `CLOZE_SIGNUP_WINDOW_S`로 설정하며 기본값은 [설정 코드](../../cloze/config.py)를 따른다. 운영 Compose에서는 신뢰한 게이트웨이가 전달한 클라이언트 IP를 사용한다. 전달 헤더가 없으면 직접 연결 주소를 사용하므로 같은 프록시를 거치는 요청이 한도를 공유한다. 가입 아이디는 대소문자를 구분하고 영문·숫자·밑줄·하이픈 3~64자다. 표시 이름은 앞뒤 공백을 제외하고 1~64자, 비밀번호는 8~256자이며 공백을 보존한다. CLI의 `create-user`는 아이디·비밀번호·표시 이름으로 계정을 만들고, `set-password`는 비밀번호를 재설정하면서 기존 세션을 끊는다. `delete-user`는 아직 구현되지 않았다([`cloze/cli/accounts.py`](../../cloze/cli/accounts.py)). 계획은 계정을 삭제하면 기존 세션을 즉시 끊고, 사용자 문서에는 삭제 표시를 남겨 정리 작업이 실제로 삭제하도록 한다.

`fallback_reason`(`null`·`"llm_quota"`·`"llm_unavailable"`)은 모든 상태에 들어간다([#148](https://github.com/best-vibing/cloze/issues/148)). Gemini를 하루 한도나 영구 오류로 그만 부르고 규칙 기반으로 만든 쪽이 그 세트에 있으면 그 이유이고, 없으면 `null`이다. 서버는 코드값만 내보내고 화면 문구는 프론트가 코드별로 정한다. 워커가 쪽 결과(1.4 아래)에서 처음 나온 값을 저장하고, 재실행해도 지우거나 바꾸지 않는다. 재실행은 끝난 쪽을 건너뛰어 그 쪽의 이유를 다시 알 수 없기 때문이다([`cloze/worker/run.py`](../../cloze/worker/run.py)의 `_save_fallback_reason`).

`image_url`은 API의 `/images/{key}?exp=…&sig=…` 경로(같은 주소의 상대 경로)이고, 짧게 만료된다(만료 시간은 [신뢰성 설계](reliability.md) 2절). 서명은 `{exp}:{key}`의 HMAC-SHA256이고 키는 설정 `CLOZE_IMAGE_SIGNING_KEY`다([`cloze/infra/signed_url.py`](../../cloze/infra/signed_url.py)). 이미지 응답의 브라우저 캐시는 주소가 만료될 때까지만(`Cache-Control: private, max-age=남은 초`). 이미지를 불러오다 만료로 실패하면 프론트는 `GET /blank-sets/{id}`를 한 번 다시 불러 새 URL을 받는다.

`document_id`는 모든 상태에 들어간다. 풀이 화면의 "다시 만들기"가 `POST /documents/{document_id}/blank-sets`를 부를 때 쓴다(#118). 응답 모양의 기준은 [`cloze/api/blank_sets.py`](../../cloze/api/blank_sets.py)의 `BlankSetOut`이다.

`queued`·`running`일 때는 `pages`가 비어 있고 `progress`만 의미가 있다. `error` 키는 `failed`일 때만 있다. `failed`일 때는 `error: {code, message}`가 들어가고 `pages`는 비어 있다.

`partial`일 때는 **실패한 쪽을 `pages`에서 뺀다.** 실패한 쪽은 가린 이미지가 없어서 화면이 그릴 수 없기 때문이다. 즉 `pages`는 "풀 수 있는 쪽"이고, 빠진 쪽은 `page_no`의 틈으로 알 수 있다(위 `partial` 예시에서 2쪽이 빠졌다).

| `status` | 뜻 |
|---|---|
| `queued` | 작업 등록됨, 아직 워커가 받지 않음 |
| `running` | 처리 중 |
| `done` | 모든 페이지 처리 완료 |
| `partial` | 끝났지만 일부 페이지가 실패했거나 빈칸 없이 나감 |
| `failed` | 결과를 낼 수 없음(글자를 읽지 못함, 실행 횟수 상한 초과, 처리 중 삭제) |

`failed`일 때 `error.code`는 다음 중 하나다. HTTP 오류 코드(3절)와 별개로, 세트가 왜 끝났는지를 나타낸다.

| `error.code` | 뜻 |
|---|---|
| `unreadable_pdf` | 텍스트도 OCR도 거의 읽지 못함. "인식이 잘 안 됐어요, 다시 올려 주세요" |
| `processing_failed` | 실행 횟수 상한까지 일시적 오류·제한 시간 초과·워커 중단이 반복됨 |
| `document_deleted` | 처리 중에 문서가 삭제됨 |

`progress`는 `{done: 처리를 마친 쪽 수, total: 전체 쪽 수}`다. 실패한 쪽도 "마친" 것으로 센다. 그래야 `done = total`이 "작업이 끝났다"와 같은 뜻이 된다. 따라서 끝 상태(`done`·`partial`·`failed`)에서는 항상 `done = total`이고, `total`은 업로드 때 읽은 쪽수라 `failed`에서도 알 수 있다.

`partial`에서는 `progress`와 `pages`의 길이가 다르다. `progress.done`은 "처리를 시도한 쪽"이고 `pages`의 길이는 "풀 수 있는 쪽"이다. 화면에 둘을 그대로 나란히 두면 숫자가 어긋나 보이니, `partial`이면 "12쪽 중 10쪽을 만들었어요"처럼 한 문장으로 합치는 편이 낫다.

## 3. 오류 형식과 코드

모든 오류는 같은 모양이다: `{"error": {"code": "…", "message": "사용자에게 보여 줄 문장"}}`

| 코드 | HTTP | 언제 |
|---|---|---|
| `unauthorized` | 401 | 로그인하지 않음 |
| `invalid_credentials` | 401 | 아이디 또는 비밀번호가 틀림(어느 쪽이 틀렸는지 알려 주지 않는다) |
| `forbidden_origin` | 403 | 상태를 바꾸는 요청의 `Origin`이 없거나 서비스 주소가 아님(CSRF 방어) |
| `not_found` | 404 | 없는 리소스, **또는 남의 리소스**(존재 여부를 숨긴다, ADR-006) |
| `not_ready` | 409 | 아직 처리 중인 세트에 답안 제출 |
| `login_id_taken` | 409 | 이미 등록된 아이디 |
| `file_too_large` | 413 | 파일 크기 상한 초과 |
| `not_pdf` | 415 | MIME 시그니처가 PDF가 아님 |
| `invalid_request` | 422 | 요청 값이 계약과 다름(없는 프리셋 값, 헤더 누락 등) |
| `encrypted_pdf` | 422 | 암호화되었거나 JavaScript가 포함된 PDF. 열기 암호뿐 아니라 권한(소유자) 암호만 걸린 파일도 받지 않는다(본문 글자를 뽑아 빈칸을 만들기 때문). 메시지는 열기 암호·권한 제한·스크립트를 나눠 보여 준다 |
| `too_many_pages` | 422 | 쪽수 상한 초과 |
| `daily_limit_exceeded` | 429 | 사용자 하루 처리 쪽수 초과. 판정 함수만 있고 API 연결은 아직 없다([신뢰성 설계](reliability.md) 5절) |
| `too_many_running` | 429 | 사용자의 진행 중 세트 수 초과. API 연결은 아직 없다 |
| `too_many_login_attempts` | 429 | 로그인 실패가 짧은 시간에 반복됨 |
| `too_many_signup_attempts` | 429 | 같은 IP의 가입 시도가 짧은 시간에 반복됨 |
| `service_limit_exceeded` | 503 | 서비스 전체의 하루 Gemini 호출 상한 초과. 작업을 등록하지 않고 거절한다. API 연결은 아직 없다 |
| `queue_unavailable` | 503 | 작업 큐(Redis)에 등록하지 못함. 만든 세트를 지웠으므로 같은 `Idempotency-Key`로 다시 보내면 새로 만든다 |

한도의 초기값은 [신뢰성 설계](reliability.md) 5절에 둔다.

## 4. 데이터 모델

워커는 요청별 리스트의 `append`를 `on_attempt`로 전달하고, 실패 시에도 수집한 기록을
`llm_calls`에 저장할 수 있다. 각 기록에 `set_id`, `page_no`, `kind`, `created_at`을
워커가 붙인다. `attempt`는 개별 ask_llm 내 번호이므로 파이프라인의 재호출은 워커가 구분한다.
동시 작업은 별도 리스트/콜백을 사용한다. 키·프롬프트·응답 본문·원본 예외는 저장하지 않는다.
워커는 모은 기록을 `finally`에서 `llm_calls`에 저장하고, 저장에 실패하면 로그만 남긴다([`cloze/worker/run.py`](../../cloze/worker/run.py)의 `_save_calls`).

```
users 1─N documents 1─N blank_sets 1─N blanks
              │              ├─1─N blank_set_pages
              │              ├─1─N llm_calls
              └─1─N pages    └─1─N attempts N─1 users
```

| 테이블 | 주요 필드 | 메모 |
|---|---|---|
| `users` | id, login_id(고유), password_hash, display_name, session_version, created_at | CLI 발급과 활성화된 웹 회원가입이 같은 테이블을 쓴다. 비밀번호는 솔트를 붙인 scrypt 해시로만 저장한다 |
| `documents` | id, owner_id, sha256, filename, page_count, size_bytes, source_key, created_at, expires_at, deleted_at | `(owner_id, sha256)` 고유는 **삭제 표시가 없는 행에만** 적용한다(부분 고유 인덱스 `WHERE deleted_at IS NULL`). 삭제한 뒤 같은 PDF를 올리면 새 문서가 된다. 같은 PDF가 거의 동시에 두 번 오면 늦은 쪽이 자기 파일을 지우고 먼저 들어간 문서를 쓴다. `(owner_id, filename)`도 삭제 표시가 없는 행에만 고유다. 내용이 다른데 이름이 같은 PDF를 올리면 `강의 (1).pdf`, `강의 (2).pdf`처럼 확장자 앞에 비어 있는 가장 작은 번호를 붙여 저장한다(Windows·Chrome·Google Drive와 같은 모양). 이름은 NFC로 맞춘 뒤 비교하고, 번호를 붙여도 255자를 넘지 않게 번호 앞 이름의 끝을 자른다. 한 번 정한 이름은 앞 문서를 지워도 바뀌지 않는다. 원본은 파일 저장소의 `documents/{id}/source.pdf`(`source_key`)에 두고, 사용자가 붙인 `filename`은 경로에 쓰지 않는다. `size_bytes`는 사용자별 저장 용량 한도용(#28). 처리 상태 필드 없음(업로드 검사는 요청 안에서 끝난다) |
| `pages` | (document_id, page_no, extract_version), width_pt·height_pt, source, image_key(원본 이미지), tokens_key(토큰 JSON) | 같은 추출 버전이면 세트끼리 재사용. 세트 조회는 세트의 `extract_version` 행에서 쪽 크기를 읽는다. 원본 이미지는 `/images`로 내보내지 않는다 |
| `blank_sets` | id(= 작업 ID), document_id, requested_by, idempotency_key, request_hash, preset_requested, preset_applied, analysis, seed, model, prompt_version, extract_version, status, progress_done, progress_total, run_count, error_code, error_message, fallback_reason, created_at, updated_at, finished_at | 상태의 유일한 기준. `(requested_by, idempotency_key)` 고유. `prompt_version`·`extract_version`은 기록용. `progress_done`·`progress_total`이 API의 `progress {done, total}`이다. `status`는 위 표의 다섯 값만, `fallback_reason`은 `null`·`llm_quota`·`llm_unavailable`만 받는다(CHECK 제약, 2절). `run_count`는 실행 횟수, `updated_at`은 진행할 때마다 실제 시각(`clock_timestamp()`)으로 갱신 |
| `blank_set_pages` | (set_id, page_no), image_key(가린 이미지, 고유), selection_source, quality | 가린 이미지는 세트마다 다르다. 이 행이 있으면 그 페이지는 처리가 끝난 것(재실행 시 건너뜀). 실패한 쪽은 행이 없다: 세트 조회의 `pages`는 이 행만 본다. 키 형식은 [`storage.redacted_key`](../../cloze/infra/storage.py) |
| `blanks` | id(= `blank_id`), set_id, page_no, 순서, token_ids, bbox, type, hint, style, **answer(서버 전용)**, variants, near_variants(페이지 글에 없는 변형, near로 채점), answer_group | `token_ids`는 다시 만들기에서 "이미 쓴 단어"를 알려 주는 데 쓴다 |
| `attempts` | id, set_id, user_id, submitted_at, answers, results, score, after_reveal, revealed_at | `after_reveal`: 같은 세트에서 정답을 본 뒤의 시도인지. 처음 풀이와 복습을 나눠 꺼내기 위한 필드 |
| `llm_calls` | id, set_id, page_no(분석이면 없음), kind(`analyze`/`select`), 시도 번호, model, 결과(`ok`/`invalid`/`transient`/`permanent`/`quota`), latency_ms, 입력·출력 토큰 수, created_at | 서비스 전체 비용 상한 집계, 운영 지표(지연·비용·실패율)의 원자료 |

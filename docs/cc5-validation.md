# 순환 복잡도 5 리팩터링 검증

검증 커밋은 `2d6ecd0`, 비교 기준은 `develop`의 `896fda9`다. Ruff C901에 최대값 5를 적용한 결과, 초과 함수가 17개에서 0개로 줄었다. 저장소의 CI 임계값은 10이다.

## 파일별 결과

| 파일 | 변경 함수 CC 전후 | 변경 및 검증 |
|---|---|---|
| `cloze/api/app.py` | `create_app` 10→4 | 서명 키와 미들웨어 설정을 분리했습니다. API·인증 테스트 30개와 Chrome 가입·로그인이 통과했습니다. |
| `cloze/api/pdf_check.py` | `check_pdf` 7→3 | 요청 사전 검사와 파서 응답 검증을 분리했습니다. 검증 테스트 10개와 Chrome의 잘못된 PDF 415·정상 PDF 202가 통과했습니다. |
| `cloze/cli/label_sheet.py` | 10→2, 9→4, 6→4, 7→4 | 입력·실행 정보·라벨 검증을 분리했습니다. 20개 테스트가 통과했고 PDF 3개에서 생성한 28칸 CSV가 변경 전과 바이트 단위로 같았습니다. |
| `cloze/core/filter.py` | 6→3, 6→4 | 반복 줄 묶기와 비학습 영역 판정을 분리했습니다. 테스트 65개가 통과했고 PDF 3개의 후보와 제외 사유가 같았습니다. |
| `cloze/core/gate.py` | `_span_reason` 9→3 | 구간 모양과 후보·좌표 검증을 분리했습니다. 테스트 38개가 통과했고 같은 PDF의 채택·탈락 결과가 같았습니다. |
| `cloze/core/pipeline.py` | 7→4, 6→5 | Gemini 시도와 재시도 흐름을 분리했습니다. 테스트 27개가 통과했고 변경 전후 WebP 11장이 동일했습니다. |
| `cloze/worker/requeue.py` | `requeue` 6→4 | DB 선점과 큐 등록을 분리했습니다. PostgreSQL 재등록 테스트 6개가 통과했습니다. |
| `cloze/worker/run.py` | 8→5, 10→4 | 실행 시작·페이지 준비·분석을 분리했습니다. 워커 테스트 19개와 Chrome의 3/3쪽 완료가 통과했고 실제 Redis 테스트 1개는 건너뛰었습니다. |
| `scripts/gemini_429_probe.py` | `_probe` 8→5 | 키 조회와 오류 보고를 분리했습니다. 모의 전송에서 첫 429를 한 번 보고하고 이후 요청이 중단되며 연결이 닫히는 것을 확인했습니다. |
| `tests/test_blank_sets_api.py` | `blank_set` 7→5 | 가림 페이지·빈칸 행을 만드는 준비 코드를 분리했습니다. PostgreSQL을 붙인 API 테스트 32개가 통과했습니다. |
| `tests/test_gemini.py` | 재진입 테스트 6→5 | 재진입 거절 검증을 분리했습니다. Gemini 경계 테스트 71개가 통과했습니다. |
| `cloze/core/noncontent.py` (#191) | MI 18.76→44.47, `_is_cover` CC 36 분해 | 줄 측정은 `line_shape.py`, 표지·마지막 장 판정은 `cover_rules.py`로 나눴습니다. 기존 이름은 원래 모듈에서 그대로 import됩니다. |
| `cloze/cli/label_sheet.py` (#191) | MI 14.98→37.21 | 시트 검증은 `label_sheet_check.py`, 파이프라인 결과 읽기는 `label_sheet_pipeline.py`로 나눴습니다. |
| `cloze/infra/gemini.py` (#191) | MI 23.37→32.98 | 429 분류는 `gemini_errors.py`, 응답 검증은 `gemini_schema.py`로 나눴습니다. 세 파일 모두 전체 pytest 1,359개가 전후 통과했고, 커버리지는 94.27%→94.32%(같은 설정, `patch = ["subprocess"]`)였습니다. `pdf_rows` 출력은 PDF 23개에서 전후 바이트가 같았습니다. |

## 실제 실행

- Chrome을 실제 FastAPI와 로컬 PostgreSQL에 연결했다. 회원가입(201), 자동 로그인(204), 잘못된 PDF 거절(415), 정상 PDF 업로드(202), 3쪽 처리 완료, WebP 3장과 빈칸 4개 표시, 채점(200), 정답 공개(200)를 확인했다. 로컬 API가 워커를 직접 호출했고 규칙 기반으로 처리했다.
- `tests/fixtures/`의 `sample.pdf`, `twoup.pdf`, `questions.pdf`를 두 커밋에서 `pipeline --rule-only --dump-stages --seed 0 --density 5`로 실행했다. WebP 11장과 `label_sheet from-pipeline`으로 만든 28칸 CSV는 바이트가 같았다. 페이지·단계별 JSON 22개는 매 실행 발급되는 `run.id`만 달랐다. `label_sheet check`도 양쪽에서 통과했다.
- PostgreSQL의 `lc_messages=C`를 설정해 전체 pytest를 다시 실행했다. 1,350개가 통과했고 Redis 연동 9개는 건너뛰었다. 이전 실행에서 실패한 리허설 테스트는 PostgreSQL의 영어 오류 문구 `read-only`를 비교한다. 한국어 로캘에서도 같은 쓰기 요청이 거절되지만 문구가 다르며, 영어 메시지 설정을 적용한 전체 실행에서는 해당 테스트도 통과했다.

## 검사 명령

```sh
uv run ruff check --config 'lint.mccabe.max-complexity=5' .
uv run ruff format --check .
uv run mypy cloze tests
uv run bandit -r cloze -q
uv run alembic upgrade head
uv run pytest -q -rs
```

프런트엔드에서는 `npm ci`와 `npm run build`도 통과했다.

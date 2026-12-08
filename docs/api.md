# API 목록

FastAPI 기본 API 문서(`/docs`·`/redoc`·`/openapi.json`)는 공개 주소에서 열지 않는다(`cloze/api/app.py`). 이 문서는 주소 목록만 둔다. 요청·응답 모양과 오류 코드는 [데이터 계약 2·3절](design/data-contract.md#2-api)이 기준이다.

| 메서드·주소 | 하는 일 | 코드 |
|---|---|---|
| `GET /health` | 서버가 떠 있는지 확인 | `cloze/api/app.py` |
| `POST /auth/login` · `POST /auth/logout` | 로그인(서명 세션 쿠키)·로그아웃 | `cloze/api/auth.py` |
| `GET /auth/signup` · `POST /auth/signup` | 웹 회원가입. `CLOZE_SIGNUP_ENABLED=true`일 때만 열린다 | `cloze/api/auth.py` |
| `POST /documents` | PDF 업로드, 세트를 만들고 작업 등록(202) | `cloze/api/documents.py` |
| `GET /documents` | 내 문서 목록 | `cloze/api/documents.py` |
| `POST /documents/{id}/blank-sets` | 같은 문서로 다시 만들기(202) | `cloze/api/documents.py` |
| `DELETE /documents/{id}` | 문서 삭제(204) | `cloze/api/documents.py` |
| `GET /blank-sets/{id}` | 세트 상태·쪽·빈칸 조회(정답은 내보내지 않음) | `cloze/api/blank_sets.py` |
| `GET /images/{key}` | 가린 쪽 이미지(서명 URL) | `cloze/api/blank_sets.py` |
| `POST /blank-sets/{id}/attempts` | 답안 제출과 채점 | `cloze/api/attempts.py` |
| `GET /blank-sets/{id}/attempts` | 시도 목록 | `cloze/api/attempts.py` |
| `POST /attempts/{id}/reveal` | 정답 공개 | `cloze/api/attempts.py` |

상태를 바꾸는 요청은 `Origin`이 `CLOZE_PUBLIC_ORIGIN`일 때만 받는다([README API 서버](../README.md#api-서버)). Gemini API 키 제공 방식은 [협업규칙 9절](협업규칙.md)에 있다.

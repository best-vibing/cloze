# 상세 설계서 — PDF 처리·좌표 추출

- 상위 문서: [아키텍처 정의서](../architecture.md) 4장
- 관련 결정: [ADR-002 PDF 라이브러리](../decisions/ADR-002-pdf-library-pdfplumber.md), [ADR-003 래스터 리댁션](../decisions/ADR-003-raster-redaction.md)

## 1. 라이브러리 역할

| 라이브러리 | 용도 |
|---|---|
| pypdfium2 | 페이지 → 이미지 렌더링 |
| pdfplumber (pdfminer.six 기반) | 단어·글자 좌표, 폰트 정보 |

## 2. 좌표 규약

- pdfplumber 좌표는 **포인트 단위이고 `top`·`bottom`이 페이지 위쪽 기준**이다 [확인]. `y0`·`y1`은 페이지 아래쪽 기준이므로 쓰지 않고 `top`·`bottom`을 쓴다. 그러면 y축을 뒤집을 필요가 없다.
- 저장 좌표는 페이지 기준 0~1, 좌상단 원점. 여기서 "페이지"는 화면에 보이는 영역(CropBox와 MediaBox의 교집합, 회전 반영)이다. pypdfium2가 이 영역만 그리므로 좌표도 같은 기준으로 맞추고, 이 영역 밖의 글자는 토큰으로 뽑지 않는다. 화면에서는 컨테이너 대비 퍼센트로 배치한다.
- 글자마다 진행 방향(`matrix`: 0·90·180·270도)을 보고 방향별로 나눈 뒤, 방향마다 단어를 묶고 줄과 읽는 순서를 정한다. 회전된 페이지(/Rotate)와 한 페이지에 섞인 다른 방향 글이 모두 이 방식으로 처리된다. 옆으로 누운 글자는 pdfplumber의 `size`가 글자 폭이라 가로 길이를 글자 크기로 쓴다.
- 폰트 이름·크기는 pdfplumber의 글자 단위 정보(`fontname`, `size`)에서 가져온다 [확인]. 글자색(`non_stroking_color`)은 토큰에 담지 않는다([데이터 계약](data-contract.md) 1.2). 입력칸 글자색은 배경색에서 계산한다([채점·입력칸 표시](grading-and-overlay.md) 3.1).
- **단어 나누기:** 글자 사이 간격이 글자 크기의 일정 비율(코드 상수 `X_TOLERANCE_RATIO`, [`core/extract`](../../cloze/core/extract/__init__.py))을 넘으면 다른 단어로 본다. 한국어 강의자료는 띄어쓰기를 공백 글자 없이 0.28~0.30em 간격으로만 저장하는 경우가 있어, pdfplumber 기본값(3pt 고정)으로는 10pt 글의 어절이 붙는다. 어절 안 글자 간격은 0이다. 세로 글(90·270도)은 pdfplumber가 x·y 허용치를 바꿔 쓰므로(글자 사이 간격을 y 허용치로 판정) 같은 비율을 `y_tolerance_ratio`로 준다. 비율을 바꾸면 `EXTRACT_VERSION`을 올린다.

## 3. 렌더링과 이미지 형식

| 항목 | 값 | 이유 |
|---|---|---|
| 렌더링 크기 | 코드 기준: [`LONG_SIDE_PX`](../../cloze/core/extract/render.py) | 화면 선명도와 30쪽 용량의 절충. bbox(0~1)에 이미지 폭·높이를 곱해 픽셀 좌표를 얻는다 |
| 저장 형식 | 원본·가린 이미지 모두 WebP, 품질은 코드 기준: [`WEBP_QUALITY`](../../cloze/core/redact.py) | PNG보다 훨씬 작다. 가린 자리는 단색이라 손실 압축으로도 글자가 비치지 않는다(로드맵 1단계에서 확인) |
| 추출 버전 | 렌더링 크기·형식·좌표 계산 방식·단어 나누기(2절 비율)가 바뀌면 `extract_version`을 올린다 | L2 재사용이 옛 이미지를 쓰지 않게 |

**빈칸이 없는 페이지**(글자가 거의 없거나 품질 게이트에서 모두 탈락)도 칠한 곳이 없는 "가린 이미지"를 만들어 저장한다. 원본 이미지에는 서명 URL을 주지 않는다는 규칙을 예외 없이 지키기 위해서다.

## 4. 글자가 없는 페이지 (OCR 도입 전)

- [파이프라인](../../cloze/core/pipeline.py)은 반복 머리글·바닥글을 제외한 텍스트를 확인한다. 쪽 번호만 있는 페이지는 빈칸 없이 보내고, 짧은 한국어 문장도 후보가 있으면 처리한다.
- 문서 전체 페이지의 80% 이상 [가설]이 "글자 없음"이면 세트를 `failed`(`unreadable_pdf`)로 끝낸다. 스캔본일 가능성이 높다.
- OCR이 들어오면(로드맵 7단계) 이 판정은 "OCR로 넘길지"의 기준이 된다.

## 5. OCR 경로(스캔본)

로드맵 7단계. PaddleOCR 1순위 검토는 그대로. OCR 도구의 라이선스는 7단계 전에 확인한다 [미확인].

## 6. 남은 확인 사항

| 항목 | 상태 |
|---|---|
| 방향이 다른 글은 별도 줄로 묶이고, 읽는 순서는 글자가 많은 방향이 먼저(위치와 무관) | 현재 동작 |

## 페이지 파이프라인 로컬 검증 (#46)

`develop` 커밋 `1feedac`에서 실제 강의자료 세 개에 `pipeline --rule-only --dump-stages --density 5 --seed 0`을 실행했다. Gemini API 키를 사용하지 않았으며 Gemini API 호출은 없었다. 출력 39쪽의 페이지 JSON과 가림 WebP를 읽어 결과를 확인했다.

| 자료 | 전체 쪽 | 규칙 기반 | 빈칸 없음 | 전체 가림 위치 | 구 가림 위치 |
|---|---:|---:|---:|---:|---:|
| `Lec1.pdf` 기준 공유판 (629,761바이트) | 10 | 10 | 0 | 120 | 0 |
| `Lec2.pdf` 15쪽 판본 | 15 | 15 | 0 | 169 | 22 |
| `Lec3.pdf` 14쪽 판본 | 14 | 12 | 2 | 149 | 7 |

리뷰에서 언급된 13쪽짜리 `Lec1.pdf`는 별도 판본이다. 재현할 때는 표에 적은 쪽수와 파일 크기가 일치하는 10쪽 기준 공유판을 사용한다.

개수는 `blanks`에 기록된 가림 위치 기준이며, 함께 가린 반복 위치도 포함한다.

선택기나 품질 게이트가 바뀌면 같은 입력과 설정으로 다시 측정한다. 위 강의 PDF는 레포에 올리지 않으므로, 저장소의 합성 자료로 페이지 JSON과 가림 이미지를 재현할 수 있다.

```text
uv run --locked python -m cloze.cli pipeline tests/fixtures/sample.pdf --rule-only --dump-stages --density 5 --seed 0 --out out/pipeline-review
```

합성 자료는 세 쪽 모두 `rule`로 처리되며 1쪽에 가림 위치 6개가 있다. [1쪽 가림 WebP](pipeline-review-sample.webp)는 같은 명령의 `page_001.webp`다.

## 출처

- pdfplumber 좌표 규약·글자 필드: https://github.com/jsvine/pdfplumber/blob/stable/README.md

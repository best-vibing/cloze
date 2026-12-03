// 화면 문구(업로드, 답안 제출·정답 공개·다시 만들기 오류와 시각 표시). 서버가 거절한 코드(계약 3절)는 서버 message를 그대로 쓴다.
// 실제 한도 값을 아는 쪽이 서버라서다. 화면 문구는 보내기 전에 화면이 직접 거르는 경우와 응답을 받지 못한 경우에만 쓴다.
import { ApiError } from "./api.js";

// 한도 값은 서버 설정 Settings.upload_max_bytes·upload_max_pages(#101, 신뢰성 설계 5절 [가설])가 기준이다.
// 서버 값이 바뀌면 여기와 mock/server.js의 MAX_UPLOAD_BYTES도 고친다.
export const LIMITS = { maxMb: 20, maxPages: 30 };

/** 세트 상태(계약 2절 status 표) → 화면 이름. 풀이 화면과 문서 목록이 같이 쓴다. */
export const STATUS_LABEL = {
  queued: "순서를 기다리는 중",
  running: "빈칸을 만드는 중",
  done: "완료",
  partial: "일부 쪽만 완료",
  failed: "만들지 못했어요",
};

const BEFORE_SEND = {
  not_pdf: "PDF 파일만 올릴 수 있어요.",
  file_too_large: `${LIMITS.maxMb}MB 이하 PDF만 올릴 수 있어요.`,
  multiple_files: "PDF는 한 번에 하나씩 올릴 수 있어요.",
};

/** 보내기 전에 화면이 거른 경우의 문장. */
export const beforeSendMessage = (code) => BEFORE_SEND[code];

/**
 * 같은 Idempotency-Key로 다시 보내야 하는 오류인가. 응답이 끊겼거나(fetch 실패) 서버·프록시 오류(5xx)면
 * 서버가 세트를 이미 만들었을 수 있다. service_limit_exceeded(503)는 계약 3절의 업무 거절이라 제외한다.
 */
export function canResend(error) {
  if (!(error instanceof ApiError)) return true;
  return error.status >= 500 && error.code !== "service_limit_exceeded";
}

// not_found(계약 3절)는 없는 주소, 남의 세트, 지운 자료, 등록에 실패해 서버가 지운 세트(#142)가 모두 같은 코드다.
// 서버 문장("찾을 수 없어요.")만으로는 다음에 할 일을 알 수 없어 화면이 다시 올리라고 안내한다.
// 같은 세트를 다시 물어봐도 같으므로 "다시 눌러 주세요"는 붙이지 않는다.
const NOT_FOUND = "이 빈칸을 찾을 수 없어요. 자료가 지워졌을 수 있어요. 처음 화면에서 PDF를 다시 올려 주세요.";

/** 요청 오류 → 화면 문장. 응답을 받지 못했으면 again(다시 할 일)을 붙이고, 서버가 거절했으면 서버 문장을 쓴다. */
function requestErrorMessage(error, again) {
  if (!(error instanceof ApiError)) return `연결이 끊겨 결과를 받지 못했어요. ${again}`;
  if (canResend(error)) return `서버에서 결과를 받지 못했어요. ${again}`;
  if (error.code === "not_found") return NOT_FOUND;
  return error.message;
}

/** 세트 조회(풀이 화면을 열 때·이미지 주소를 새로 받을 때) 오류 → 화면 문장. 버튼 동작과 달리 사용자가 다시 누를 것이 없다. */
export function lookupErrorMessage(error) {
  if (!(error instanceof ApiError)) return "연결에 문제가 있어요. 잠시 후 다시 시도해 주세요.";
  return error.code === "not_found" ? NOT_FOUND : error.message;
}

/** 업로드 오류 → 화면 문장. */
export const uploadErrorMessage = (error) => requestErrorMessage(error, "다시 보내 주세요.");

/** 버튼 동작(답안 제출·정답 공개·다시 만들기) 오류 → 화면 문장. */
export const actionErrorMessage = (error) => requestErrorMessage(error, "다시 눌러 주세요.");

// 세트 조회의 fallback_reason(계약 2절, #148) → 화면 문장. 서버는 코드만 주고 문장은 화면이 정한다.
// 규칙 기반 선택은 seed가 점수 순서를 바꾸지 않아, 이때 다시 만들면 같은 빈칸이 나온다(#157 실측).
const FALLBACK = {
  llm_quota: "오늘 쓸 수 있는 AI 사용량을 다 써서 규칙으로 고른 빈칸이 있어요.",
  llm_unavailable: "AI를 쓰지 못해 규칙으로 고른 빈칸이 있어요.",
};

/** fallback_reason → 화면 문장. null이면 빈 글자, 모르는 코드면 llm_unavailable 문장이다. */
export const fallbackMessage = (code) => (code ? (FALLBACK[code] ?? FALLBACK.llm_unavailable) : "");

const TIME = new Intl.DateTimeFormat("ko-KR", { dateStyle: "short", timeStyle: "short" });

/** 서버가 준 ISO 시각 → "26. 11. 28. 오후 3:05". 읽을 수 없는 값이면 빈 글자다(format은 Invalid Date에서 예외를 낸다). */
export function formatTime(iso) {
  const time = Date.parse(iso);
  return Number.isNaN(time) ? "" : TIME.format(time);
}

// 계정 입력 한도(계약 2절 계정 관리). 서버 LoginBody·SignupBody 값과 같게 둔다. 서버 값이 바뀌면 여기도 고친다.
// 서버(Python)는 글자 수를 코드 포인트로 센다. 입력칸의 maxlength와 JS의 length는 UTF-16 단위라 이모지 하나를
// 2로 세서, 서버가 받는 글자를 입력 중에 자른다(#174 리뷰). 그래서 maxlength는 쓰지 않고 보내기 전에 이 함수로 센다.
export const ACCOUNT = {
  idPattern: /^[a-zA-Z0-9_-]{3,64}$/, // 가입 아이디. ASCII만이라 정규식 길이가 곧 코드 포인트 수다
  maxLoginId: 64, // 로그인 아이디(LoginBody). CLI로 만든 아이디는 가입 규칙보다 넓을 수 있다
  maxName: 64,
  minPassword: 8,
  maxPassword: 256,
};

/** 서버와 같은 기준(코드 포인트)의 글자 수. */
export const charCount = (text) => [...text].length;

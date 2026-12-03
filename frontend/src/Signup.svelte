<script>
  // 가입 화면(#171). 로그인 창(Login.svelte) 안에서 로그인 칸 대신 보인다. 서버에서 가입이 켜져 있을 때만 들어온다.
  // 규칙은 서버 SignupBody(계약 2절 계정 관리)와 같게 먼저 걸러, 틀린 칸을 바로 알려 준다. 서버가 최종 기준이다.
  // 가입 응답은 세션을 주지 않아서, 성공하면 같은 아이디·비밀번호로 바로 로그인한다.
  import { onMount, tick } from "svelte";
  import { ApiError, login, signup } from "./api.js";

  /** @type {{ onback: (loginId?: string, notice?: string) => void }} */
  let { onback } = $props();

  const ID_PATTERN = /^[a-zA-Z0-9_-]{3,64}$/;
  const MAX_NAME = 64;
  const MIN_PASSWORD = 8;
  const MAX_PASSWORD = 256;
  // 서버(Python)는 글자 수를 코드 포인트로 센다. JS의 length는 이모지를 2로 세므로 펼쳐서 센다.
  const count = (text) => [...text].length;

  let loginId = $state("");
  let displayName = $state("");
  let password = $state("");
  let confirmation = $state("");
  let busy = $state(false);
  let problem = $state("");
  let idInput, nameInput, passwordInput, confirmInput;

  onMount(() => idInput.focus());

  // 같은 문구를 다시 넣으면 DOM이 바뀌지 않아 낭독되지 않으므로, 한 번 비운 뒤 넣는다(Login.svelte와 같다).
  async function show(message, input) {
    problem = "";
    await tick();
    problem = message;
    input?.focus();
  }

  /** 보내기 전에 거를 문제. 없으면 null. */
  function check(id, name) {
    if (!ID_PATTERN.test(id)) {
      return ["아이디는 영문, 숫자, 밑줄(_), 하이픈(-)으로 3~64자 입력해 주세요.", idInput];
    }
    if (!name || count(name) > MAX_NAME) return ["이름을 1~64자로 입력해 주세요.", nameInput];
    const length = count(password);
    if (length < MIN_PASSWORD || length > MAX_PASSWORD) {
      return ["비밀번호는 8자 이상으로 입력해 주세요.", passwordInput];
    }
    if (password !== confirmation) return ["비밀번호 확인이 맞지 않아요.", confirmInput];
    return null;
  }

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    // 아이디·이름 앞뒤 공백은 서버도 떼므로 여기서 먼저 뗀다. 비밀번호는 공백도 글자라 그대로 보낸다.
    const id = loginId.trim();
    const name = displayName.trim();
    const found = check(id, name);
    if (found) {
      await show(...found);
      return;
    }
    busy = true;
    problem = "";
    try {
      await signup(id, name, password);
    } catch (e) {
      busy = false;
      await failed(e);
      return;
    }
    try {
      // 성공하면 App이 로그인 창을 닫아 이 화면도 사라진다.
      await login(id, password);
    } catch {
      // 계정은 만들어졌다. 로그인 한도 등으로 막혔으면 로그인 칸으로 돌려보내 직접 로그인하게 한다.
      onback(id, "가입했어요. 새 계정으로 로그인해 주세요.");
    }
  }

  async function failed(e) {
    confirmation = "";
    if (!(e instanceof ApiError)) {
      // 응답만 끊기고 계정은 만들어졌을 수 있다. 다시 가입하면 login_id_taken이므로 로그인부터 권한다.
      await show("연결이 끊겼어요. 가입이 됐을 수 있으니 로그인해 보고, 안 되면 다시 시도해 주세요.");
    } else if (e.code === "login_id_taken") {
      await show(e.message, idInput);
    } else if (e.code === "invalid_request") {
      // 서버 문장은 어느 칸인지 말하지 않는다. 화면 검사를 통과했는데 거절된 경우라 규칙 전체를 다시 알린다.
      await show("아이디·이름·비밀번호 규칙을 다시 확인해 주세요.", idInput);
    } else {
      // too_many_signup_attempts 등은 서버 문장을 그대로 쓴다.
      await show(e.message);
    }
  }
</script>

<form class="card" onsubmit={submit} novalidate>
  <img src="/logo.webp" alt="Cloze" height="40" />
  <h1 id="signup-title">회원가입</h1>
  <label>
    아이디
    <input
      bind:this={idInput}
      bind:value={loginId}
      autocomplete="username"
      autocapitalize="none"
      spellcheck="false"
      maxlength="64"
      aria-describedby="signup-id-rule"
      required
    />
    <span id="signup-id-rule" class="muted">영문, 숫자, _, - 로 3~64자</span>
  </label>
  <label>
    이름
    <input
      bind:this={nameInput}
      bind:value={displayName}
      autocomplete="nickname"
      maxlength={MAX_NAME}
      required
    />
  </label>
  <label>
    비밀번호
    <input
      bind:this={passwordInput}
      type="password"
      bind:value={password}
      autocomplete="new-password"
      maxlength={MAX_PASSWORD}
      aria-describedby="signup-password-rule"
      required
    />
    <span id="signup-password-rule" class="muted">8자 이상</span>
  </label>
  <label>
    비밀번호 확인
    <input
      bind:this={confirmInput}
      type="password"
      bind:value={confirmation}
      autocomplete="new-password"
      maxlength={MAX_PASSWORD}
      required
    />
  </label>
  <!-- 실시간 영역은 글자가 바뀌기 전부터 DOM에 있어야 낭독된다. 비면 :empty로 숨긴다. -->
  <p class="problem" role="alert">{problem}</p>
  <button class="primary" type="submit" disabled={busy}>{busy ? "가입하는 중…" : "가입하기"}</button>
  <button class="link" type="button" disabled={busy} onclick={() => onback()}>
    이미 계정이 있어요 · 로그인
  </button>
</form>

<style>
  .card {
    display: grid;
    gap: 12px;
    width: min(360px, 100%);
    padding: 24px;
    background: var(--surface);
    border-radius: 16px;
  }
  img {
    height: 40px;
    width: auto;
    justify-self: start;
  }
  h1 {
    font-size: 1.4rem;
    margin: 0;
  }
  label {
    display: grid;
    gap: 4px;
    font-size: 0.9rem;
  }
  input {
    font: inherit;
    padding: 10px 12px;
    border: 1px solid var(--line);
    border-radius: 8px;
  }
  .primary {
    font: inherit;
    padding: 12px;
    border-radius: 8px;
    border: 1px solid var(--accent);
    background: var(--accent);
    color: #fff;
    font-weight: 600;
    cursor: pointer;
  }
  .primary:disabled {
    opacity: 0.6;
    cursor: wait;
  }
  .link {
    font: inherit;
    font-size: 0.9rem;
    padding: 4px;
    border: 0;
    background: none;
    color: var(--accent);
    cursor: pointer;
  }
  p {
    margin: 0;
  }
  .problem {
    color: var(--danger);
  }
  .problem:empty {
    display: none;
  }
  .muted {
    color: var(--muted);
    font-size: 0.8rem;
  }
</style>

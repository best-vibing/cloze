<script>
  // 로그인 창(#35). App이 지금 화면 위에 띄우므로, 로그인하면 쓰던 화면(입력한 답 포함)으로 그대로 돌아간다.
  // 서버에서 웹 가입이 켜져 있으면(#171) "회원가입"으로 가입 화면(Signup.svelte)을 같은 창 안에 보인다.
  // 꺼져 있으면 예전처럼 계정은 팀이 CLI로 만든다(계약 2절 계정 관리).
  import { onMount, tick } from "svelte";
  import { ApiError, login, signupAvailable } from "./api.js";
  import { ACCOUNT, charCount } from "./limits.js";
  import Signup from "./Signup.svelte";

  let loginId = $state("");
  let password = $state("");
  let busy = $state(false);
  let problem = $state("");
  let notice = $state("");
  let canSignup = $state(false);
  let signingUp = $state(false);
  // 로그인 폼은 가입 화면과 번갈아 다시 만들어져, 다시 묶인 입력칸을 읽도록 $state로 둔다.
  let first = $state();
  let passwordInput = $state();

  onMount(() => {
    first.focus();
    signupAvailable().then((available) => (canSignup = available));
  });

  function openSignup() {
    problem = "";
    notice = "";
    signingUp = true;
  }

  // 가입 화면에서 돌아온다. 가입은 됐는데 로그인을 못 했으면 아이디를 채워 비밀번호 칸으로 보낸다.
  async function closeSignup(id, message = "") {
    signingUp = false;
    password = "";
    if (id) loginId = id;
    await tick();
    notice = message;
    (id ? passwordInput : first).focus();
  }

  // 같은 문구를 다시 넣으면 DOM이 바뀌지 않아 낭독되지 않으므로, 한 번 비운 뒤 넣는다.
  async function show(message) {
    problem = "";
    notice = "";
    await tick();
    problem = message;
    first.focus();
  }

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    // 아이디 앞뒤에 실수로 들어간 공백만 뗀다. 비밀번호는 공백도 글자라 그대로 보낸다.
    // 공백만 넣으면 required는 통과하지만 뗀 뒤 빈 아이디가 되므로, 서버에 보내지 않고 여기서 알린다.
    const id = loginId.trim();
    if (!id) {
      await show("아이디를 입력해 주세요.");
      return;
    }
    // 서버 한도(LoginBody)를 넘으면 그런 계정은 있을 수 없다. 서버는 invalid_request로 거절하므로 보내지 않고,
    // 틀린 아이디·비밀번호와 같은 문장을 쓴다(어느 쪽이 틀렸는지 구분하지 않는 서버와 같게).
    if (charCount(id) > ACCOUNT.maxLoginId || charCount(password) > ACCOUNT.maxPassword) {
      password = "";
      await show("아이디 또는 비밀번호가 맞지 않아요.");
      return;
    }
    busy = true;
    problem = "";
    notice = "";
    try {
      await login(id, password);
      password = "";
    } catch (e) {
      // invalid_credentials·too_many_login_attempts는 서버 문장을 쓴다. 아이디가 없는지 비밀번호가 틀렸는지는
      // 서버가 일부러 구분하지 않으므로 화면도 구분하지 않는다.
      problem = e instanceof ApiError ? e.message : "연결이 끊겼어요. 잠시 후 다시 시도해 주세요.";
      password = "";
    } finally {
      busy = false;
    }
  }
</script>

<!-- 밑의 화면은 App이 inert로 막는다. 로그인 말고는 할 수 있는 일이 없어 닫기 버튼은 두지 않는다. -->
<div
  class="backdrop"
  role="dialog"
  aria-modal="true"
  aria-labelledby={signingUp ? "signup-title" : "login-title"}
>
  {#if signingUp}
    <Signup onback={closeSignup} />
  {:else}
    <form class="card" onsubmit={submit}>
      <img src="/logo.webp" alt="Cloze" height="40" />
      <h1 id="login-title">로그인</h1>
      <label>
        아이디
        <input
          bind:this={first}
          bind:value={loginId}
          autocomplete="username"
          required
        />
      </label>
      <label>
        비밀번호
        <input
          bind:this={passwordInput}
          type="password"
          bind:value={password}
          autocomplete="current-password"
          required
        />
      </label>
      <!-- 실시간 영역은 글자가 바뀌기 전부터 DOM에 있어야 낭독된다. 비면 :empty로 숨긴다. -->
      <p class="problem" role="alert">{problem}</p>
      <p class="notice" role="status">{notice}</p>
      <button class="primary" type="submit" disabled={busy}>{busy ? "확인하는 중…" : "로그인"}</button>
      {#if canSignup}
        <button class="link" type="button" disabled={busy} onclick={openSignup}>
          계정이 없어요 · 회원가입
        </button>
      {:else}
        <p class="muted">계정은 팀에 요청해 주세요.</p>
      {/if}
    </form>
  {/if}
</div>

<style>
  .backdrop {
    position: fixed;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 16px;
    overflow: auto;
    background: var(--bg);
    z-index: 10;
  }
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
  p {
    margin: 0;
  }
  .problem {
    color: var(--danger);
  }
  .problem:empty,
  .notice:empty {
    display: none;
  }
  .notice {
    color: var(--correct);
  }
  .link {
    font: inherit;
    font-size: 0.9rem;
    padding: 4px;
    border: 0;
    background: none;
    color: var(--muted);
    cursor: pointer;
  }
  /* 회색이라 링크인 줄 알기 어려워, 마우스를 올리거나 키보드로 가면 밑줄로 누를 수 있음을 보인다. */
  .link:hover,
  .link:focus-visible {
    text-decoration: underline;
  }
  .muted {
    color: var(--muted);
    font-size: 0.85rem;
  }
</style>

<script>
  // App이 지금 화면 위에 띄우므로, 로그인하면 쓰던 화면(입력한 답 포함)으로 그대로 돌아간다.
  import { onMount, tick } from "svelte";
  import { ApiError, login, signup, signupAvailable } from "./api.js";

  let loginId = $state("");
  let password = $state("");
  let displayName = $state("");
  let confirmation = $state("");
  let canSignup = $state(false);
  let registering = $state(false);
  let notice = $state("");
  let busy = $state(false);
  let problem = $state("");
  let first;
  // 서버가 받는 최대 길이(#125 LoginBody). 넘기면 서버가 invalid_request로 거절하므로 입력에서 먼저 막는다.
  const MAX_ID = 64;
  const MAX_PASSWORD = 256;

  onMount(() => {
    first.focus();
    signupAvailable().then((available) => (canSignup = available));
  });

  async function changeMode(mode) {
    registering = mode;
    password = "";
    confirmation = "";
    problem = "";
    notice = "";
    await tick();
    first.focus();
  }

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    // 아이디 앞뒤에 실수로 들어간 공백만 뗀다. 비밀번호는 공백도 글자라 그대로 보낸다.
    // 공백만 넣으면 required는 통과하지만 뗀 뒤 빈 아이디가 되므로, 서버에 보내지 않고 여기서 알린다.
    const id = loginId.trim();
    if (!id) {
      // 같은 문구를 다시 넣으면 DOM이 바뀌지 않아 낭독되지 않으므로, 한 번 비운 뒤 넣는다.
      problem = "";
      await tick();
      problem = "아이디를 입력해 주세요.";
      first.focus();
      return;
    }
    if (registering && !/^[a-zA-Z0-9_-]{3,64}$/.test(id)) {
      problem = "아이디는 영문, 숫자, 밑줄, 하이픈으로 3~64자 입력해 주세요.";
      first.focus();
      return;
    }
    if (registering && (!displayName.trim() || password.length < 8 || password !== confirmation)) {
      problem = "이름을 입력하고 8자 이상의 비밀번호를 두 번 똑같이 입력해 주세요.";
      return;
    }
    busy = true;
    problem = "";
    try {
      if (registering) {
        const account = await signup(id, displayName.trim(), password);
        loginId = account.login_id;
        displayName = "";
        await changeMode(false);
        notice = "가입했어요. 새 계정으로 로그인해 주세요.";
      } else {
        await login(id, password);
      }
      password = "";
    } catch (e) {
      // invalid_credentials·too_many_login_attempts는 서버 문장을 쓴다. 아이디가 없는지 비밀번호가 틀렸는지는
      // 서버가 일부러 구분하지 않으므로 화면도 구분하지 않는다.
      problem = e instanceof ApiError ? e.message : "연결이 끊겼어요. 잠시 후 다시 시도해 주세요.";
      password = "";
      confirmation = "";
    } finally {
      busy = false;
    }
  }
</script>

<!-- 밑의 화면은 App이 inert로 막는다. -->
<div class="backdrop" role="dialog" aria-modal="true" aria-labelledby="login-title">
  <form class="card" onsubmit={submit}>
    <img src="/logo.webp" alt="Cloze" height="40" />
    <h1 id="login-title">{registering ? "회원가입" : "로그인"}</h1>
    <label>
      아이디
      <input
        bind:this={first}
        bind:value={loginId}
        autocomplete="username"
        maxlength={MAX_ID}
        required
      />
    </label>
    {#if registering}
      <label>
        표시 이름
        <input bind:value={displayName} autocomplete="nickname" maxlength="64" required />
      </label>
    {/if}
    <label>
      비밀번호
      <input
        type="password"
        bind:value={password}
        autocomplete={registering ? "new-password" : "current-password"}
        minlength={registering ? 8 : undefined}
        maxlength={MAX_PASSWORD}
        required
      />
    </label>
    {#if registering}
      <label>
        비밀번호 확인
        <input type="password" bind:value={confirmation} autocomplete="new-password" maxlength={MAX_PASSWORD} required />
      </label>
      <p class="muted">비밀번호는 8자 이상으로 입력해 주세요.</p>
    {/if}
    <!-- 실시간 영역은 글자가 바뀌기 전부터 DOM에 있어야 낭독된다. 비면 :empty로 숨긴다. -->
    <p class="problem" role="alert">{problem}</p>
    {#if notice}<p role="status">{notice}</p>{/if}
    <button class="primary" type="submit" disabled={busy}>
      {busy ? "확인하는 중…" : registering ? "가입하기" : "로그인"}
    </button>
    {#if canSignup}
      <button type="button" class="switch" disabled={busy} onclick={() => changeMode(!registering)}>
        {registering ? "로그인으로 돌아가기" : "회원가입"}
      </button>
    {:else}
      <p class="muted">계정은 팀에 요청해 주세요.</p>
    {/if}
  </form>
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
  .switch {
    font: inherit;
    color: var(--accent);
    background: transparent;
    border: 0;
    padding: 8px;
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
    font-size: 0.85rem;
  }
</style>

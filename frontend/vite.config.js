import { svelte } from "@sveltejs/vite-plugin-svelte";
import { defineConfig } from "vite";

// 개발 서버(npm run dev, 5173)에서 실제 API 서버(uvicorn, 8000)를 쓸 때, API 요청을 8000으로 넘긴다.
// 화면 주소는 #/sets/{id}처럼 # 뒤에 있어서 아래 경로와 겹치지 않는다.
// 실제 서비스는 FastAPI 하나가 화면과 API를 같은 주소로 내보내므로(ADR-007) 이 설정을 쓰지 않는다.
//
// 실제 API로 띄우기: API 서버를 켜고(README "API 서버") `npm run dev:api`.
// 서버는 POST·DELETE를 Origin이 CLOZE_PUBLIC_ORIGIN일 때만 받는다(계약 2절). 개발 서버에서 보내면
// Origin이 http://localhost:5173이라, 내 컴퓨터의 .env에만 CLOZE_PUBLIC_ORIGIN=http://localhost:5173을 둔다.
const API_SERVER = "http://localhost:8000";
const API_PATHS = ["/auth", "/documents", "/blank-sets", "/attempts", "/images"];

export default defineConfig({
  plugins: [svelte()],
  // 빌드 결과(dist/)를 FastAPI가 어느 주소 아래에서 내보내도 열리도록 상대 경로로 만든다.
  base: "./",
  server: {
    proxy: Object.fromEntries(API_PATHS.map((path) => [path, API_SERVER])),
  },
});

<div align="center">

<img src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/logo.png?v=0.14.1" alt="GemBridge Logo" width="88" height="88" />

# GemBridge

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | [简体中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh.md) | [繁體中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh-TW.md) | [日本語](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ja.md) | [Español](https://github.com/mingzi206-gh/GemBridge/blob/main/README_es.md) | **한국어** | [Security Policy](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [Changelog](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

</div>

---

GemBridge는 **Gemini Web**, **Claude Web**, **Meta Muse** 같은 클라우드 AI 클라이언트가 HTTPS를 통해 로컬 저장소에 직접 접근해 작업할 수 있도록 연결하는 로컬 MCP 서버(`/mcp`, OAuth 2.1 + Bearer) 겸 비동기 작업 게이트웨이(`/v1/*`, `/jobs`)입니다.
별도 도메인 없이 단 2개의 Python 의존성(`starlette`, `uvicorn`)만으로 실행되며, 로컬 `stdio` MCP와 원격 Streamable HTTP MCP를 하나의 엔드포인트로 통합합니다.
파일 수정 전 자동 스냅샷과 원클릭 롤백, 60fps 드래그 가능한 궤도 토폴로지(`/ui`), 5개 도구 로컬 IDE `stdio` 브리지(`gembridge mcp setup`), OAuth 무누출 자동 교체, 실시간 권한 전환을 기본 제공합니다.

## 빠른 시작

Python 3.11+ 및 HTTPS 터널(Tailscale Funnel 또는 `cloudflared`)이 필요합니다.

```bash
# 별도 설치 없이 바로 실행
uvx gembridge up --workspace /path/to/your/code

# 읽기 전용 모드로 실행 (파일 쓰기 및 셸 실행 차단)
uvx gembridge up --workspace /path/to/your/code --read-only

# 헤드리스 Linux / LAN / Tailscale 콘솔 모드 (사설 CIDR + 토큰 로그인)
uvx gembridge up --workspace /path/to/your/code --ui-lan
```

로컬 제어 콘솔(`/ui`)과 OAuth 동의 화면은 **한국어**를 기본 지원하며 브라우저 언어를 자동으로 감지합니다.

## 전체 문서 (영문 원본)

- 전체 안내 및 클라이언트 설정 스니펫: [`README.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md)
- 제공자 정책 및 계정 안전 가이드: [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)
- 멀티 디바이스 페더레이션 및 원격 MCP 연결: [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)
- Tailscale 전용 사설망 모드(`tailscale serve`): [`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)
- 변경 이력: [`CHANGELOG.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

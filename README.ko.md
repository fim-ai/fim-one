<div align="center">

![FIM One 배너](./assets/banner.jpg)

![Python 3.11.5+](https://img.shields.io/badge/python-3.11.5%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One은 어떠한 암호화폐나 token도 발행하거나 승인하지 않았습니다.**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**글로벌 × 중국 기업을 위한 올인원 에이전트 플랫폼.**
*이미 사용 중인 모든 시스템을 글로벌 SaaS부터 중국 스택까지 하나의 에이전트 코어로 연결하세요.*

🌐 [웹사이트](https://one.fim.ai/) · 📖 [문서](https://docs.one.fim.ai) · 📋 [변경 로그](https://docs.one.fim.ai/changelog) · 🐛 [버그 신고](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ 설정을 건너뛰고 FIM One을 Cloud에서 사용해 보세요.**
> 관리형 버전을 [cloud.one.fim.ai](https://cloud.one.fim.ai/)에서 이용할 수 있습니다. Docker, API 키, 구성 설정이 필요하지 않습니다. 로그인한 후 몇 초 만에 시스템 연결을 시작할 수 있습니다. _얼리 액세스 단계이며, 여러분의 피드백을 환영합니다._

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

## 개요

글로벌 기업은 서로 통신하지 않는 시스템이 복잡하게 얽힌 환경에서 운영됩니다 — ERP, CRM, OA, HR, 재무, 데이터베이스, 지역별 IM 플랫폼 등입니다. FIM One은 이미 사용 중인 모든 시스템을 하나의 에이전트 코어에 연결하는 **올인원 에이전트 플랫폼**입니다 — 한쪽에는 글로벌 SaaS가, 다른 한쪽에는 중국의 전체 기술 스택(Feishu, WeCom, DingTalk, DM, Kingbase 등)이 연결됩니다. 하나의 두뇌. 모든 시스템. 글로벌 SaaS × 중국 스택.

| 모드           | 설명                                              | 액세스                  |
| -------------- | ------------------------------------------------- | ----------------------- |
| **독립형**     | 검색, 코드, KB를 지원하는 범용 AI 어시스턴트       | 포털                    |
| **Copilot**    | 호스트 시스템의 UI에 내장된 AI                   | 임베드 스크립트 / API   |
| **Hub**        | 연결된 모든 시스템을 중앙에서 오케스트레이션하는 AI | 포털 / API              |

```mermaid
graph LR
    ERP <--> Hub["🧠 FIM One Agent Core"]
    Database <--> Hub
    Lark <--> Hub
    Hub <--> CRM
    Hub <--> OA
    Hub <--> API[Custom API]
```

### 스크린샷

**대시보드** — 통계, 활동 트렌드, 토큰 사용량, 에이전트 및 대화에 대한 빠른 액세스.

![Dashboard](./assets/screenshot-dashboard.png)

**에이전트 채팅** — 연결된 데이터베이스에 대한 다단계 도구 호출을 포함한 ReAct 추론.

![Agent Chat](./assets/screenshot-agent-chat.png)

**DAG 플래너** — LLM이 생성한 실행 계획(병렬 단계 및 실시간 상태 추적 포함).

![DAG Planner](./assets/screenshot-dag-planner.png)

### 데모

**에이전트 사용**

![Using Agents](https://github.com/user-attachments/assets/b03d7750-eae6-4b16-9242-4c500d53d6cf)

**플래너 모드 사용**

![Using Planner Mode](https://github.com/user-attachments/assets/2b630496-2e62-4e14-bbdf-b8c707258390)

## 빠른 시작

### Docker (권장)

```bash
git clone https://github.com/fim-ai/fim-one.git
cd fim-one

cp example.env .env
# Edit .env: set LLM_API_KEY (and optionally LLM_BASE_URL, LLM_MODEL)
echo "FIM_SETUP_TOKEN=$(openssl rand -hex 16)" >> .env   # asked for when you create the admin account

docker compose up --build -d
```

http://localhost:3000을 여세요. 처음 실행할 때 설정 토큰(`grep FIM_SETUP_TOKEN .env`)으로 관리자 계정을 생성합니다.

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### 로컬 개발

사전 요구 사항: Python 3.11.5 이상, [uv](https://docs.astral.sh/uv/), Node.js 18 이상, pnpm.

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| 명령어          | 시작되는 항목                       | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000 (UI) + :8000    |
| `./start.sh dev`     | 동일하게 시작되며 핫 리로드 지원             | 동일                           |
| `./start.sh dev:api` | API만, 개발 모드(핫 리로드)   | localhost:8000                 |
| `./start.sh dev:ui`  | 프론트엔드만, 개발 모드(HMR)    | localhost:3000                 |
| `./start.sh api`     | FastAPI만(헤드리스)           | localhost:8000/api             |

> 프로덕션 배포(Docker, 리버스 프록시, 무중단 업데이트)는 [배포 가이드](https://docs.one.fim.ai/quickstart#production-deployment)를 참조하세요.

## 주요 기능

#### 국경 간 연결성
- **세 가지 제공 모드** — 독립형 어시스턴트, 임베디드 Copilot 또는 중앙 Hub를 사용할 수 있으며, 모두 동일한 에이전트 코어를 사용합니다.
- **모든 시스템에 하나의 패턴** — API, 데이터베이스, MCP 서버를 연결합니다. 작업은 인증 주입과 함께 에이전트 도구로 자동 등록됩니다. 점진적 공개 메타 도구를 통해 모든 도구 유형에서 token 사용량을 80% 이상 줄일 수 있습니다.
- **데이터베이스 커넥터** — 대부분의 글로벌 플랫폼이 연결할 수 없는 PostgreSQL, MySQL 및 중국에서 널리 사용되는 엔터프라이즈 데이터베이스(DM, KingbaseES, HighGo)를 지원합니다. 스키마 인트로스펙션 및 AI 기반 주석 처리를 제공합니다.
- **세 가지 구축 방법** — OpenAPI 사양 가져오기, AI 채팅 빌더 사용 또는 MCP 서버 직접 연결을 지원합니다.

#### 계획 및 실행
- **동적 DAG 계획 수립** — LLM이 런타임에 목표를 종속성 그래프로 분해합니다. 하드코딩된 워크플로는 사용하지 않습니다.
- **동시 실행** — 독립적인 단계는 asyncio를 통해 병렬로 실행되며, 총 최대 3라운드까지 자동으로 계획을 재수립합니다(최초 계획 1회와 재계획 2회).
- **ReAct 에이전트** — 자동 오류 복구를 지원하는 구조화된 추론 및 실행 루프입니다.
- **에이전트 하네스** — 프로덕션 수준의 실행 환경입니다. 5계층 토큰 예산 관리를 위한 ContextGuard, 도구 표면을 관리 가능한 수준으로 유지하는 점진적 공개 메타 도구, 목표 이탈을 방지하는 자기 성찰 루프를 제공합니다.
- **훅 시스템** — LLM 루프 외부에서 실행되는 결정론적 강제 적용 시스템입니다. 최초로 제공되는 `ApprovalGateHook`은 채팅 또는 Feishu 그룹에서 사람의 승인 카드가 확인될 때까지 민감한 도구 호출을 차단합니다. 감사 로깅, 읽기 전용 모드 보호, 속도 제한으로 확장할 수 있습니다(v0.9).
- **콘텐츠 보호 장치** — 3계층 안전 체계를 제공합니다. 도구 권한 훅(작업), 자격 증명 / SSRF / MCP 인증 검사(프로토콜), 콘텐츠 보호 장치(입력/출력 텍스트)로 구성됩니다. 기본 탈옥 문구 탐지기는 LLM을 호출하기 전에 턴을 중단하여 토큰을 절약하고, 채팅에 차단 사실을 명확히 알립니다. 출력 보호 장치는 `FIM_GUARDRAILS_OUTPUT`을 통해 선택적으로 활성화할 수 있습니다.
- **자동 라우팅** — 자동 모드는 각 쿼리를 분류하여 ReAct 또는 DAG로 라우팅합니다. 에이전트별 및 메시지별로 선택할 수 있으며, 기본값은 ReAct입니다.
- **확장 사고** — OpenAI o-series, Gemini 2.5+, Claude를 위한 사고 과정(chain-of-thought)을 지원합니다.
- **프롬프트 캐시 관측성** — Anthropic 프롬프트 캐시의 `read/create` 토큰 수를 턴마다 수집하고, 채팅의 `done` 페이로드에 표시하며 로그에도 기록합니다. 이를 통해 운영자는 캐시 적중 여부를 확인하고 할인 혜택을 적용하지 않는 릴레이 스테이션을 감지할 수 있습니다.

#### 워크플로 및 도구
- **비주얼 워크플로 편집기** — 15가지 노드 유형과 드래그 앤 드롭 캔버스(React Flow v12)를 제공하며, JSON으로 가져오기 및 내보내기를 지원합니다. 선택적 모듈이며 기본적으로 비활성화되어 있습니다. 관리자가 관리자 → 설정 → 모듈에서 활성화할 수 있습니다.
- **스마트 파일 처리** — 업로드된 파일은 작은 경우 컨텍스트에 자동으로 인라인되며, 필요한 경우 `read_uploaded_file` 도구를 통해 읽을 수 있습니다. 지능형 문서 처리 기능을 통해 모델이 비전 기능을 지원하면 PDF, DOCX, PPTX 파일을 이미지 추출이 포함된 비전 인식 방식으로 처리합니다. 스마트 PDF 모드는 텍스트가 많은 페이지에서 텍스트를 추출하고 스캔된 페이지는 이미지로 렌더링합니다.
- **범용 문서 변환** — 기본 제공되는 `convert_to_markdown` 도구는 Microsoft MarkItDown을 사용하여 PDF / Word / Excel / PowerPoint / HTML / 이미지 / 오디오 / Outlook `.msg` / EPUB / YouTube 트랜스크립트를 깔끔한 Markdown으로 변환합니다. 비전 기능을 지원하는 LLM은 포함된 이미지와 스캔된 페이지를 OCR로 처리합니다. Claude, Gemini, Bedrock 및 LiteLLM이 지원하는 모든 제공업체에서 사용할 수 있으며, 제공업체별 어댑터 코드는 필요하지 않습니다.
- **플러그형 도구** — Python, Node.js, 셸 실행을 지원하며, 선택적으로 Docker 샌드박스를 사용할 수 있습니다(`CODE_EXEC_BACKEND=docker`).
- **V4A 패치 편집** — `find_replace`를 넘어, 에이전트는 `file_ops.apply_patch`를 통해 퍼지 공백 매칭을 지원하는 라인 헝크 패치를 적용할 수 있습니다. 따라서 정확한 부분 문자열 매칭이 취약할 수 있는 여러 줄 편집도 안정적으로 처리합니다.
- **전체 RAG 파이프라인** — Jina 임베딩 + LanceDB + 하이브리드 검색 + 리랭커 + 인라인 `[N]` 인용을 제공합니다. 비전 인식 수집 기능은 스캔된 PDF와 Office 문서에 포함된 이미지를 워크스페이스의 기본 비전 LLM으로 전달하여 OCR을 수행합니다.
- **도구 아티팩트** — 풍부한 출력(HTML 미리보기, 파일)을 채팅 내에서 렌더링합니다.

#### 메시징 채널 (v0.8)
- **조직 단위 IM 브리지** — Feishu, Lark, Slack, WeCom 및 이메일을 지원하는 아웃바운드 메시징용 `BaseChannel` 추상화입니다.
- **Fernet 암호화 자격 증명** — 앱 시크릿과 암호화 키를 저장 시 암호화하며, 모든 인바운드 콜백의 서명을 검증합니다.
- **대화형 승인 카드** — 채널 네이티브 `GateHook`(현재 Feishu 지원, Slack/Teams는 다음 지원 예정)이 민감한 도구 호출이 발생하면 그룹에 승인 / 거부 카드를 게시합니다. 그룹 구성원이 결정을 선택할 때까지 도구가 차단됩니다. 별도의 워크플로 엔진 없이도 휴먼 인 더 루프 승인을 제공합니다.
- **에이전트별 승인 라우팅 구성** — 세 가지 모드(자동 / 인라인만 / 채널만)와 승인자 범위 선택기(시작자 / 에이전트 소유자 / 조직 구성원 누구나)를 제공합니다. 결정이 채팅에서 내려졌는지 채널에서 내려졌는지와 관계없이 하나의 감사 경로에 `approver_user_id`와 `decided_at`이 기록됩니다. 연결된 채널이 없으면 자동 모드가 인라인으로 대체되므로 에이전트는 항상 실제 승인 UX를 사용할 수 있습니다.
- **작업 완료 알림** — 장시간 실행되는 ReAct 또는 DAG 에이전트는 작업이 완료되면 조직의 채널에 요약 카드를 전송할 수 있습니다. 설정 → 에이전트 → 알림에서 에이전트별로 구성할 수 있습니다.
- **찾아보기 및 선택 UI** — 공급업체 콘솔에서 원시 채널 ID를 복사할 필요가 없습니다. 포털이 IM 플랫폼의 API를 호출하고 그룹 선택기를 표시합니다.

#### 플랫폼
- **멀티 테넌트** — JWT 인증, 조직 격리, 사용량 분석 및 커넥터 지표를 제공하는 관리자 패널. 교차 워커 릴레이를 위한 Redis 인터럽트 브로커와 `WORKERS=N`을 통한 멀티 워커를 지원합니다.
- **마켓플레이스** — 에이전트, API 커넥터 및 MCP 서버를 게시하고 구독할 수 있으며, 해당 모듈이 활성화된 경우 스킬과 워크플로도 지원합니다. 지식 베이스와 데이터베이스 커넥터는 소유자에게 비공개로 유지됩니다.
- **글로벌 스킬(SOP)** — 모든 사용자에게 로드되는 재사용 가능한 운영 절차이며, 프로그레시브 모드에서는 토큰을 약 80% 절감합니다. 선택적 모듈이며 기본적으로 비활성화되어 있습니다.
- **Stripe 결제 및 사용자별 할당량** — Stripe Checkout + Customer Portal을 통한 선택적 Pro 플랜 업그레이드. 할당량 적용 순서(사용자별 재정의 → 플랜 등급 → 시스템 기본값)에서 `0`은 무제한을 의미합니다. 관리자 기능 플래그가 전체 파이프라인을 제어하므로 Stripe를 사용하지 않는 프라이빗 배포 환경도 불필요한 구성 없이 사용할 수 있습니다.
- **평가 센터** — 테스트 데이터셋 관리, LLM이 평가한 결과를 사용하는 병렬 평가 실행, 케이스별 통과/실패/지연 시간/토큰 결과 뷰어 및 자동 폴링을 제공합니다.
- **대화 복구** — 중단된 턴 이후에도 합성 `tool_result` 행이 유지됩니다. 클라이언트는 지수 백오프와 "재연결 중…" 표시기를 사용해 `/chat/resume`을 통해 끊어진 SSE 스트림에 자동으로 다시 연결합니다.
- **7개 언어** — EN, ZH, ZH-TW, JA, KO, DE, FR. 번역은 [완전히 자동화](https://docs.one.fim.ai/contributing#i18n)되어 있으며, 단일 용어집이 모든 LLM 번역 호출(JSON, MDX, README)을 관리합니다. pre-commit hook은 생성된 로케일 파일을 수동으로 편집하지 못하도록 차단합니다.
- **최초 실행 설정 마법사**, 다크/라이트 테마, 명령 팔레트, 스트리밍 SSE, DAG 시각화.

> 자세히 알아보기: [아키텍처](https://docs.one.fim.ai/architecture/system-overview) · [Hook 시스템](https://docs.one.fim.ai/architecture/hook-system) · [채널](https://docs.one.fim.ai/configuration/channels/overview) · [실행 모드](https://docs.one.fim.ai/concepts/execution-modes) · [Why FIM One](https://docs.one.fim.ai/why) · [경쟁 환경](https://docs.one.fim.ai/strategy/competitive-landscape)

## 아키텍처

```mermaid
graph TB
    subgraph app["Application Layer"]
        a["Portal · API · Feishu · Slack · WeCom · Email · Custom Webhooks"]
    end
    subgraph mid["FIM One"]
        direction LR
        m1["Integrations<br/>API / DB / MCP"] ~~~ m2["Orch Engine<br/>ReAct / DAG"] ~~~ m3["RAG /<br/>Knowledge"] ~~~ m5["Hook System<br/>+ Channels"] ~~~ m4["Auth /<br/>Admin"]
    end
    subgraph biz["Business Systems"]
        b["ERP · CRM · OA · Finance · Databases · Contract Mgmt · Custom APIs"]
    end
    app --> mid --> biz
```

각 커넥터와 채널은 표준화된 브리지입니다. 에이전트는 SAP, 사용자 지정 계약 시스템 또는 Feishu 그룹 중 어디와 통신하는지 알거나 신경 쓸 필요가 없습니다. Hook System은 승인, 감사 및 속도 제한을 위해 LLM 루프 외부에서 플랫폼 코드를 실행하고, 채널은 외부 IM 플랫폼으로 아웃바운드 알림과 승인 카드를 전달합니다. 자세한 내용은 [커넥터 아키텍처](https://docs.one.fim.ai/architecture/connector-architecture), [Hook System](https://docs.one.fim.ai/architecture/hook-system) 및 [채널](https://docs.one.fim.ai/configuration/channels/overview)을 참조하세요.

## 구성

FIM One은 **모든 OpenAI 호환 제공업체**와 함께 사용할 수 있습니다.

| 제공업체           | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| ------------------ | ------------- | ------------------------------ | -------------------- |
| **OpenAI**         | `sk-...`      | *(기본값)*                    | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama** (로컬) | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

최소 `.env` 구성:

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> 전체 참조: [환경 변수](https://docs.one.fim.ai/configuration/environment-variables)

## 기술 스택

| 계층        | 기술                                                               |
| ----------- | ------------------------------------------------------------------ |
| 백엔드      | Python 3.11.5+, FastAPI, SQLAlchemy, Alembic, asyncio              |
| 프론트엔드  | Next.js 15, React 18, Tailwind CSS, shadcn/ui, React Flow v12      |
| AI / RAG    | OpenAI 호환 LLM, Jina AI (임베딩 + 검색), LanceDB                  |
| 데이터베이스 | SQLite (개발) / PostgreSQL (프로덕션)                              |
| 메시징      | `BaseChannel` 추상화 (Feishu/Lark 기본 제공), Fernet 암호화 자격 증명, HMAC 서명 검증 |
| 인프라      | Docker, uv, pnpm, SSE 스트리밍                                    |

## 개발

```bash
uv sync --all-extras          # install dependencies
pytest                         # run tests
pytest --cov=fim_one           # with coverage
ruff check src/ tests/         # lint
mypy src/                      # type check
bash scripts/setup-hooks.sh    # install git hooks (enables auto i18n)
```

## 로드맵

버전 기록과 계획된 기능에 대한 자세한 내용은 전체 [로드맵](https://docs.one.fim.ai/roadmap)을 참조하세요.

## FAQ

배포, LLM 제공업체, 시스템 요구 사항 등에 관한 일반적인 질문은 [FAQ](https://docs.one.fim.ai/faq)를 참조하세요.

## 기여

코드, 문서, 번역, 버그 리포트, 아이디어 등 모든 형태의 기여를 환영합니다.

> **Pioneer Program**: PR이 병합된 최초 100명의 기여자는 영구 크레딧, 배지, 우선 이슈 지원을 제공받는 **창립 기여자**로 인정됩니다. [자세히 알아보기 &rarr;](CONTRIBUTING.md#-pioneer-program)

**빠른 링크:**

- [**기여 가이드**](CONTRIBUTING.md) — 설정, 규칙, PR 프로세스
- [**개발 규칙**](https://docs.one.fim.ai/contributing) — 타입 안전성, 테스트 및 코드 품질 표준
- [**첫 기여자용 이슈**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — 신규 기여자를 위해 선별된 이슈
- [**공개 이슈**](https://github.com/fim-ai/fim-one/issues) — 버그 및 기능 요청

**보안:** 민감한 취약점에 대해서는 공개 이슈를 생성하지 마세요. [GitHub Security Advisories](https://github.com/fim-ai/fim-one/security/advisories/new)를 통해 비공개로 신고하거나 security@fim.ai로 이메일을 보내 주세요. [SECURITY.md](SECURITY.md)를 참조하세요.

## 활동

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## 기여자

다음의 훌륭한 분들께 감사드립니다([이모지 키](https://allcontributors.org/docs/en/emoji-key)):

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/tao-hpu"><img src="https://avatars.githubusercontent.com/u/1250043?v=4?s=80" width="80px;" alt="Tao An"/><br /><sub><b>Tao An</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/commits?author=tao-hpu" title="Code">💻</a> <a href="#maintenance-tao-hpu" title="Maintenance">🚧</a> <a href="#design-tao-hpu" title="Design">🎨</a> <a href="https://github.com/fim-ai/fim-one/commits?author=tao-hpu" title="Documentation">📖</a> <a href="#projectManagement-tao-hpu" title="Project Management">📆</a> <a href="#ideas-tao-hpu" title="Ideas, Planning, & Feedback">🤔</a> <a href="#infra-tao-hpu" title="Infrastructure (Hosting, Build-Tools, etc)">🚇</a> <a href="https://github.com/fim-ai/fim-one/issues?q=author%3Atao-hpu" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=tao-hpu" title="Tests">⚠️</a> <a href="#security-tao-hpu" title="Security">🛡️</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/tgonzalezc5"><img src="https://avatars.githubusercontent.com/u/102870299?v=4?s=80" width="80px;" alt="Teo Gonzalez Collazo"/><br /><sub><b>Teo Gonzalez Collazo</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/commits?author=tgonzalezc5" title="Code">💻</a> <a href="https://github.com/fim-ai/fim-one/commits?author=tgonzalezc5" title="Tests">⚠️</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Houjiawei330"><img src="https://avatars.githubusercontent.com/u/49180524?v=4?s=80" width="80px;" alt="Houx."/><br /><sub><b>Houx.</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/commits?author=Houjiawei330" title="Code">💻</a> <a href="https://github.com/fim-ai/fim-one/issues?q=author%3AHoujiawei330" title="Bug reports">🐛</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/wcboy"><img src="https://avatars.githubusercontent.com/u/85050716?v=4?s=80" width="80px;" alt="Chenying Wang"/><br /><sub><b>Chenying Wang</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/commits?author=wcboy" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Joshua-Medvinsky"><img src="https://avatars.githubusercontent.com/u/76570188?v=4?s=80" width="80px;" alt="Joshua Medvinsky"/><br /><sub><b>Joshua Medvinsky</b></sub></a><br /><a href="#security-Joshua-Medvinsky" title="Security">🛡️</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Aryan-theccool"><img src="https://avatars.githubusercontent.com/u/146411259?v=4?s=80" width="80px;" alt="Aryan singh Bhadoria"/><br /><sub><b>Aryan singh Bhadoria</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/issues?q=author%3AAryan-theccool" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=Aryan-theccool" title="Documentation">📖</a> <a href="https://github.com/fim-ai/fim-one/commits?author=Aryan-theccool" title="Tests">⚠️</a> <a href="https://github.com/fim-ai/fim-one/commits?author=Aryan-theccool" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://portfolio-alexgonzalez33.vercel.app/"><img src="https://avatars.githubusercontent.com/u/82875882?v=4?s=80" width="80px;" alt="alexcastgonz"/><br /><sub><b>alexcastgonz</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/issues?q=author%3Apcbeingused333" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused333" title="Documentation">📖</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused333" title="Tests">⚠️</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused333" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/ryangoho"><img src="https://avatars.githubusercontent.com/u/320067612?v=4?s=80" width="80px;" alt="Ryan Goh"/><br /><sub><b>Ryan Goh</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/issues?q=author%3Aryangoho" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=ryangoho" title="Documentation">📖</a> <a href="https://github.com/fim-ai/fim-one/commits?author=ryangoho" title="Tests">⚠️</a> <a href="https://github.com/fim-ai/fim-one/commits?author=ryangoho" title="Code">💻</a></td>
    </tr>
    <tr>
      <td align="center" valign="top" width="12.5%"><a href="https://portfolio-alexgonzalez33.vercel.app/"><img src="https://avatars.githubusercontent.com/u/82875882?v=4?s=80" width="80px;" alt="Alex Castillo González"/><br /><sub><b>Alex Castillo González</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/issues?q=author%3Apcbeingused33" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused33" title="Documentation">📖</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused33" title="Tests">⚠️</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused33" title="Code">💻</a></td>
    </tr>
  </tbody>
</table>

<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->

<!-- ALL-CONTRIBUTORS-LIST:END -->

이 프로젝트는 [all-contributors](https://allcontributors.org/) 사양을 따릅니다. 모든 종류의 기여를 환영합니다!

## FIM 소개

FIM One은 [FIM](https://fim.ai)에서 개발합니다. FIM은 서로 독립적인 두 회사가 공동으로 사용하는 브랜드입니다. FIM Labs Pte. Ltd. (싱가포르) 및 Beijing FIM Network Technology Co., Ltd. (베이징, 2013년 설립).

## 라이선스

FIM One Source Available License입니다. 이는 **OSI가 승인한 오픈 소스 라이선스가 아닙니다.**

**허용됨**: 내부 사용, 수정, 라이선스를 그대로 유지한 배포, 경쟁하지 않는 애플리케이션에 임베딩.

**제한됨**: 멀티 테넌트 SaaS, 경쟁 에이전트 플랫폼, 화이트 라벨링, 브랜딩 제거.

상업용 라이선스 문의는 [GitHub](https://github.com/fim-ai/fim-one)에 이슈를 등록해 주세요.

전체 조건은 [LICENSE](LICENSE)를 참조하세요.

---

<div align="center">

🌐 [웹사이트](https://one.fim.ai/) · 📖 [문서](https://docs.one.fim.ai) · 📋 [변경 로그](https://docs.one.fim.ai/changelog) · 🐛 [버그 신고](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

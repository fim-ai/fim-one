<div align="center">

![FIM One Banner](./assets/banner.jpg)

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One 从未发行或授权发行任何加密货币或代币。**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**面向全球与中国企业的一体化智能体平台。**
*通过一个智能体核心，连接您现有的所有系统——从全球 SaaS 到中国技术栈。*

🌐 [网站](https://one.fim.ai/) · 📖 [文档](https://docs.one.fim.ai) · 📋 [变更日志](https://docs.one.fim.ai/changelog) · 🐛 [报告 Bug](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ 跳过设置——立即在云端试用 FIM One。**
> 托管版本已上线：[cloud.one.fim.ai](https://cloud.one.fim.ai/)——无需 Docker、无需 API 密钥、无需配置。登录后即可在几秒钟内开始连接您的系统。_抢先体验，欢迎反馈。_

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

重要：`<!--CODE_BLOCK_N-->` 占位符表示预先提取的代码块。请完整保留每个占位符。请勿翻译、修改或删除它们。

## 概览

全球企业运行着大量彼此无法通信的系统——ERP、CRM、OA、HR、财务系统、数据库，以及分布于各个地区的 IM 平台。FIM One 是**一体化智能体平台**，可将你现有的所有系统接入同一个智能体核心——一端是全球 SaaS，另一端是完整的中国技术栈（Feishu、WeCom、DingTalk、DM、Kingbase 等）。一个大脑。每个系统。全球 SaaS × 中国技术栈。

| 模式 | 说明 | 访问方式 |
| -------------- | ------------------------------------------------------- | ----------------------- |
| **独立模式** | 通用 AI 助手——搜索、代码、知识库 | 门户 |
| **Copilot** | 嵌入宿主系统 UI 的 AI | API（计划支持嵌入） |
| **中枢** | 跨所有已连接系统的中央 AI 编排 | 门户 / API |

````mermaid
graph LR
    ERP <--> Hub["🧠 FIM One Agent Core"]
    Database <--> Hub
    Lark <--> Hub
    Hub <--> CRM
    Hub <--> OA
    Hub <--> API[Custom API]
````

### 截图

**仪表板** — 统计数据、活动趋势、令牌使用情况以及对智能体和对话的快速访问。

![Dashboard](./assets/screenshot-dashboard.png)

**智能体聊天** — 针对连接的数据库进行 ReAct 推理和多步工具调用。

![Agent Chat](./assets/screenshot-agent-chat.png)

**DAG 规划器** — LLM 生成的执行计划，支持并行步骤和实时状态跟踪。

![DAG Planner](./assets/screenshot-dag-planner.png)

### 演示

**使用智能体**

![Using Agents](https://github.com/user-attachments/assets/b03d7750-eae6-4b16-9242-4c500d53d6cf)

**使用规划器模式**

![Using Planner Mode](https://github.com/user-attachments/assets/2b630496-2e62-4e14-bbdf-b8c707258390)

## 快速开始

### Docker（推荐）

```bash
git clone https://github.com/fim-ai/fim-one.git
cd fim-one

cp example.env .env
# Edit .env: set LLM_API_KEY (and optionally LLM_BASE_URL, LLM_MODEL)

docker compose up --build -d
```

打开 http://localhost:3000 — 首次启动时，你需要创建一个管理员账户。就这么简单。

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### 本地开发

前置条件：Python 3.11+、[uv](https://docs.astral.sh/uv/)、Node.js 18+、pnpm。

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| 命令          | 启动内容                       | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000 (UI) + :8000    |
| `./start.sh dev`     | 相同，带热重载             | 相同                           |
| `./start.sh dev:api` | 仅 API，开发模式（热重载）   | localhost:8000                 |
| `./start.sh dev:ui`  | 仅前端，开发模式（HMR）    | localhost:3000                 |
| `./start.sh api`     | FastAPI 仅（无界面）           | localhost:8000/api             |

> 关于生产部署（Docker、反向代理、零停机更新），请参阅[部署指南](https://docs.one.fim.ai/quickstart#production-deployment)。

## 主要功能

#### 跨境连接
- **三种交付模式** —— 独立助手、嵌入式 Copilot 或中央 Hub；使用相同的智能体核心。
- **任意系统，一种模式** —— 连接 API、数据库和 MCP 服务器。操作会自动注册为智能体工具，并注入身份验证信息。渐进式披露元工具可将所有工具类型的 token 用量降低 80% 以上。
- **数据库连接器** —— PostgreSQL、MySQL，以及全球大多数平台无法连接的中国常见企业数据库（DM、KingbaseES、HighGo）。支持模式内省和 AI 驱动的注释。
- **三种构建方式** —— 导入 OpenAPI 规范、使用 AI 聊天构建器，或直接连接 MCP 服务器。

#### 规划与执行
- **动态DAG规划** —— LLM在运行时将目标分解为依赖图。不使用硬编码工作流。
- **并发执行** —— 独立步骤通过asyncio并行运行；总共最多自动重新规划3轮（首次规划加2次重新规划）。
- **ReAct智能体** —— 采用结构化的推理与行动循环，并支持自动错误恢复。
- **智能体运行框架** —— 生产级执行环境：使用ContextGuard进行5层token预算管理，使用渐进式披露元工具控制工具表面的复杂度，并通过自我反思循环应对目标漂移。
- **钩子系统** —— 在LLM循环之外运行的确定性强制机制。首个已发布的钩子是`ApprovalGateHook`，它会要求敏感工具调用先通过聊天中的人工审批卡片或Feishu群中的审批。可扩展用于审计日志、只读模式防护和速率限制（v0.9）。
- **内容防护** —— 三层安全机制：工具权限钩子（操作）、凭据／SSRF／MCP身份验证检查（协议），以及内容防护（输入／输出文本）。默认的越狱短语检测器会在调用LLM前中止本轮请求，从而节省token，并在聊天中显示清晰的拦截通知。可通过`FIM_GUARDRAILS_OUTPUT`选择启用输出防护。
- **自动路由** —— 自动模式会对每个查询进行分类，并将其路由至ReAct或DAG。可按智能体和消息分别选择；默认使用ReAct。
- **扩展思考** —— 支持OpenAI o系列、Gemini 2.5+和Claude的思维链。
- **提示词缓存可观测性** —— 按轮次捕获Anthropic提示词缓存的`read/create` token计数，在聊天的`done`负载中提供并记录，以便运营人员验证缓存命中情况，并检测未遵守折扣的中继站。

#### 工作流与工具
- **可视化工作流编辑器** —— 支持9种节点类型、拖放式画布（React Flow v12），并可导入/导出为 JSON。可选模块，默认关闭；管理员可在管理员 → 设置 → 模块中启用。
- **智能文件处理** —— 上传的文件会自动内联到上下文中（小型文件），或通过 `read_uploaded_file` 工具按需读取。智能文档处理：当模型支持视觉能力时，PDF、DOCX 和 PPTX 文件会进行视觉感知处理，并提取其中的嵌入图像。智能 PDF 模式会从文本丰富的页面中提取文本，并将扫描页面渲染为图像。
- **通用文档转换** —— 内置 `convert_to_markdown` 工具通过 Microsoft MarkItDown，将 PDF / Word / Excel / PowerPoint / HTML / 图像 / 音频 / Outlook `.msg` / EPUB / YouTube 字幕转换为整洁的 Markdown。支持视觉能力的 LLM 可对嵌入图像和扫描页面执行 OCR——兼容 Claude、Gemini、Bedrock 以及任何 LiteLLM 支持的提供商，无需为每个提供商编写适配器代码。
- **可插拔工具** —— 支持 Python、Node.js 和 shell 执行，并可选用 Docker 沙箱（`CODE_EXEC_BACKEND=docker`）。
- **V4A 补丁编辑** —— 除了 `find_replace` 外，智能体还可以通过 `file_ops.apply_patch` 应用支持模糊空白匹配的行块补丁——对于多行编辑更加稳健，因为这类编辑使用精确子字符串匹配时容易失败。
- **完整的 RAG 管道** —— Jina 嵌入 + LanceDB + 混合检索 + 重排器 + 内联 `[N]` 引用。具备视觉感知能力的数据摄取流程会将扫描 PDF 和 Office 嵌入图像交由工作区的默认视觉 LLM 执行 OCR。
- **工具产物** —— 丰富的输出（HTML 预览、文件）会直接在聊天中渲染。

#### 消息通道（v0.8）
- **组织级 IM 桥接** —— 使用 `BaseChannel` 抽象，为 Slack、Microsoft Teams、Discord、Feishu（Lark）、WeCom 和 DingTalk 提供跨平台出站消息能力。首个上线实现为 Feishu；Slack / Teams / WeCom / 电子邮件计划后续支持。
- **Fernet 加密凭据** —— 应用密钥和加密密钥在静态存储时均经过加密；每个入站回调都会进行签名验证。
- **交互式审批卡片** —— 通道原生的 `GateHook`（当前支持 Feishu，接下来支持 Slack/Teams）会在敏感工具调用触发时向你的群组发送“审批 / 拒绝”卡片；在群组成员点击作出决定前，工具调用会保持阻塞。无需自定义工作流引擎即可实现人在回路中的审批。
- **按智能体配置审批路由** —— 提供三种模式（自动 / 仅内联 / 仅通道）以及审批人范围选择器（发起者 / 智能体所有者 / 任意组织成员）。无论结果来自聊天还是通道，统一的审计路径都会记录 `approver_user_id` 和 `decided_at`。如果未关联通道，自动模式会回退到内联审批，确保智能体始终获得真实的审批体验。
- **任务完成通知** —— 长时间运行的 ReAct 或 DAG 智能体可以在工作完成时向组织的通道推送摘要卡片。可在设置 → 智能体 → 通知中按智能体进行配置。
- **浏览并选择界面** —— 无需再从供应商控制台复制原始通道 ID；门户会调用 IM 平台的 API，并显示群组选择器。

#### 平台
- **多租户** —— JWT 身份验证、组织隔离、带有使用情况分析和连接器指标的管理员面板。通过 `WORKERS=N` 支持多工作进程，并使用 Redis 中断代理在不同工作进程之间中继。
- **市场** —— 发布和订阅智能体、API 连接器和 MCP 服务器；启用相应模块后，还可发布和订阅技能与工作流。知识库和数据库连接器对其所有者保持私有。
- **全局技能（SOP）** —— 为每位用户加载的可复用操作流程；渐进模式可将 token 使用量减少约 80%。可选模块，默认关闭。
- **Stripe 计费与每用户配额** —— 通过 Stripe Checkout 和 Customer Portal 可选升级 Pro 套餐。配额链（每用户覆盖值 → 套餐层级 → 系统默认值）使用 `0` 表示无限制。管理员功能标志控制整个流程；不使用 Stripe 的私有部署保持简洁。
- **评测中心** —— 测试数据集管理、由 LLM 评测判断结果的并行评测运行，以及按用例查看通过/失败、延迟和 token 结果，并支持自动轮询。
- **对话恢复** —— 中断轮次后会持久化合成的 `tool_result` 行；客户端会通过 `/chat/resume` 使用指数退避自动重新连接断开的 SSE 流，并显示“正在重新连接……”指示器。
- **6 种语言** —— EN、ZH、JA、KO、DE、FR。翻译[完全自动化](https://docs.one.fim.ai/contributing#i18n)——单一术语表驱动每次 LLM 翻译调用（JSON、MDX、README），预提交钩子会拒绝手动编辑生成的语言环境文件。
- **首次运行设置向导**、深色/浅色主题、命令面板、流式 SSE、DAG 可视化。

> 深入了解：[架构](https://docs.one.fim.ai/architecture/system-overview) · [钩子系统](https://docs.one.fim.ai/architecture/hook-system) · [通道](https://docs.one.fim.ai/configuration/channels/overview) · [执行模式](https://docs.one.fim.ai/concepts/execution-modes) · [为什么选择 FIM One](https://docs.one.fim.ai/why) · [竞争格局](https://docs.one.fim.ai/strategy/competitive-landscape)

## 架构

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

每个连接器和通道都是标准化的桥梁——智能体无需了解或关心它正在与 SAP、自定义合同系统还是 Feishu 群组进行通信。钩子系统在 LLM 循环之外运行平台代码，用于处理审批、审计和速率限制；通道则将出站通知和审批卡片发送到外部 IM 平台。详情请参阅[连接器架构](https://docs.one.fim.ai/architecture/connector-architecture)、[钩子系统](https://docs.one.fim.ai/architecture/hook-system)和[通道](https://docs.one.fim.ai/configuration/channels/overview)。

## 配置

FIM One 支持**任何 OpenAI 兼容的提供商**：

| 提供商           | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| ------------------ | ------------- | ------------------------------ | -------------------- |
| **OpenAI**         | `sk-...`      | *(默认)*                    | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama** (本地) | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

最小化 `.env`：

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> 完整参考：[环境变量](https://docs.one.fim.ai/configuration/environment-variables)

## 技术栈

| 层级       | 技术                                                               |
| ---------- | ------------------------------------------------------------------ |
| 后端       | Python 3.11+、FastAPI、SQLAlchemy、Alembic、asyncio                |
| 前端       | Next.js 15、React 18、Tailwind CSS、shadcn/ui、React Flow v12      |
| AI / RAG   | 兼容 OpenAI 的 LLM、Jina AI（嵌入 + 搜索）、LanceDB                |
| 数据库     | SQLite（开发）/ PostgreSQL（生产）                                  |
| 消息传递   | `BaseChannel` 抽象（已提供 Feishu/Lark 支持）、使用 Fernet 加密的凭据、HMAC 签名验证 |
| 基础设施   | Docker、uv、pnpm、SSE 流式传输                                     |

## 开发

```bash
uv sync --all-extras          # install dependencies
pytest                         # run tests
pytest --cov=fim_one           # with coverage
ruff check src/ tests/         # lint
mypy src/                      # type check
bash scripts/setup-hooks.sh    # install git hooks (enables auto i18n)
```

## 路线图

查看完整的[路线图](https://docs.one.fim.ai/roadmap)了解版本历史和计划功能。

## 常见问题

关于部署、LLM 提供商、系统要求等常见问题 — 请查看 [常见问题](https://docs.one.fim.ai/faq)。

## 贡献

我们欢迎各种形式的贡献——代码、文档、翻译、错误报告和想法。

> **先锋计划**：前100位成功合并PR的贡献者将被授予**创始贡献者**称号，享有永久署名、徽章和优先问题支持。[了解更多 &rarr;](CONTRIBUTING.md#-pioneer-program)

**快速链接：**

- [**贡献指南**](CONTRIBUTING.md) —— 设置、约定和PR流程
- [**开发约定**](https://docs.one.fim.ai/contributing) —— 类型安全、测试和代码质量标准
- [**适合新手的问题**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) —— 为新贡献者精选
- [**未解决的问题**](https://github.com/fim-ai/fim-one/issues) —— 错误和功能请求

**安全性：** 请勿针对敏感漏洞创建公开问题。请通过 [GitHub 安全公告](https://github.com/fim-ai/fim-one/security/advisories/new) 私下报告，或发送邮件至 security@fim.ai。请参阅 [SECURITY.md](SECURITY.md)。

## 活动

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## 贡献者

感谢这些优秀的贡献者（[表情符号说明](https://allcontributors.org/docs/en/emoji-key)）：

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

本项目遵循 [all-contributors](https://allcontributors.org/) 规范。欢迎任何形式的贡献！

## 关于 FIM

FIM One 由 [FIM](https://fim.ai) 开发。FIM 是两个独立公司共用的品牌：FIM Labs Pte. Ltd.（新加坡）和北京飞沐网络科技有限公司（北京，成立于 2013 年）。

## 许可证

FIM One 源代码可用许可证。这**不是** OSI 批准的开源许可证。

**允许**：内部使用、修改、保持许可证完整的分发、嵌入到非竞争应用中。

**限制**：多租户 SaaS、竞争性智能体平台、白标、移除品牌标识。

如有商业许可咨询，请在 [GitHub](https://github.com/fim-ai/fim-one) 上提交 issue。

完整条款见 [LICENSE](LICENSE)。

---

<div align="center">

🌐 [网站](https://one.fim.ai/) · 📖 [文档](https://docs.one.fim.ai) · 📋 [更新日志](https://docs.one.fim.ai/changelog) · 🐛 [报告问题](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

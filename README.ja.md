<div align="center">

![FIM One Banner](./assets/banner.jpg)

![Python 3.11.5+](https://img.shields.io/badge/python-3.11.5%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One は、暗号資産や token の発行・認可を行っていません。**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**グローバル企業と中国企業のためのオールインワン・エージェントプラットフォーム。**
*すでに利用しているすべてのシステムを、グローバル SaaS から中国のテクノロジースタックまで、1つのエージェントコアで接続します。*

🌐 [Webサイト](https://one.fim.ai/) · 📖 [ドキュメント](https://docs.one.fim.ai) · 📋 [変更履歴](https://docs.one.fim.ai/changelog) · 🐛 [バグを報告](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ セットアップを省略 — Cloud で FIM One を試す。**
> マネージド版を [cloud.one.fim.ai](https://cloud.one.fim.ai/) で提供しています — Docker、API キー、設定は不要です。サインインして、数秒でシステムの接続を始められます。_アーリーアクセス中です。フィードバックをお待ちしています。_

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

## 概要

グローバル企業では、ERP、CRM、OA、HR、財務、データベース、地域ごとのIMプラットフォームなど、互いに連携しないシステムが乱立しています。FIM Oneは、すでに運用しているすべてのシステムを1つのエージェントコアに接続する**オールインワンのエージェントプラットフォーム**です。一方にはグローバルSaaS、もう一方には中国のフルスタック（Feishu、WeCom、DingTalk、DM、Kingbaseなど）を接続します。1つの頭脳。すべてのシステム。グローバルSaaS × 中国スタック。

| モード           | 概要                                                    | アクセス                  |
| -------------- | ------------------------------------------------------- | ----------------------- |
| **スタンドアロン** | 汎用AIアシスタント — 検索、コード、ナレッジベース         | ポータル                  |
| **コパイロット**    | ホストシステムのUIに組み込まれたAI                       | 埋め込みスクリプト / API      |
| **ハブ**        | 接続されたすべてのシステムを横断するAIオーケストレーション   | ポータル / API            |

```mermaid
graph LR
    ERP <--> Hub["🧠 FIM One Agent Core"]
    Database <--> Hub
    Lark <--> Hub
    Hub <--> CRM
    Hub <--> OA
    Hub <--> API[Custom API]
```

### スクリーンショット

**ダッシュボード** — 統計情報、アクティビティトレンド、トークン使用量、およびエージェントと会話への高速アクセス。

![Dashboard](./assets/screenshot-dashboard.png)

**エージェント チャット** — 接続されたデータベースに対する複数ステップのツール呼び出しを伴う ReAct 推論。

![Agent Chat](./assets/screenshot-agent-chat.png)

**DAG プランナー** — LLM生成の実行計画、並列ステップ、およびライブステータス追跡。

![DAG Planner](./assets/screenshot-dag-planner.png)

### デモ

**エージェントの使用**

![Using Agents](https://github.com/user-attachments/assets/b03d7750-eae6-4b16-9242-4c500d53d6cf)

**プランナーモードの使用**

![Using Planner Mode](https://github.com/user-attachments/assets/2b630496-2e62-4e14-bbdf-b8c707258390)

## クイックスタート

### Docker（推奨）

```bash
git clone https://github.com/fim-ai/fim-one.git
cd fim-one

cp example.env .env
# Edit .env: set LLM_API_KEY (and optionally LLM_BASE_URL, LLM_MODEL)
echo "FIM_SETUP_TOKEN=$(openssl rand -hex 16)" >> .env   # asked for when you create the admin account

docker compose up --build -d
```

http://localhost:3000 を開きます。初回起動時に、セットアップトークン（`grep FIM_SETUP_TOKEN .env`）を使用して管理者アカウントを作成します。

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### ローカル開発

前提条件：Python 3.11.5 以降、[uv](https://docs.astral.sh/uv/)、Node.js 18 以降、pnpm。

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| コマンド          | 起動するもの                       | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000（UI） + :8000    |
| `./start.sh dev`     | 同じ構成（ホットリロード対応）             | 同じ                           |
| `./start.sh dev:api` | API のみ、開発モード（ホットリロード）   | localhost:8000                 |
| `./start.sh dev:ui`  | フロントエンドのみ、開発モード（HMR）    | localhost:3000                 |
| `./start.sh api`     | FastAPI のみ（ヘッドレス）           | localhost:8000/api             |

> 本番環境へのデプロイ（Docker、リバースプロキシ、ダウンタイムなしの更新）については、[デプロイガイド](https://docs.one.fim.ai/quickstart#production-deployment)を参照してください。

## 主な機能

#### 国境を越えた接続性
- **3つの提供形態** — スタンドアロンアシスタント、組み込み型Copilot、または中央Hub。同じエージェントコアを使用します。
- **あらゆるシステムに、1つのパターン** — API、データベース、MCPサーバーを接続できます。アクションは認証情報の注入に対応したエージェントツールとして自動登録されます。段階的開示メタツールにより、あらゆるツールタイプでのtoken使用量を80%以上削減できます。
- **データベースコネクター** — PostgreSQL、MySQL、および中国で一般的なエンタープライズデータベース（DM、KingbaseES、HighGo）に対応します。これらは多くのグローバルプラットフォームからは接続できません。スキーマのイントロスペクションとAIによるアノテーションにも対応しています。
- **構築方法は3つ** — OpenAPI仕様をインポートする、AIチャットビルダーを使用する、またはMCPサーバーに直接接続する。

#### 計画と実行
- **動的DAG計画** — LLMが実行時に目標を依存関係グラフへ分解します。ハードコードされたワークフローはありません。
- **並行実行** — 独立したステップを asyncio 経由で並列実行します。合計で最大3ラウンド（初回計画と2回の再計画）まで自動的に再計画します。
- **ReActエージェント** — 自動エラーリカバリを備えた、構造化された推論と行動のループです。
- **エージェントハーネス** — 本番環境向けの実行環境です。5層の token-budget 管理を行う ContextGuard、ツールの範囲を扱いやすく保つ段階的開示型メタツール、目標の逸脱を抑制する自己内省ループを備えています。
- **フックシステム** — LLMループの外部で実行される、決定論的な強制適用機構です。最初に提供された `ApprovalGateHook` は、チャットまたは Feishu グループ内の人間による承認カードを介して、機密性の高いツール呼び出しに承認を要求します。監査ログ、読み取り専用モードのガード、レート制限にも拡張できます（v0.9）。
- **コンテンツガードレール** — 3層の安全対策です。ツール権限フック（アクション）、認証情報／SSRF／MCP認証チェック（プロトコル）、コンテンツガードレール（入力／出力テキスト）で構成されます。デフォルトの脱獄フレーズ検出器は、LLMが呼び出される前にターンを中止し、tokenを節約しながら、チャットに明確なブロック通知を表示します。出力ガードレールは `FIM_GUARDRAILS_OUTPUT` でオプション設定できます。
- **自動ルーティング** — 自動モードでは各クエリを分類し、ReActまたはDAGにルーティングします。エージェント単位およびメッセージ単位で選択でき、デフォルトはReActです。
- **拡張思考** — OpenAI o-series、Gemini 2.5以降、Claude向けのChain-of-thoughtです。
- **プロンプトキャッシュの可観測性** — Anthropicのプロンプトキャッシュにおける `read/create` のtoken数をターンごとに取得し、チャットの `done` ペイロードに含めて表示するとともにログに記録します。これにより、運用担当者はキャッシュヒットを検証し、割引を適用しないリレーステーションを検出できます。

#### ワークフローとツール
- **ビジュアルワークフローエディター** — 15種類のノード、ドラッグ＆ドロップ対応のキャンバス（React Flow v12）、JSONとしてのインポート／エクスポート。オプションモジュールで、デフォルトでは無効です。管理者は「管理」→「設定」→「モジュール」で有効化できます。
- **スマートファイル処理** — アップロードされたファイルは、コンテキストに自動でインライン化（小さいファイルの場合）されるか、`read_uploaded_file` ツールで必要に応じて読み取れます。インテリジェントなドキュメント処理により、モデルがビジョンに対応している場合、PDF、DOCX、PPTX ファイルは埋め込み画像の抽出を含むビジョン対応処理が行われます。スマート PDF モードでは、テキスト量の多いページからテキストを抽出し、スキャンされたページを画像としてレンダリングします。
- **ユニバーサルドキュメント変換** — 組み込みの `convert_to_markdown` ツールにより、PDF／Word／Excel／PowerPoint／HTML／画像／音声／Outlook の `.msg`／EPUB／YouTube の文字起こしを、Microsoft MarkItDown 経由でクリーンな Markdown に変換できます。ビジョン対応 LLM は埋め込み画像やスキャンされたページを OCR 処理します。Claude、Gemini、Bedrock、および LiteLLM がサポートする任意のプロバイダーで動作し、プロバイダーごとのアダプターコードは必要ありません。
- **プラグイン可能なツール** — Python、Node.js、シェル実行に対応し、オプションで Docker サンドボックスを利用できます（`CODE_EXEC_BACKEND=docker`）。
- **V4A パッチ編集** — `find_replace` に加えて、エージェントは `file_ops.apply_patch` を使用し、空白のあいまいマッチングに対応した行ハンクパッチを適用できます。完全一致の部分文字列マッチングでは脆弱になりやすい複数行の編集にも対応します。
- **完全な RAG パイプライン** — Jina embedding、LanceDB、ハイブリッド検索、再ランキング、インライン `[N]` 引用に対応しています。ビジョン対応の取り込み処理では、スキャンされた PDF と Office の埋め込み画像を、ワークスペースのデフォルトのビジョン LLM 経由で OCR 処理します。
- **ツールのアーティファクト** — リッチな出力（HTML プレビュー、ファイル）をチャット内にレンダリングできます。

#### メッセージングチャネル（v0.8）
- **組織スコープのIMブリッジ** — Feishu、Lark、Slack、WeCom、メールに対応した、送信用メッセージングのための `BaseChannel` 抽象化。
- **Fernetで暗号化された認証情報** — アプリシークレットと暗号化キーを保存時に暗号化し、受信するすべてのコールバックの署名を検証。
- **インタラクティブな承認カード** — チャネルネイティブの `GateHook`（現在はFeishuに対応、次にSlack/Teamsを予定）が、機密性の高いツール呼び出しが発生した際に、グループへ「承認」／「却下」カードを投稿します。グループメンバーが判定をタップするまで、ツールはブロックされます。カスタムワークフローエンジンを使わずに、Human-in-the-loopの承認を実現できます。
- **エージェントごとに設定可能な承認ルーティング** — 3つのモード（自動／インラインのみ／チャネルのみ）と、承認者スコープのセレクター（開始者／エージェント所有者／組織内の任意のメンバー）を利用できます。判定がチャットから行われたかチャネルから行われたかにかかわらず、1つの監査経路で `approver_user_id` と `decided_at` を記録します。チャネルがリンクされていない場合、自動モードはインラインにフォールバックするため、エージェントは常に実際の承認UXを利用できます。
- **タスク完了通知** — 長時間実行されるReActまたはDAGエージェントは、処理完了時に組織のチャネルへ概要カードをプッシュできます。Settings → Agent → Notifications でエージェントごとに設定できます。
- **参照して選択できるUI** — ベンダーコンソールから生のチャネルIDをコピーする必要はありません。ポータルがIMプラットフォームのAPIを呼び出し、グループ選択画面を表示します。

#### プラットフォーム
- **マルチテナント** — JWT認証、組織分離、利用状況分析とコネクタ指標を備えた管理パネル。`WORKERS=N` によるマルチワーカー対応と、ワーカー間の中継に対応するRedis割り込みブローカー。
- **マーケットプレイス** — エージェント、APIコネクタ、MCPサーバーに加え、各モジュールが有効な場合はスキルやワークフローを公開・購読できます。ナレッジベースとデータベースコネクタは所有者専用です。
- **グローバルスキル（SOP）** — すべてのユーザー向けに読み込まれる再利用可能な運用手順。プログレッシブモードにより、トークン使用量を約80%削減できます。オプションモジュールで、デフォルトでは無効です。
- **Stripeによる請求とユーザー単位のクォータ** — Stripe Checkout + Customer PortalによるオプションのProプランへのアップグレード。クォータの適用順序は、ユーザー単位の上書き → プランティア → システムのデフォルトで、`0` は無制限を意味します。管理者向け機能フラグでパイプライン全体を制御でき、Stripeを使用しないプライベートデプロイメントでも不要な表示が発生しません。
- **評価センター** — テストデータセットの管理、LLMによる判定を用いた並列評価の実行、ケースごとの合否・レイテンシ・token結果を自動ポーリングで確認できるビューア。
- **会話の復旧** — 中断されたターンの後も合成 `tool_result` 行を保持します。クライアントは指数バックオフと「再接続中…」インジケーターを使用し、`/chat/resume` 経由で切断されたSSEストリームに自動再接続します。
- **7言語** — EN、ZH、ZH-TW、JA、KO、DE、FR。[完全自動化された翻訳](https://docs.one.fim.ai/contributing#i18n)により、単一の用語集ですべてのLLM翻訳呼び出し（JSON、MDX、README）を統一します。pre-commitフックにより、生成されたロケールファイルへの手動編集を拒否します。
- **初回起動時のセットアップウィザード**、ダーク／ライトテーマ、コマンドパレット、ストリーミングSSE、DAG可視化。

> 詳細：[アーキテクチャ](https://docs.one.fim.ai/architecture/system-overview) · [フックシステム](https://docs.one.fim.ai/architecture/hook-system) · [チャンネル](https://docs.one.fim.ai/configuration/channels/overview) · [実行モード](https://docs.one.fim.ai/concepts/execution-modes) · [FIM Oneが選ばれる理由](https://docs.one.fim.ai/why) · [競合環境](https://docs.one.fim.ai/strategy/competitive-landscape)

## アーキテクチャ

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

各コネクタとチャネルは標準化されたブリッジです。エージェントは、SAP、カスタム契約システム、Feishu グループのいずれと通信しているかを認識する必要も、気にする必要もありません。フックシステムは、承認、監査、レート制限のためのプラットフォームコードを LLM ループの外部で実行します。チャネルは、外部の IM プラットフォームに送信する通知と承認カードを扱います。詳しくは、[コネクタアーキテクチャ](https://docs.one.fim.ai/architecture/connector-architecture)、[フックシステム](https://docs.one.fim.ai/architecture/hook-system)、[チャネル](https://docs.one.fim.ai/configuration/channels/overview)をご覧ください。

## 設定

FIM One は **あらゆる OpenAI互換プロバイダー** に対応しています。

| プロバイダー           | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| ------------------ | ------------- | ------------------------------ | -------------------- |
| **OpenAI**         | `sk-...`      | *(デフォルト)*                    | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama**（ローカル） | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

最小構成の `.env`：

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> 詳細なリファレンス：[環境変数](https://docs.one.fim.ai/configuration/environment-variables)

## 技術スタック

| 層          | テクノロジー                                                        |
| ----------- | ------------------------------------------------------------------- |
| バックエンド | Python 3.11.5+、FastAPI、SQLAlchemy、Alembic、asyncio              |
| フロントエンド | Next.js 15、React 18、Tailwind CSS、shadcn/ui、React Flow v12      |
| AI / RAG    | OpenAI互換のLLM、Jina AI（埋め込み + 検索）、LanceDB                 |
| データベース | SQLite（開発） / PostgreSQL（本番）                                 |
| メッセージング | `BaseChannel` 抽象化（Feishu/Larkを提供）、Fernetで暗号化された認証情報、HMAC署名検証 |
| インフラ     | Docker、uv、pnpm、SSEストリーミング                                 |

## 開発

```bash
uv sync --all-extras          # install dependencies
pytest                         # run tests
pytest --cov=fim_one           # with coverage
ruff check src/ tests/         # lint
mypy src/                      # type check
bash scripts/setup-hooks.sh    # install git hooks (enables auto i18n)
```

## ロードマップ

バージョン履歴と今後予定されている機能については、[ロードマップ](https://docs.one.fim.ai/roadmap) をご覧ください。

## よくある質問

デプロイ、LLM プロバイダー、システム要件などに関するよくある質問については、[FAQ](https://docs.one.fim.ai/faq)をご覧ください。

## コントリビューション

コード、ドキュメント、翻訳、バグ報告、アイデアなど、あらゆる形でのコントリビューションを歓迎します。

> **パイオニアプログラム**：PRがマージされた最初の100名のコントリビューターは、恒久的な功績表示、バッジ、Issueに関する優先サポートが提供される **創設コントリビューター** として認定されます。[詳しく見る &rarr;](CONTRIBUTING.md#-pioneer-program)

**クイックリンク：**

- [**コントリビューションガイド**](CONTRIBUTING.md) — セットアップ、規約、PRの進め方
- [**開発規約**](https://docs.one.fim.ai/contributing) — 型安全性、テスト、コード品質の基準
- [**初心者向けIssue**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — 初めて取り組む方におすすめ
- [**未解決のIssue**](https://github.com/fim-ai/fim-one/issues) — バグと機能リクエスト

**セキュリティ：** 機密性の高い脆弱性については、公開Issueを作成しないでください。[GitHub Security Advisories](https://github.com/fim-ai/fim-one/security/advisories/new) を通じて非公開で報告するか、security@fim.ai までメールでご連絡ください。詳しくは [SECURITY.md](SECURITY.md) を参照してください。

## アクティビティ

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## コントリビューター

素晴らしい皆さんに感謝します（[絵文字キー](https://allcontributors.org/docs/en/emoji-key)）:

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

このプロジェクトは[all-contributors](https://allcontributors.org/)仕様に準拠しています。どのような貢献も歓迎します！

## FIMについて

FIM Oneは[FIM](https://fim.ai)によって開発されています。FIMは、FIM Labs Pte. Ltd.（シンガポール）とBeijing FIM Network Technology Co., Ltd.（北京、2013年設立）という2つの独立した企業が共有するブランドです。

## ライセンス

FIM One Source Available License。これは **OSI 承認のオープンソースライセンスではありません**。

**許可**：内部利用、変更、ライセンスを維持した配布、競合しないアプリケーションへの組み込み。

**制限**：マルチテナント SaaS、競合するエージェントプラットフォーム、ホワイトラベル化、ブランド表示の削除。

商用ライセンスに関するお問い合わせは、[GitHub](https://github.com/fim-ai/fim-one) で Issue を作成してください。

詳細な条件については、[LICENSE](LICENSE) をご覧ください。

---

<div align="center">

🌐 [ウェブサイト](https://one.fim.ai/) · 📖 [ドキュメント](https://docs.one.fim.ai) · 📋 [変更履歴](https://docs.one.fim.ai/changelog) · 🐛 [バグを報告](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

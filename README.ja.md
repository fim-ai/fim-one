<div align="center">

![FIM One バナー](./assets/banner.jpg)

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One は暗号資産やトークンを発行したことも、その発行を許可したこともありません。**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**グローバル × 中国企業向けのオールインワン エージェントプラットフォーム。**  
*すでに運用しているあらゆるシステムを、グローバル SaaS から中国向けスタックまで、1つのエージェントコアで接続します。*

🌐 [ウェブサイト](https://one.fim.ai/) · 📖 [ドキュメント](https://docs.one.fim.ai) · 📋 [変更履歴](https://docs.one.fim.ai/changelog) · 🐛 [バグを報告](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ セットアップを省略 — FIM One を Cloud でお試しください。**
> マネージド版を [cloud.one.fim.ai](https://cloud.one.fim.ai/) で提供しています — Docker、API キー、設定は不要です。サインインして、数秒でシステムの接続を始められます。_アーリーアクセス中。フィードバックをお待ちしています。_

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

## 概要

グローバル企業では、互いに連携しないシステムが乱立しています——ERP、CRM、OA、HR、財務、データベース、地域ごとの IM プラットフォームなどです。FIM One は、すでに運用しているすべてのシステムを 1 つのエージェントコアに接続する **オールインワンのエージェントプラットフォーム** です——一方にはグローバル SaaS、もう一方には中国のフルスタック（Feishu、WeCom、DingTalk、DM、Kingbase など）を備えています。1 つの頭脳。すべてのシステム。グローバル SaaS × 中国スタック。

| モード           | 内容                                                     | アクセス                  |
| -------------- | ------------------------------------------------------- | ----------------------- |
| **スタンドアロン** | 汎用 AI アシスタント——検索、コード、ナレッジベース         | ポータル                  |
| **コパイロット**    | ホストシステムの UI に組み込まれた AI                     | API（埋め込みを計画中）     |
| **ハブ**        | 接続されたすべてのシステムを横断する AI オーケストレーション | ポータル / API            |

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

docker compose up --build -d
```

http://localhost:3000 を開いてください — 初回起動時に管理者アカウントを作成します。以上です。

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### ローカル開発

前提条件: Python 3.11+、[uv](https://docs.astral.sh/uv/)、Node.js 18+、pnpm。

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| コマンド          | 起動内容                       | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000 (UI) + :8000    |
| `./start.sh dev`     | 同上、ホットリロード付き             | 同上                           |
| `./start.sh dev:api` | API のみ、開発モード (ホットリロード)   | localhost:8000                 |
| `./start.sh dev:ui`  | フロントエンドのみ、開発モード (HMR)    | localhost:3000                 |
| `./start.sh api`     | FastAPI のみ (ヘッドレス)           | localhost:8000/api             |

> 本番環境へのデプロイ (Docker、リバースプロキシ、ゼロダウンタイム更新) については、[デプロイメントガイド](https://docs.one.fim.ai/quickstart#production-deployment)を参照してください。

## 主な機能

#### 国境を越えた接続性
- **3つの提供形態** — スタンドアロンアシスタント、組み込み型Copilot、または中央Hub。同じエージェントコアを使用します。
- **あらゆるシステムに、1つのパターン** — API、データベース、MCPサーバーを接続できます。アクションは認証情報の注入に対応したエージェントツールとして自動登録されます。段階的開示メタツールにより、あらゆるツールタイプでのtoken使用量を80%以上削減できます。
- **データベースコネクター** — PostgreSQL、MySQL、および中国で一般的なエンタープライズデータベース（DM、KingbaseES、HighGo）に対応します。これらは多くのグローバルプラットフォームからは接続できません。スキーマのイントロスペクションとAIによるアノテーションにも対応しています。
- **構築方法は3つ** — OpenAPI仕様をインポートする、AIチャットビルダーを使用する、またはMCPサーバーに直接接続する。

#### 計画と実行
- **動的DAG計画** — LLMが実行時に目標を依存関係グラフへ分解します。ハードコードされたワークフローはありません。
- **並列実行** — 独立したステップをasyncioで並列実行し、合計最大3ラウンド（初回の計画と2回の再計画）まで自動的に再計画します。
- **ReActエージェント** — 自動エラー回復機能を備えた、構造化された推論と行動のループです。
- **エージェントハーネス** — 本番環境に対応した実行環境です。5層のToken予算管理を行うContextGuard、ツールの範囲を扱いやすく保つ段階的開示メタツール、目標の逸脱を抑制する自己内省ループを備えています。
- **フックシステム** — LLMループの外部で実行される、決定論的な制御機構です。最初に提供されるのは`ApprovalGateHook`で、チャットまたはFeishuグループ内の人間による承認カードを介して、機密性の高いツール呼び出しを承認ゲートの対象にします。監査ログ、読み取り専用モードのガード、レート制限（v0.9）にも拡張できます。
- **コンテンツガードレール** — 3層の安全対策です。ツール権限フック（アクション）、認証情報／SSRF／MCP認証チェック（プロトコル）、コンテンツガードレール（入力／出力テキスト）で構成されます。デフォルトの脱獄フレーズ検出器は、LLMが呼び出される前にターンを中断し、トークンを節約するとともに、チャットにブロックされたことを明確に示す通知を表示します。出力ガードレールは`FIM_GUARDRAILS_OUTPUT`で任意に有効化できます。
- **自動ルーティング** — 自動モードでは各クエリを分類し、ReActまたはDAGへルーティングします。エージェント単位およびメッセージ単位で選択でき、デフォルトはReActです。
- **拡張思考** — OpenAI o-series、Gemini 2.5+、Claude向けのChain-of-thoughtです。
- **プロンプトキャッシュの可観測性** — Anthropicのプロンプトキャッシュにおける`read/create`のToken数をターンごとに取得し、チャットの`done`ペイロードに含めて表示するとともにログに記録します。これにより、運用担当者はキャッシュヒットを検証し、割引を適用しない中継局を検出できます。

#### ワークフローとツール
- **ビジュアルワークフローエディター** — 9種類のノード、ドラッグ＆ドロップ対応のキャンバス（React Flow v12）、JSONとしてのインポート／エクスポートに対応。オプションモジュールで、デフォルトでは無効です。管理者は Admin → Settings → Modules から有効化できます。
- **スマートファイル処理** — アップロードされたファイルは、小さい場合は自動的にコンテキストへインライン化され、それ以外は `read_uploaded_file` ツールで必要に応じて読み取れます。インテリジェントなドキュメント処理により、モデルがビジョンに対応している場合、PDF、DOCX、PPTX ファイルは埋め込み画像の抽出を含むビジョン対応の処理が行われます。スマートPDFモードでは、テキストの多いページからテキストを抽出し、スキャンされたページを画像としてレンダリングします。
- **ユニバーサルドキュメント変換** — 組み込みの `convert_to_markdown` ツールは、Microsoft MarkItDown を使用して、PDF／Word／Excel／PowerPoint／HTML／画像／音声／Outlook の `.msg`／EPUB／YouTube のトランスクリプトをクリーンなMarkdownに変換します。ビジョン対応のLLMは埋め込み画像やスキャンされたページをOCR処理できます。Claude、Gemini、Bedrock、およびLiteLLMがサポートする任意のプロバイダーで利用でき、プロバイダーごとのアダプターコードは不要です。
- **プラグイン可能なツール** — Python、Node.js、シェル実行に対応し、オプションでDockerサンドボックスを利用できます（`CODE_EXEC_BACKEND=docker`）。
- **V4Aパッチ編集** — `find_replace` に加えて、エージェントは `file_ops.apply_patch` を使用して、空白のあいまいマッチングに対応した行ハンクパッチを適用できます。完全一致の部分文字列マッチングでは不安定になりやすい複数行の編集にも堅牢です。
- **完全なRAGパイプライン** — Jina embedding、LanceDB、ハイブリッド検索、リランカー、インラインの `[N]` 引用に対応。ビジョン対応の取り込み処理では、スキャンされたPDFやOfficeファイル内の埋め込み画像を、ワークスペースのデフォルトのビジョンLLMに渡してOCR処理します。
- **ツールアーティファクト** — リッチ出力（HTMLプレビュー、ファイル）をチャット内にレンダリングします。

#### メッセージングチャネル（v0.8）
- **組織スコープのIMブリッジ** — Slack、Microsoft Teams、Discord、Feishu（Lark）、WeCom、DingTalk 間の送信メッセージングに対応する `BaseChannel` 抽象化。最初の提供実装は Feishu で、Slack / Teams / WeCom / Email は今後対応予定です。
- **Fernetで暗号化された認証情報** — アプリシークレットと暗号化キーを保存時に暗号化し、受信したコールバックはすべて署名検証されます。
- **インタラクティブな承認カード** — チャネルネイティブの `GateHook`（現在は Feishu に対応、次に Slack/Teams に対応予定）が、機密性の高いツール呼び出しが発生するとグループに承認 / 却下カードを投稿します。グループメンバーが判定をタップするまで、ツールはブロックされます。カスタムワークフローエンジンを使わずに、Human-in-the-loop の承認を実現します。
- **エージェントごとに設定可能な承認ルーティング** — 3つのモード（Auto / Inline only / Channel only）と、承認者スコープセレクター（initiator / agent owner / any org member）を利用できます。判定がチャットから行われた場合でもチャネルから行われた場合でも、1つの監査パスで `approver_user_id` と `decided_at` を記録します。チャネルがリンクされていない場合、Auto モードはインラインにフォールバックするため、エージェントは常に実際の承認UXを利用できます。
- **タスク完了通知** — 長時間実行される ReAct または DAG エージェントは、処理が完了したときに組織のチャネルへ概要カードを送信できます。設定 → エージェント → 通知 でエージェントごとに設定できます。
- **閲覧して選択できるUI** — ベンダーコンソールから生のチャネルIDをコピーする必要はありません。ポータルがIMプラットフォームの API を呼び出し、グループ選択画面を表示します。

#### プラットフォーム
- **マルチテナント** — JWT 認証、組織の分離、使用状況分析とコネクターメトリクスを備えた管理パネル。`WORKERS=N` によるマルチワーカーをサポートし、Redis 割り込みブローカーを介してワーカー間でリレーできます。
- **マーケットプレイス** — エージェント、API コネクター、MCP サーバーに加え、これらのモジュールが有効な場合はスキルとワークフローも公開・購読できます。ナレッジベースとデータベースコネクターは所有者の非公開リソースとして保持されます。
- **グローバルスキル（SOP）** — すべてのユーザーに読み込まれる再利用可能な運用手順。プログレッシブモードにより、Token の使用量を約 80% 削減できます。オプションモジュールで、デフォルトでは無効です。
- **Stripe 請求とユーザーごとのクォータ** — Stripe Checkout + Customer Portal による Pro プランへのアップグレード（オプション）。クォータの適用順序は、ユーザーごとのオーバーライド → プランのティア → システムのデフォルトで、`0` は無制限を意味します。管理者向け機能フラグによってパイプライン全体を制御できます。Stripe を使用しないプライベートデプロイメントでも、余計な設定は発生しません。
- **評価センター** — テストデータセットの管理、LLM による評価判定を伴う並列評価の実行、ケースごとの合否・レイテンシー・Token 結果を自動ポーリングで表示するビューアー。
- **会話の復旧** — 中断されたターンの後も合成 `tool_result` 行を保持します。クライアントは指数バックオフと「再接続中…」インジケーターを使用して、切断された SSE ストリームに `/chat/resume` 経由で自動再接続します。
- **6 言語** — EN、ZH、JA、KO、DE、FR。[翻訳は完全に自動化](https://docs.one.fim.ai/contributing#i18n)されており、単一の用語集ですべての LLM 翻訳呼び出し（JSON、MDX、README）を制御します。プレコミットフックにより、生成された言語環境ファイルへの手動編集を拒否します。
- **初回起動セットアップウィザード**、ダーク／ライトテーマ、コマンドパレット、ストリーミング SSE、DAG の可視化。

> 詳細：[アーキテクチャ](https://docs.one.fim.ai/architecture/system-overview) · [フックシステム](https://docs.one.fim.ai/architecture/hook-system) · [チャネル](https://docs.one.fim.ai/configuration/channels/overview) · [実行モード](https://docs.one.fim.ai/concepts/execution-modes) · [FIM One が選ばれる理由](https://docs.one.fim.ai/why) · [競合状況](https://docs.one.fim.ai/strategy/competitive-landscape)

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

各コネクタとチャネルは標準化されたブリッジです。エージェントは、SAP、カスタム契約システム、Feishu グループのいずれと通信しているかを認識する必要も、気にする必要もありません。フックシステムは、承認、監査、レート制限のためのプラットフォームコードを LLM ループの外部で実行します。チャネルは、外部 IM プラットフォームに送信する通知や承認カードを伝送します。詳しくは、[Connector Architecture](https://docs.one.fim.ai/architecture/connector-architecture)、[Hook System](https://docs.one.fim.ai/architecture/hook-system)、[Channels](https://docs.one.fim.ai/configuration/channels/overview) をご覧ください。

## 設定

FIM One は**任意の OpenAI 互換プロバイダー**で動作します:

| プロバイダー       | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| ------------------ | ------------- | ------------------------------ | -------------------- |
| **OpenAI**         | `sk-...`      | *(デフォルト)*                 | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama** (ローカル) | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

最小限の `.env`:

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> 完全なリファレンス: [環境変数](https://docs.one.fim.ai/configuration/environment-variables)

## 技術スタック

| レイヤー    | テクノロジー                                                        |
| ----------- | ------------------------------------------------------------------- |
| バックエンド | Python 3.11+、FastAPI、SQLAlchemy、Alembic、asyncio                 |
| フロントエンド | Next.js 15、React 18、Tailwind CSS、shadcn/ui、React Flow v12      |
| AI / RAG    | OpenAI互換 LLM、Jina AI（埋め込み + 検索）、LanceDB                  |
| データベース | SQLite（開発） / PostgreSQL（本番）                                  |
| メッセージング | `BaseChannel` 抽象化（Feishu/Lark を提供）、Fernetで暗号化された認証情報、HMAC署名検証 |
| インフラ    | Docker、uv、pnpm、SSEストリーミング                                    |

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

バージョン履歴と計画中の機能については、完全な[ロードマップ](https://docs.one.fim.ai/roadmap)を参照してください。

## FAQ

デプロイメント、LLMプロバイダー、システム要件など、よくある質問については、[FAQ](https://docs.one.fim.ai/faq)を参照してください。

## コントリビューション

コード、ドキュメント、翻訳、バグレポート、アイデアなど、あらゆる形でのコントリビューションを歓迎します。

> **パイオニアプログラム**：PRがマージされた最初の100名のコントリビューターは、恒久的なクレジット、バッジ、優先的なIssueサポートが提供される **創設貢献者** として認定されます。[詳細を見る &rarr;](CONTRIBUTING.md#-pioneer-program)

**クイックリンク：**

- [**コントリビューションガイド**](CONTRIBUTING.md) — セットアップ、規約、PRプロセス
- [**開発規約**](https://docs.one.fim.ai/contributing) — 型安全性、テスト、コード品質の基準
- [**初心者向けIssue**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — 初めての方におすすめ
- [**オープンIssue**](https://github.com/fim-ai/fim-one/issues) — バグと機能リクエスト

**セキュリティ：** 機密性の高い脆弱性について、公開Issueを作成しないでください。[GitHub Security Advisories](https://github.com/fim-ai/fim-one/security/advisories/new) から非公開で報告するか、security@fim.ai までメールでご連絡ください。詳しくは [SECURITY.md](SECURITY.md) をご覧ください。

## アクティビティ

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## 貢献者

素晴らしい皆さん、ありがとうございます（[絵文字キー](https://allcontributors.org/docs/en/emoji-key)）：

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

このプロジェクトは [all-contributors](https://allcontributors.org/) 仕様に準拠しています。あらゆる種類の貢献を歓迎します！

## FIMについて

FIM Oneは[FIM](https://fim.ai)によって開発されています。FIMは、FIM Labs Pte. Ltd.（シンガポール）とBeijing FIM Network Technology Co., Ltd.（北京、2013年設立）という2つの独立した企業が共有するブランドです。

## ライセンス

FIM One Source Available License。これは**OSI認定のオープンソースライセンスではありません**。

**許可される用途**: 内部使用、修正、ライセンスを保持した配布、競合しないアプリケーションへの組み込み。

**制限される用途**: マルチテナント SaaS、競合するエージェントプラットフォーム、ホワイトラベル、ブランディングの削除。

商用ライセンスのお問い合わせは、[GitHub](https://github.com/fim-ai/fim-one) でイシューを開いてください。

詳細は [LICENSE](LICENSE) をご覧ください。

---

<div align="center">

🌐 [ウェブサイト](https://one.fim.ai/) · 📖 [ドキュメント](https://docs.one.fim.ai) · 📋 [変更履歴](https://docs.one.fim.ai/changelog) · 🐛 [バグ報告](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

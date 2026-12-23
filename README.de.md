<div align="center">

![FIM One-Banner](./assets/banner.jpg)

![Python 3.11.5+](https://img.shields.io/badge/python-3.11.5%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![Lizenz](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Auf X folgen](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One hat keine Kryptowährung oder Token herausgegeben oder autorisiert.**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**All-in-one-Agent-Plattform für globale Unternehmen und Unternehmen in China.**
*Verbinde jedes System, das du bereits nutzt — von globalen SaaS-Lösungen bis zum China-Stack — über einen einzigen Agent-Kern.*

🌐 [Website](https://one.fim.ai/) · 📖 [Dokumentation](https://docs.one.fim.ai) · 📋 [Änderungsprotokoll](https://docs.one.fim.ai/changelog) · 🐛 [Fehler melden](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ Überspringe die Einrichtung — teste FIM One in der Cloud.**
> Eine verwaltete Version ist unter [cloud.one.fim.ai](https://cloud.one.fim.ai/) verfügbar — kein Docker, keine API-Schlüssel, keine Konfiguration. Melde dich an und beginne in wenigen Sekunden, deine Systeme zu verbinden. _Früher Zugang, Feedback willkommen._

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

## Übersicht

Globale Unternehmen betreiben eine Vielzahl von Systemen, die nicht miteinander kommunizieren — ERP, CRM, OA, HR, Finanzen, Datenbanken und IM-Plattformen in verschiedenen Regionen. FIM One ist die **All-in-One-Agentenplattform**, die jedes bereits eingesetzte System mit einem zentralen Agentenkern verbindet — globale SaaS auf der einen Seite, der vollständige China-Stack (Feishu, WeCom, DingTalk, DM, Kingbase usw.) auf der anderen. Ein Gehirn. Jedes System. Globales SaaS × China-Stack.

| Modus          | Beschreibung                                             | Zugriff                 |
| -------------- | -------------------------------------------------------- | ----------------------- |
| **Eigenständig** | KI-Assistent für allgemeine Zwecke — Suche, Code, Wissensdatenbank | Portal                  |
| **Copilot**    | KI, die in die Benutzeroberfläche eines Hostsystems eingebettet ist | Embed-Skript / API      |
| **Hub**        | Zentrale KI-Orchestrierung über alle verbundenen Systeme | Portal / API            |

```mermaid
graph LR
    ERP <--> Hub["🧠 FIM One Agent Core"]
    Database <--> Hub
    Lark <--> Hub
    Hub <--> CRM
    Hub <--> OA
    Hub <--> API[Custom API]
```

### Screenshots

**Dashboard** — Statistiken, Aktivitätstrends, Token-Nutzung und schneller Zugriff auf Agenten und Gespräche.

![Dashboard](./assets/screenshot-dashboard.png)

**Agent Chat** — ReAct-Reasoning mit mehrstufigen Tool-Aufrufen gegen eine verbundene Datenbank.

![Agent Chat](./assets/screenshot-agent-chat.png)

**DAG Planner** — LLM-generierter Ausführungsplan mit parallelen Schritten und Live-Statusverfolgung.

![DAG Planner](./assets/screenshot-dag-planner.png)

### Demo

**Agenten verwenden**

![Using Agents](https://github.com/user-attachments/assets/b03d7750-eae6-4b16-9242-4c500d53d6cf)

**Planer-Modus verwenden**

![Using Planner Mode](https://github.com/user-attachments/assets/2b630496-2e62-4e14-bbdf-b8c707258390)

## Schnelleinstieg

### Docker (empfohlen)

```bash
git clone https://github.com/fim-ai/fim-one.git
cd fim-one

cp example.env .env
# Edit .env: set LLM_API_KEY (and optionally LLM_BASE_URL, LLM_MODEL)
echo "FIM_SETUP_TOKEN=$(openssl rand -hex 16)" >> .env   # asked for when you create the admin account

docker compose up --build -d
```

Öffne http://localhost:3000 — beim ersten Start erstellst du ein Administratorkonto mit dem Einrichtungstoken (`grep FIM_SETUP_TOKEN .env`).

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### Lokale Entwicklung

Voraussetzungen: Python 3.11.5+, [uv](https://docs.astral.sh/uv/), Node.js 18+, pnpm.

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| Befehl              | Was gestartet wird                 | URL                            |
| ------------------- | ---------------------------------- | ------------------------------ |
| `./start.sh`        | Next.js + FastAPI                  | localhost:3000 (UI) + :8000   |
| `./start.sh dev`    | Dasselbe mit Hot-Reload            | Dasselbe                       |
| `./start.sh dev:api` | Nur API, Entwicklungsmodus (Hot-Reload) | localhost:8000             |
| `./start.sh dev:ui`  | Nur Frontend, Entwicklungsmodus (HMR)   | localhost:3000             |
| `./start.sh api`    | Nur FastAPI (headless)             | localhost:8000/api             |

> Informationen zur Bereitstellung in der Produktion (Docker, Reverse Proxy, Updates ohne Ausfallzeit) findest du im [Bereitstellungsleitfaden](https://docs.one.fim.ai/quickstart#production-deployment).

## Hauptfunktionen

#### Grenzüberschreitende Konnektivität
- **Drei Bereitstellungsmodi** — Eigenständiger Assistent, eingebetteter Copilot oder zentraler Hub – derselbe Agentenkern.
- **Jedes System, ein Muster** — APIs, Datenbanken und MCP-Server verbinden. Aktionen werden automatisch als Agent-Tools registriert, einschließlich Authentifizierungsübergabe. Meta-Tools zur progressiven Offenlegung reduzieren den Token-Verbrauch über alle Tool-Typen hinweg um mehr als 80 %.
- **Datenbank-Connectoren** — PostgreSQL, MySQL und in China verbreitete Unternehmensdatenbanken (DM, KingbaseES, HighGo), die von den meisten globalen Plattformen nicht erreicht werden können. Schema-Introspektion und KI-gestützte Annotation.
- **Drei Wege zum Erstellen** — OpenAPI-Spezifikation importieren, Builder per KI-Chat verwenden oder MCP-Server direkt verbinden.

#### Planung und Ausführung
- **Dynamische DAG-Planung** — Der LLM zerlegt Ziele zur Laufzeit in Abhängigkeitsgraphen. Keine fest codierten Workflows.
- **Parallele Ausführung** — Unabhängige Schritte werden über `asyncio` parallel ausgeführt; automatische Neuplanung in insgesamt bis zu 3 Runden (der erste Plan plus 2 Neuplanungen).
- **ReAct-Agent** — Strukturierte Schleife aus Schlussfolgern und Handeln mit automatischer Fehlerbehebung.
- **Agent-Harness** — Produktionsreife Ausführungsumgebung: ContextGuard für die Verwaltung des Token-Budgets auf 5 Ebenen, Meta-Tools mit schrittweiser Offenlegung, um die Tool-Oberfläche überschaubar zu halten, sowie Selbstreflexionsschleifen zur Vermeidung einer Zielabweichung.
- **Hook-System** — Deterministische Durchsetzung, die außerhalb der LLM-Schleife ausgeführt wird. Als Erstes veröffentlicht: `ApprovalGateHook` stellt sensible Tool-Aufrufe hinter eine menschliche Genehmigungskarte im Chat oder in einer Feishu-Gruppe zurück. Erweiterbar um Audit-Logging, Schutzmechanismen für den Nur-Lese-Modus und Ratenbegrenzungen (v0.9).
- **Inhaltliche Schutzmechanismen** — Sicherheit auf drei Ebenen: Tool-Berechtigungs-Hooks (Aktionen), Prüfungen von Anmeldedaten / SSRF / MCP-Authentifizierung (Protokolle) und inhaltliche Schutzmechanismen (Ein-/Ausgabetext). Der standardmäßige Erkenner für Jailbreak-Phrasen bricht die Verarbeitung ab, bevor der LLM aufgerufen wird, spart Token und zeigt im Chat eine klare Meldung über die Blockierung an. Schutzmechanismen für Ausgaben können über `FIM_GUARDRAILS_OUTPUT` optional aktiviert werden.
- **Automatisches Routing** — Der automatische Modus klassifiziert jede Anfrage und leitet sie an ReAct oder DAG weiter. Pro Agent und pro Nachricht auswählbar; standardmäßig wird ReAct verwendet.
- **Erweitertes Denken** — Chain-of-Thought für OpenAI o-series, Gemini 2.5+ und Claude.
- **Beobachtbarkeit des Prompt-Caches** — Die `read/create`-Tokenanzahlen des Anthropic-Prompt-Caches werden pro Verarbeitung erfasst, im `done`-Payload des Chats bereitgestellt und protokolliert, damit Betreiber Cache-Treffer überprüfen und Relay-Stationen erkennen können, die den Rabatt nicht berücksichtigen.

#### Workflow & Tools
- **Visueller Workflow-Editor** — 15 Knotentypen, Drag-and-drop-Canvas (React Flow v12), Import und Export als JSON. Optionales Modul, standardmäßig deaktiviert; ein Administrator kann es unter Administration → Einstellungen → Module aktivieren.
- **Intelligente Dateiverarbeitung** — Hochgeladene Dateien werden automatisch in den Kontext eingebettet (bei kleinen Dateien) oder können bei Bedarf über das Tool `read_uploaded_file` gelesen werden. Intelligente Dokumentverarbeitung: PDFs, DOCX- und PPTX-Dateien werden visionssensitiv verarbeitet, einschließlich der Extraktion eingebetteter Bilder, sofern das Modell Vision unterstützt. Der intelligente PDF-Modus extrahiert Text aus textreichen Seiten und rendert gescannte Seiten als Bilder.
- **Universelle Dokumentkonvertierung** — Das integrierte Tool `convert_to_markdown` wandelt PDF-, Word-, Excel-, PowerPoint- und HTML-Dateien sowie Bilder, Audiodateien, Outlook-`.msg`-Dateien, EPUBs und YouTube-Transkripte mithilfe von Microsoft MarkItDown in sauberes Markdown um. Vision-fähige LLMs führen OCR für eingebettete Bilder und gescannte Seiten durch — funktioniert mit Claude, Gemini, Bedrock und jedem von LiteLLM unterstützten Anbieter, ohne anbieterspezifischen Adapter-Code.
- **Erweiterbare Tools** — Python, Node.js und Shell-Ausführung mit optionaler Docker-Sandbox (`CODE_EXEC_BACKEND=docker`).
- **V4A-Patch-Bearbeitung** — Über `find_replace` hinaus können Agents über `file_ops.apply_patch` zeilenbasierte Patches mit unscharfer Leerzeichenübereinstimmung anwenden — robust bei mehrzeiligen Änderungen, bei denen eine Übereinstimmung mit einer exakten Teilzeichenkette fehleranfällig wäre.
- **Vollständige RAG-Pipeline** — Jina-Einbettung + LanceDB + hybride Suche + Reranker + Inline-Zitate im Format `[N]`. Die visionsensitive Verarbeitung leitet gescannte PDFs und eingebettete Bilder aus Office-Dateien zur OCR an das standardmäßige Vision-LLM des Workspaces weiter.
- **Tool-Artefakte** — Umfangreiche Ausgaben (HTML-Vorschauen, Dateien) werden direkt im Chat dargestellt.

#### Messaging-Kanäle (v0.8)
- **Organisationsweiter IM-Bridge** — Abstraktion `BaseChannel` für ausgehende Nachrichten mit Implementierungen für Feishu, Lark, Slack, WeCom und E-Mail.
- **Mit Fernet verschlüsselte Zugangsdaten** — App-Secrets und Verschlüsselungsschlüssel werden im Ruhezustand verschlüsselt; jede eingehende Callback-Signatur wird verifiziert.
- **Interaktive Genehmigungskarten** — Der kanaleigene `GateHook` (heute Feishu, als Nächstes Slack/Teams) veröffentlicht eine Karte mit „Genehmigen“ / „Ablehnen“ in Ihrer Gruppe, sobald ein sensibler Tool-Aufruf ausgelöst wird; das Tool bleibt blockiert, bis ein Gruppenmitglied eine Entscheidung trifft. Genehmigungen mit Human-in-the-loop – ganz ohne eigene Workflow-Engine.
- **Konfigurierbare Genehmigungsweiterleitung pro Agent** — Drei Modi („Automatisch“ / „Nur inline“ / „Nur Kanal“) mit einer Auswahl des Genehmigerbereichs (Initiator / Eigentümer des Agents / jedes Organisationsmitglied). Ein einheitlicher Auditpfad versieht die Entscheidung unabhängig davon, ob sie aus dem Chat oder über den Kanal stammt, mit `approver_user_id` und `decided_at`. Im automatischen Modus wird auf Inline zurückgefallen, wenn kein Kanal verknüpft ist, sodass Agents immer eine echte Genehmigungsoberfläche erhalten.
- **Benachrichtigungen zum Abschluss von Aufgaben** — Lang laufende ReAct- oder DAG-Agents können nach Abschluss der Arbeit eine Zusammenfassungskarte in den Kanal der Organisation senden. Pro Agent konfigurierbar unter Einstellungen → Agent → Benachrichtigungen.
- **UI zum Durchsuchen und Auswählen** — Keine manuelle Übernahme roher Kanal-IDs aus der Anbieter-Konsole; das Portal ruft die API der IM-Plattform auf und zeigt eine Gruppenauswahl an.

#### Plattform
- **Mandantenfähigkeit** — JWT-Authentifizierung, Organisationsisolierung, Admin-Panel mit Nutzungsanalysen und Connector-Metriken. Unterstützung mehrerer Worker über `WORKERS=N` mit einem Redis-Interrupt-Broker zur Weiterleitung zwischen Workern.
- **Marketplace** — Veröffentlichen und Abonnieren von Agents, API-Connectors und MCP-Servern sowie Skills und Workflows, wenn diese Module aktiviert sind. Wissensdatenbanken und Datenbank-Connectors bleiben für ihre Eigentümer privat.
- **Globale Skills (SOPs)** — Wiederverwendbare Betriebsabläufe, die für jeden Benutzer geladen werden; der progressive Modus reduziert die Anzahl der Token um etwa 80 %. Optionales Modul, standardmäßig deaktiviert.
- **Stripe-Abrechnung und Kontingente pro Benutzer** — Optionales Upgrade auf den Pro-Tarif über Stripe Checkout und Customer Portal. Kontingentkette (benutzerspezifische Überschreibung → Tarifstufe → Systemstandard) mit `0` für unbegrenzt. Ein Admin-Feature-Flag steuert die gesamte Pipeline; private Bereitstellungen ohne Stripe bleiben schlank.
- **Evaluierungszentrum** — Verwaltung von Testdatensätzen, parallele Evaluierungsläufe mit von LLM bewerteten Beurteilungen sowie eine Ergebnisansicht pro Fall für bestanden/nicht bestanden, Latenz und Token mit automatischer Abfrage.
- **Wiederherstellung von Konversationen** — Synthetische `tool_result`-Zeilen werden nach unterbrochenen Durchläufen persistiert; Clients verbinden getrennte SSE-Streams über `/chat/resume` automatisch mit exponentiellem Backoff und einem Hinweis „Wird erneut verbunden …“.
- **7 Sprachen** — EN, ZH, ZH-TW, JA, KO, DE, FR. Die Übersetzungen sind [vollständig automatisiert](https://docs.one.fim.ai/contributing#i18n) — ein einziges Glossar steuert jeden LLM-Übersetzungsaufruf (JSON, MDX, README), und ein Pre-Commit-Hook lehnt manuelle Änderungen an generierten Sprachdateien ab.
- **Einrichtungsassistent beim ersten Start**, Hell-/Dunkelmodus, Befehlspalette, SSE-Streaming und DAG-Visualisierung.

> Mehr Details: [Architektur](https://docs.one.fim.ai/architecture/system-overview) · [Hook-System](https://docs.one.fim.ai/architecture/hook-system) · [Channels](https://docs.one.fim.ai/configuration/channels/overview) · [Ausführungsmodi](https://docs.one.fim.ai/concepts/execution-modes) · [Warum FIM One](https://docs.one.fim.ai/why) · [Wettbewerbslandschaft](https://docs.one.fim.ai/strategy/competitive-landscape)

## Architektur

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

Jeder Connector und jeder Kanal ist eine standardisierte Brücke – der Agent weiß nicht und muss auch nicht wissen, ob er mit SAP, einem benutzerdefinierten Vertragssystem oder einer Feishu-Gruppe kommuniziert. Das Hook-System führt Plattformcode außerhalb der LLM-Schleife für Genehmigungen, Auditing und Ratenbegrenzungen aus; Kanäle übertragen ausgehende Benachrichtigungen und Genehmigungskarten an externe IM-Plattformen. Weitere Informationen finden Sie unter [Connector-Architektur](https://docs.one.fim.ai/architecture/connector-architecture), [Hook-System](https://docs.one.fim.ai/architecture/hook-system) und [Kanäle](https://docs.one.fim.ai/configuration/channels/overview).

## Konfiguration

FIM One funktioniert mit **jedem OpenAI-kompatiblen Anbieter**:

| Anbieter           | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| ------------------ | ------------- | ------------------------------ | -------------------- |
| **OpenAI**         | `sk-...`      | *(Standard)*                   | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama** (lokal) | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

Minimale `.env`:

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> Vollständige Referenz: [Umgebungsvariablen](https://docs.one.fim.ai/configuration/environment-variables)

## Technologie-Stack

| Ebene       | Technologie                                                          |
| ----------- | ------------------------------------------------------------------- |
| Backend     | Python 3.11.5+, FastAPI, SQLAlchemy, Alembic, asyncio               |
| Frontend    | Next.js 15, React 18, Tailwind CSS, shadcn/ui, React Flow v12      |
| AI / RAG    | OpenAI-kompatible LLMs, Jina AI (Einbettung + Suche), LanceDB          |
| Datenbank   | SQLite (Entwicklung) / PostgreSQL (Produktion)                                    |
| Nachrichten | `BaseChannel`-Abstraktion (Feishu/Lark enthalten), mit Fernet verschlüsselte Zugangsdaten, HMAC-Signaturüberprüfung |
| Infrastruktur | Docker, uv, pnpm, SSE-Streaming                                    |

## Entwicklung

```bash
uv sync --all-extras          # install dependencies
pytest                         # run tests
pytest --cov=fim_one           # with coverage
ruff check src/ tests/         # lint
mypy src/                      # type check
bash scripts/setup-hooks.sh    # install git hooks (enables auto i18n)
```

## Roadmap

Die vollständige [Roadmap](https://docs.one.fim.ai/roadmap) enthält die Versionshistorie und geplante Funktionen.

## FAQ

Häufige Fragen zu Bereitstellung, LLM-Anbietern, Systemanforderungen und mehr – siehe die [FAQ](https://docs.one.fim.ai/faq).

## Mitwirken

Wir freuen uns über Beiträge aller Art — Code, Dokumentation, Übersetzungen, Fehlerberichte und Ideen.

> **Pioneer Program**: Die ersten 100 Mitwirkenden, deren PR zusammengeführt wird, werden als **Gründungsmitwirkende** mit dauerhafter Anerkennung, einem Badge und bevorzugtem Issue-Support ausgezeichnet. [Mehr erfahren &rarr;](CONTRIBUTING.md#-pioneer-program)

**Schnellzugriffe:**

- [**Leitfaden zum Mitwirken**](CONTRIBUTING.md) — Einrichtung, Konventionen und PR-Prozess
- [**Entwicklungskonventionen**](https://docs.one.fim.ai/contributing) — Typsicherheit, Tests und Standards für Codequalität
- [**Gute Einstiegs-Issues**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — für Neueinsteiger zusammengestellt
- [**Offene Issues**](https://github.com/fim-ai/fim-one/issues) — Fehler und Funktionsanfragen

**Sicherheit:** Erstelle für eine sensible Sicherheitslücke kein öffentliches Issue. Melde sie privat über [GitHub Security Advisories](https://github.com/fim-ai/fim-one/security/advisories/new) oder per E-Mail an security@fim.ai. Siehe [SECURITY.md](SECURITY.md).

## Aktivität

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## Mitwirkende

Vielen Dank an diese wunderbaren Menschen ([Emoji-Übersicht](https://allcontributors.org/docs/en/emoji-key)):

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

Dieses Projekt folgt der [all-contributors](https://allcontributors.org/)-Spezifikation. Beiträge jeder Art sind willkommen!

## Über FIM

FIM One wird von [FIM](https://fim.ai) entwickelt. FIM ist eine gemeinsame Marke zweier unabhängiger Unternehmen: FIM Labs Pte. Ltd. (Singapur) und Beijing FIM Network Technology Co., Ltd. (Peking, gegründet 2013).

## Lizenz

FIM One Source-Available-Lizenz. Dies ist **keine** von der OSI anerkannte Open-Source-Lizenz.

**Erlaubt**: interne Nutzung, Änderungen, Weitergabe bei unveränderter Lizenz, Einbettung in nicht konkurrierende Anwendungen.

**Eingeschränkt**: mandantenfähige SaaS-Angebote, konkurrierende Agent-Plattformen, White-Labeling, Entfernung der Markenkennzeichnung.

Für Anfragen zur kommerziellen Lizenzierung eröffnen Sie bitte ein Issue auf [GitHub](https://github.com/fim-ai/fim-one).

Die vollständigen Bedingungen finden Sie unter [LICENSE](LICENSE).

---

<div align="center">

🌐 [Website](https://one.fim.ai/) · 📖 [Dokumentation](https://docs.one.fim.ai) · 📋 [Änderungsprotokoll](https://docs.one.fim.ai/changelog) · 🐛 [Fehler melden](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

<div align="center">

![FIM One Banner](./assets/banner.jpg)

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One hat weder Kryptowährungen noch Token ausgegeben oder deren Ausgabe autorisiert.**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**All-in-One-Agent-Plattform für globale Unternehmen und Unternehmen in China.**
*Verbinden Sie jedes bereits eingesetzte System — von globaler SaaS bis zum China-Stack — über einen einzigen Agent-Kern.*

🌐 [Website](https://one.fim.ai/) · 📖 [Dokumentation](https://docs.one.fim.ai) · 📋 [Änderungsprotokoll](https://docs.one.fim.ai/changelog) · 🐛 [Fehler melden](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ Überspringen Sie die Einrichtung — testen Sie FIM One in der Cloud.**
> Eine verwaltete Version ist unter [cloud.one.fim.ai](https://cloud.one.fim.ai/) verfügbar — kein Docker, keine API-Schlüssel, keine Konfiguration. Melden Sie sich an und beginnen Sie innerhalb weniger Sekunden, Ihre Systeme zu verbinden. _Früher Zugriff, Feedback willkommen._

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

## Übersicht

Globale Unternehmen betreiben eine Vielzahl von Systemen, die nicht miteinander kommunizieren — ERP, CRM, OA, HR, Finanzen, Datenbanken und IM-Plattformen in verschiedenen Regionen. FIM One ist die **All-in-One-Agent-Plattform**, die jedes bereits eingesetzte System mit einem zentralen Agent-Kern verbindet — globale SaaS-Lösungen auf der einen Seite, der gesamte chinesische Stack (Feishu, WeCom, DingTalk, DM, Kingbase usw.) auf der anderen. Ein Gehirn. Jedes System. Global SaaS × China Stack.

| Modus          | Beschreibung                                             | Zugriff                |
| -------------- | -------------------------------------------------------- | ---------------------- |
| **Standalone** | Universeller KI-Assistent — Suche, Code, Wissensdatenbank | Portal                 |
| **Copilot**    | KI, eingebettet in die Benutzeroberfläche eines Hostsystems | API (Einbettung geplant) |
| **Hub**        | Zentrale KI-Orchestrierung über alle verbundenen Systeme | Portal / API           |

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

docker compose up --build -d
```

Öffnen Sie http://localhost:3000 — beim ersten Start erstellen Sie ein Admin-Konto. Das war's.

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### Lokale Entwicklung

Voraussetzungen: Python 3.11+, [uv](https://docs.astral.sh/uv/), Node.js 18+, pnpm.

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| Befehl          | Was wird gestartet                       | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000 (UI) + :8000    |
| `./start.sh dev`     | Dasselbe, mit Hot Reload             | Dasselbe                           |
| `./start.sh dev:api` | Nur API, Entwicklungsmodus (Hot Reload)   | localhost:8000                 |
| `./start.sh dev:ui`  | Nur Frontend, Entwicklungsmodus (HMR)    | localhost:3000                 |
| `./start.sh api`     | FastAPI nur (headless)           | localhost:8000/api             |

> Für die Produktionsbereitstellung (Docker, Reverse Proxy, unterbrechungsfreie Updates) siehe das [Deployment-Handbuch](https://docs.one.fim.ai/quickstart#production-deployment).

## Hauptfunktionen

#### Grenzüberschreitende Konnektivität
- **Drei Bereitstellungsmodi** — Eigenständiger Assistent, eingebetteter Copilot oder zentraler Hub – derselbe Agentenkern.
- **Jedes System, ein Muster** — APIs, Datenbanken und MCP-Server verbinden. Aktionen werden automatisch als Agent-Tools registriert, einschließlich Authentifizierungsübergabe. Meta-Tools zur progressiven Offenlegung reduzieren den Token-Verbrauch über alle Tool-Typen hinweg um mehr als 80 %.
- **Datenbank-Connectoren** — PostgreSQL, MySQL und in China verbreitete Unternehmensdatenbanken (DM, KingbaseES, HighGo), die von den meisten globalen Plattformen nicht erreicht werden können. Schema-Introspektion und KI-gestützte Annotation.
- **Drei Wege zum Erstellen** — OpenAPI-Spezifikation importieren, Builder per KI-Chat verwenden oder MCP-Server direkt verbinden.

#### Planung und Ausführung
- **Dynamische DAG-Planung** — LLM zerlegt Ziele zur Laufzeit in Abhängigkeitsgraphen. Keine fest codierten Workflows.
- **Parallele Ausführung** — Unabhängige Schritte werden über asyncio parallel ausgeführt; automatische Neuplanung in insgesamt bis zu 3 Runden (der erste Plan plus 2 Neuplanungen).
- **ReAct-Agent** — Strukturierte Schleife aus Schlussfolgern und Handeln mit automatischer Fehlerbehebung.
- **Agent-Harness** — Produktionsreife Ausführungsumgebung: ContextGuard für die Verwaltung des Token-Budgets auf 5 Ebenen, Meta-Tools mit progressiver Offenlegung, um die Tool-Oberfläche überschaubar zu halten, sowie Selbstreflexionsschleifen zur Vermeidung einer Zielabweichung.
- **Hook-System** — Deterministische Durchsetzung, die außerhalb der LLM-Schleife ausgeführt wird. Zuerst ausgeliefert: `ApprovalGateHook` schaltet sensible Tool-Aufrufe hinter einer menschlichen Freigabekarte im Chat oder in einer Feishu-Gruppe. Erweiterbar für Audit-Protokollierung, Schutzmechanismen im Nur-Lese-Modus und Ratenbegrenzungen (v0.9).
- **Inhaltliche Schutzmechanismen** — Sicherheit auf drei Ebenen: Tool-Berechtigungs-Hooks (Aktionen), Prüfungen von Anmeldedaten, SSRF und MCP-Authentifizierung (Protokolle) sowie inhaltliche Schutzmechanismen (Eingabe-/Ausgabetext). Der standardmäßige Detektor für Jailbreak-Phrasen bricht den Durchlauf ab, bevor LLM aufgerufen wird, spart Token und zeigt eine klare Blockierungsmeldung im Chat an. Schutzmechanismen für Ausgaben können über `FIM_GUARDRAILS_OUTPUT` optional aktiviert werden.
- **Automatisches Routing** — Der Automatikmodus klassifiziert jede Anfrage und leitet sie an ReAct oder DAG weiter. Pro Agent und pro Nachricht auswählbar; standardmäßig wird ReAct verwendet.
- **Erweitertes Denken** — Chain-of-Thought für OpenAI-o-Serien, Gemini 2.5+ und Claude.
- **Beobachtbarkeit des Prompt-Caches** — Die Tokenanzahlen für `read/create` im Anthropic Prompt-Cache werden pro Durchlauf erfasst, im `done`-Payload des Chats bereitgestellt und protokolliert, sodass Betreiber Cache-Treffer überprüfen und Relay-Stationen erkennen können, die den Rabatt nicht berücksichtigen.

#### Workflow und Tools
- **Visueller Workflow-Editor** — 9 Knotentypen, Drag-and-drop-Arbeitsfläche (React Flow v12), Import und Export als JSON. Optionales Modul, standardmäßig deaktiviert; ein Administrator kann es unter „Admin → Einstellungen → Module“ aktivieren.
- **Intelligente Dateiverarbeitung** — Hochgeladene Dateien werden automatisch in den Kontext eingebettet (kleine Dateien) oder können bei Bedarf über das Tool `read_uploaded_file` gelesen werden. Intelligente Dokumentverarbeitung: PDF-, DOCX- und PPTX-Dateien werden visionsfähig verarbeitet, einschließlich der Extraktion eingebetteter Bilder, wenn das Modell Vision unterstützt. Der intelligente PDF-Modus extrahiert Text von textreichen Seiten und rendert gescannte Seiten als Bilder.
- **Universelle Dokumentkonvertierung** — Das integrierte Tool `convert_to_markdown` wandelt PDF-, Word-, Excel-, PowerPoint- und HTML-Dateien sowie Bilder, Audiodateien, Outlook-`.msg`-Dateien, EPUBs und YouTube-Transkripte mithilfe von Microsoft MarkItDown in sauberes Markdown um. Vision-fähige LLMs führen OCR für eingebettete Bilder und gescannte Seiten durch — funktioniert mit Claude, Gemini, Bedrock und jedem von LiteLLM unterstützten Anbieter, ohne anbieterspezifischen Adapter-Code.
- **Erweiterbare Tools** — Python, Node.js und Shell-Ausführung mit optionaler Docker-Sandbox (`CODE_EXEC_BACKEND=docker`).
- **V4A-Patchbearbeitung** — Über `find_replace` hinaus können Agenten über `file_ops.apply_patch` Zeilenabschnitts-Patches mit unscharfer Leerzeichenübereinstimmung anwenden — robust bei mehrzeiligen Änderungen, bei denen eine exakte Teilzeichenfolgenübereinstimmung fehleranfällig wäre.
- **Vollständige RAG-Pipeline** — Jina-Einbettung + LanceDB + hybride Suche + Reranker + Inline-Zitate mit `[N]`. Die visionsfähige Aufnahme leitet gescannte PDFs und eingebettete Bilder aus Office-Dokumenten zur OCR an das standardmäßige Vision-LLM des Arbeitsbereichs weiter.
- **Tool-Artefakte** — Umfangreiche Ausgaben (HTML-Vorschauen, Dateien) werden direkt im Chat dargestellt.

#### Messaging-Kanäle (v0.8)
- **Organisationsbezogene IM-Brücke** — Abstraktion `BaseChannel` für ausgehende Nachrichten über Slack, Microsoft Teams, Discord, Feishu (Lark), WeCom und DingTalk. Die erste ausgelieferte Implementierung ist Feishu; Slack / Teams / WeCom / Email sind geplant.
- **Mit Fernet verschlüsselte Zugangsdaten** — App-Secrets und Verschlüsselungsschlüssel werden im Ruhezustand verschlüsselt; jede eingehende Callback-Signatur wird verifiziert.
- **Interaktive Genehmigungskarten** — Der kanalspezifische `GateHook` (heute Feishu, als Nächstes Slack/Teams) veröffentlicht eine Karte mit den Optionen „Genehmigen“ / „Ablehnen“ in Ihrer Gruppe, sobald ein sensibler Werkzeugaufruf ausgelöst wird; das Werkzeug wird blockiert, bis ein Gruppenmitglied eine Entscheidung trifft. Genehmigungen durch Menschen ohne eine benutzerdefinierte Workflow-Engine.
- **Konfigurierbare Genehmigungsweiterleitung pro Agent** — Drei Modi (Automatisch / Nur Inline / Nur Kanal) mit einer Auswahl für den Genehmigungsbereich (Initiator / Agentbesitzer / jedes Organisationsmitglied). Ein einheitlicher Prüfpfad erfasst `approver_user_id` und `decided_at`, unabhängig davon, ob die Entscheidung aus dem Chat oder über den Kanal kam. Im automatischen Modus wird auf Inline zurückgefallen, wenn kein Kanal verknüpft ist, sodass Agents immer eine echte Genehmigungsoberfläche erhalten.
- **Benachrichtigungen bei Aufgabenabschluss** — Agents auf Basis von ReAct oder DAG können nach Abschluss einer Aufgabe eine Zusammenfassungskarte an den Kanal der Organisation senden. Pro Agent konfigurierbar unter Einstellungen → Agent → Benachrichtigungen.
- **Oberfläche zum Durchsuchen und Auswählen** — Das Kopieren roher Kanal-IDs aus der Herstellerkonsole ist nicht erforderlich; das Portal ruft die API der IM-Plattform auf und zeigt eine Gruppenauswahl an.

#### Plattform
- **Mandantenfähigkeit** — JWT-Authentifizierung, Isolierung von Organisationen sowie ein Admin-Panel mit Nutzungsanalysen und Connector-Metriken. Unterstützung mehrerer Worker über `WORKERS=N` mit einem Redis-Interrupt-Broker zur Weiterleitung zwischen Workern.
- **Marketplace** — Agenten, API-Connectoren und MCP-Server sowie Skills und Workflows veröffentlichen und abonnieren, sofern diese Module aktiviert sind. Wissensdatenbanken und Datenbank-Connectoren bleiben für ihre Besitzer privat.
- **Globale Skills (SOPs)** — Wiederverwendbare Betriebsverfahren, die für jeden Benutzer geladen werden; der progressive Modus reduziert die Anzahl der Token um etwa 80 %. Optionales Modul, standardmäßig deaktiviert.
- **Stripe-Abrechnung und Benutzerkontingente** — Optionales Upgrade auf den Pro-Tarif über Stripe Checkout und Customer Portal. Kontingentkette (benutzerdefinierte Überschreibung → Tarifstufe → Systemstandard) mit `0` für unbegrenzt. Ein Admin-Feature-Flag steuert die gesamte Pipeline; private Deployments ohne Stripe bleiben schlank.
- **Evaluierungszentrum** — Verwaltung von Testdatensätzen, parallele Evaluierungsläufe mit durch LLM bewerteten Beurteilungen sowie eine Ansicht der Ergebnisse pro Fall für bestanden/nicht bestanden, Latenz und Token mit automatischer Abfrage.
- **Wiederherstellung von Unterhaltungen** — Synthetische `tool_result`-Einträge bleiben nach unterbrochenen Durchläufen erhalten; Clients verbinden getrennte SSE-Streams über `/chat/resume` automatisch mit exponentiellem Backoff und einem Indikator „Erneute Verbindung …“ wieder.
- **6 Sprachen** — EN, ZH, JA, KO, DE, FR. Übersetzungen sind [vollständig automatisiert](https://docs.one.fim.ai/contributing#i18n) — ein einziges Glossar steuert jeden LLM-Übersetzungsaufruf (JSON, MDX, README), und ein Pre-Commit-Hook lehnt manuelle Änderungen an generierten Sprachdateien ab.
- **Einrichtungsassistent für den ersten Start**, Dunkel-/Hell-Theme, Befehlspalette, Streaming über SSE und DAG-Visualisierung.

> Mehr erfahren: [Architektur](https://docs.one.fim.ai/architecture/system-overview) · [Hook-System](https://docs.one.fim.ai/architecture/hook-system) · [Kanäle](https://docs.one.fim.ai/configuration/channels/overview) · [Ausführungsmodi](https://docs.one.fim.ai/concepts/execution-modes) · [Warum FIM One](https://docs.one.fim.ai/why) · [Wettbewerbslandschaft](https://docs.one.fim.ai/strategy/competitive-landscape)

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

Jeder Connector und Channel ist eine standardisierte Brücke – der Agent weiß und kümmert sich nicht darum, ob er mit SAP, einem benutzerdefinierten Vertragssystem oder einer Feishu-Gruppe kommuniziert. Das Hook-System führt Plattformcode außerhalb der LLM-Schleife für Freigaben, Auditing und Rate-Limits aus; Channels übertragen ausgehende Benachrichtigungen und Freigabekarten an externe IM-Plattformen. Weitere Informationen finden Sie unter [Connector-Architektur](https://docs.one.fim.ai/architecture/connector-architecture), [Hook-System](https://docs.one.fim.ai/architecture/hook-system) und [Channels](https://docs.one.fim.ai/configuration/channels/overview).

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
| ----------- | -------------------------------------------------------------------- |
| Backend     | Python 3.11+, FastAPI, SQLAlchemy, Alembic, asyncio                 |
| Frontend    | Next.js 15, React 18, Tailwind CSS, shadcn/ui, React Flow v12      |
| KI / RAG    | OpenAI-kompatible LLMs, Jina AI (Einbettung + Suche), LanceDB      |
| Datenbank   | SQLite (Entwicklung) / PostgreSQL (Produktion)                     |
| Nachrichten | Abstraktion von `BaseChannel` (Feishu/Lark enthalten), mit Fernet verschlüsselte Zugangsdaten, HMAC-Signaturprüfung |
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

Siehe die vollständige [Roadmap](https://docs.one.fim.ai/roadmap) für Versionshistorie und geplante Funktionen.

## Häufig gestellte Fragen

Häufig gestellte Fragen zu Bereitstellung, LLM-Anbietern, Systemanforderungen und mehr – siehe [Häufig gestellte Fragen](https://docs.one.fim.ai/faq).

## Mitwirken

Wir freuen uns über Beiträge jeder Art — Code, Dokumentation, Übersetzungen, Fehlerberichte und Ideen.

> **Pionierprogramm**: Die ersten 100 Beitragenden, deren PR zusammengeführt wird, werden als **Gründungsbeitragende** mit dauerhafter Anerkennung, einem Badge und bevorzugtem Issue-Support ausgezeichnet. [Mehr erfahren &rarr;](CONTRIBUTING.md#-pioneer-program)

**Schnellzugriff:**

- [**Leitfaden zum Mitwirken**](CONTRIBUTING.md) — Einrichtung, Konventionen, PR-Prozess
- [**Entwicklungskonventionen**](https://docs.one.fim.ai/contributing) — Typsicherheit, Tests und Standards für Codequalität
- [**Gute Issues für den Einstieg**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — ausgewählt für Neueinsteiger
- [**Offene Issues**](https://github.com/fim-ai/fim-one/issues) — Fehler und Feature-Anfragen

**Sicherheit:** Erstelle kein öffentliches Issue zu einer sensiblen Sicherheitslücke. Melde sie privat über [GitHub Security Advisories](https://github.com/fim-ai/fim-one/security/advisories/new) oder per E-Mail an security@fim.ai. Siehe [SECURITY.md](SECURITY.md).

## Aktivität

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## Mitwirkende

Vielen Dank an diese wunderbaren Menschen ([Emoji-Schlüssel](https://allcontributors.org/docs/en/emoji-key)):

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

FIM One Source Available License. Dies ist **keine** von der OSI genehmigte Open-Source-Lizenz.

**Erlaubt**: interne Nutzung, Änderung, Verteilung mit intakter Lizenz, Einbettung in nicht konkurrierende Anwendungen.

**Eingeschränkt**: Multi-Tenant-SaaS, konkurrierende Agent-Plattformen, White-Labeling, Entfernung von Branding.

Für Anfragen zur kommerziellen Lizenzierung öffnen Sie bitte ein Issue auf [GitHub](https://github.com/fim-ai/fim-one).

Siehe [LICENSE](LICENSE) für vollständige Bedingungen.

---

<div align="center">

🌐 [Website](https://one.fim.ai/) · 📖 [Docs](https://docs.one.fim.ai) · 📋 [Changelog](https://docs.one.fim.ai/changelog) · 🐛 [Bug melden](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

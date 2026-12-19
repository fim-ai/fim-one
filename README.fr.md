<div align="center">

![Bannière FIM One](./assets/banner.jpg)

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One n’a jamais émis de cryptomonnaie ni de jeton, ni autorisé leur émission.**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**Plateforme Agent tout-en-un pour les entreprises internationales et chinoises.**
*Connectez tous les systèmes que vous utilisez déjà — des SaaS internationaux à l’écosystème chinois — via un seul cœur d’agent.*

🌐 [Site web](https://one.fim.ai/) · 📖 [Documentation](https://docs.one.fim.ai) · 📋 [Journal des modifications](https://docs.one.fim.ai/changelog) · 🐛 [Signaler un bug](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ Évitez la configuration — essayez FIM One sur le cloud.**
> Une version gérée est disponible sur [cloud.one.fim.ai](https://cloud.one.fim.ai/) — sans Docker, sans clés API et sans configuration. Connectez-vous et commencez à connecter vos systèmes en quelques secondes. _Accès anticipé, vos retours sont les bienvenus._

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

。

IMPORTANT : <!--CODE_BLOCK_N--> Les espaces réservés représentent des blocs de code préextraits. Préservez chaque espace réservé exactement tel quel. Ne les traduisez pas, ne les modifiez pas et ne les supprimez pas.

## Vue d’ensemble

Les entreprises internationales utilisent une multitude de systèmes qui ne communiquent pas entre eux — ERP, CRM, OA, RH, finance, bases de données et plateformes de messagerie instantanée répartis dans différentes régions. FIM One est la **plateforme d’agents tout-en-un** qui relie tous les systèmes que vous utilisez déjà à un seul cœur d’agent — les SaaS internationaux d’un côté, l’ensemble de la stack chinoise (Feishu, WeCom, DingTalk, DM, Kingbase, etc.) de l’autre. Une seule intelligence. Tous les systèmes. SaaS internationaux × Stack chinoise.

| Mode           | Description                                              | Accès                  |
| -------------- | -------------------------------------------------------- | ---------------------- |
| **Autonome**   | Assistant IA polyvalent — recherche, code, base de connaissances | Portail                |
| **Copilote**   | IA intégrée à l’interface utilisateur d’un système hôte | API (intégration prévue) |
| **Hub**        | Orchestration IA centralisée entre tous les systèmes connectés | Portail / API          |

```mermaid
graph LR
    ERP <--> Hub["🧠 FIM One Agent Core"]
    Database <--> Hub
    Lark <--> Hub
    Hub <--> CRM
    Hub <--> OA
    Hub <--> API[Custom API]
```

### Captures d'écran

**Tableau de bord** — statistiques, tendances d'activité, utilisation des jetons et accès rapide aux agents et conversations.

![Dashboard](./assets/screenshot-dashboard.png)

**Chat d'agent** — raisonnement ReAct avec appels d'outils multi-étapes contre une base de données connectée.

![Agent Chat](./assets/screenshot-agent-chat.png)

**Planificateur DAG** — plan d'exécution généré par LLM avec étapes parallèles et suivi du statut en direct.

![DAG Planner](./assets/screenshot-dag-planner.png)

### Démo

**Utilisation d'agents**

![Using Agents](https://github.com/user-attachments/assets/b03d7750-eae6-4b16-9242-4c500d53d6cf)

**Utilisation du mode Planificateur**

![Using Planner Mode](https://github.com/user-attachments/assets/2b630496-2e62-4e14-bbdf-b8c707258390)

## Démarrage rapide

### Docker (recommandé)

```bash
git clone https://github.com/fim-ai/fim-one.git
cd fim-one

cp example.env .env
# Edit .env: set LLM_API_KEY (and optionally LLM_BASE_URL, LLM_MODEL)

docker compose up --build -d
```

Ouvrez http://localhost:3000 — au premier lancement, vous créerez un compte administrateur. C'est tout.

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### Développement local

Prérequis : Python 3.11+, [uv](https://docs.astral.sh/uv/), Node.js 18+, pnpm.

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| Commande         | Ce qui démarre                    | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000 (UI) + :8000    |
| `./start.sh dev`     | Identique, avec rechargement à chaud | Identique                      |
| `./start.sh dev:api` | API uniquement, mode dev (rechargement à chaud) | localhost:8000                 |
| `./start.sh dev:ui`  | Frontend uniquement, mode dev (HMR) | localhost:3000                 |
| `./start.sh api`     | FastAPI uniquement (sans interface) | localhost:8000/api             |

> Pour le déploiement en production (Docker, proxy inverse, mises à jour sans interruption), consultez le [Guide de déploiement](https://docs.one.fim.ai/quickstart#production-deployment).

## Fonctionnalités principales

#### Connectivité transfrontalière
- **Trois modes de déploiement** — Assistant autonome, Copilot intégré ou Hub centralisé ; même noyau d’agent.
- **Tout système, un seul modèle** — Connectez des API, des bases de données et des serveurs MCP. Les actions sont automatiquement enregistrées comme outils d’agent avec injection de l’authentification. Les méta-outils à divulgation progressive réduisent de plus de 80 % l’utilisation des tokens pour tous les types d’outils.
- **Connecteurs de bases de données** — PostgreSQL, MySQL et les bases de données d’entreprise courantes en Chine (DM, KingbaseES, HighGo), auxquelles la plupart des plateformes internationales ne peuvent pas accéder. Introspection du schéma et annotation optimisée par l’IA.
- **Trois façons de créer** — Importer une spécification OpenAPI, utiliser un générateur par chat avec l’IA ou connecter directement des serveurs MCP.

#### Planification et exécution
- **Planification dynamique en DAG** — Le LLM décompose les objectifs en graphes de dépendances au moment de l’exécution. Aucun workflow codé en dur.
- **Exécution concurrente** — Les étapes indépendantes s’exécutent en parallèle via asyncio ; replanification automatique jusqu’à 3 cycles au total (le plan initial plus 2 replanifications).
- **Agent ReAct** — Boucle structurée de raisonnement et d’action avec récupération automatique après erreur.
- **Environnement d’exécution de l’agent** — Environnement d’exécution de niveau production : ContextGuard pour la gestion du budget de tokens en 5 couches, méta-outils à divulgation progressive pour maintenir une surface d’outils maîtrisable, et boucles d’autoréflexion pour limiter la dérive par rapport à l’objectif.
- **Système de hooks** — Application déterministe exécutée en dehors de la boucle du LLM. Première fonctionnalité livrée : `ApprovalGateHook` soumet les appels d’outils sensibles à l’approbation d’un humain via une carte d’approbation dans le chat ou dans un groupe Feishu. Extensible à la journalisation d’audit, aux protections en mode lecture seule et aux limites de débit (v0.9).
- **Garde-fous de contenu** — Sécurité à trois niveaux : hooks de permissions des outils (actions), vérifications des identifiants / SSRF / authentification MCP (protocoles), et garde-fous de contenu (texte d’entrée/de sortie). Le détecteur de phrases de jailbreak par défaut interrompt le tour avant l’appel du LLM, économisant des tokens et affichant clairement dans le chat une notification de blocage. Les garde-fous de sortie sont facultatifs via `FIM_GUARDRAILS_OUTPUT`.
- **Routage automatique** — Le mode automatique classe chaque requête et la route vers ReAct ou DAG. Il peut être sélectionné pour chaque agent et chaque message ; ReAct est utilisé par défaut.
- **Réflexion approfondie** — Chain-of-thought pour les modèles OpenAI de la série o, Gemini 2.5+ et Claude.
- **Observabilité du cache de prompts** — Les comptes de tokens `read/create` du prompt-cache Anthropic sont capturés pour chaque tour, exposés dans la charge utile `done` du chat et consignés afin que les opérateurs puissent vérifier les accès au cache et détecter les relais qui ne respectent pas la remise.

#### Éditeur de workflow et outils
- **Éditeur de workflow visuel** — 9 types de nœuds, canevas avec glisser-déposer (React Flow v12), import/export au format JSON. Module facultatif, désactivé par défaut ; un administrateur peut l’activer dans Administration → Paramètres → Modules.
- **Gestion intelligente des fichiers** — Les fichiers téléversés sont automatiquement intégrés au contexte (s’ils sont petits) ou peuvent être lus à la demande via l’outil `read_uploaded_file`. Traitement intelligent des documents : les fichiers PDF, DOCX et PPTX bénéficient d’un traitement adapté à la vision, avec extraction des images intégrées lorsque le modèle prend en charge la vision. Le mode PDF intelligent extrait le texte des pages riches en texte et convertit les pages numérisées en images.
- **Conversion universelle de documents** — L’outil intégré `convert_to_markdown` convertit les PDF / fichiers Word / Excel / PowerPoint / HTML / images / fichiers audio / fichiers Outlook `.msg` / transcriptions YouTube en Markdown propre via Microsoft MarkItDown. Les LLM capables de traiter la vision effectuent l’OCR des images intégrées et des pages numérisées — compatible avec Claude, Gemini, Bedrock et tout fournisseur pris en charge par LiteLLM, sans code d’adaptation propre à chaque fournisseur.
- **Outils modulaires** — Python, Node.js et exécution de commandes shell avec sandbox Docker facultative (`CODE_EXEC_BACKEND=docker`).
- **Modification par correctifs V4A** — Au-delà de `find_replace`, les agents peuvent appliquer des correctifs par blocs de lignes avec correspondance approximative des espaces via `file_ops.apply_patch` — une méthode robuste pour les modifications multilignes lorsque la correspondance exacte d’une sous-chaîne serait fragile.
- **Pipeline RAG complet** — Intégration Jina + LanceDB + recherche hybride + reranker + citations inline `[N]`. L’ingestion adaptée à la vision achemine les PDF numérisés et les images intégrées aux documents Office vers le LLM de vision par défaut de l’espace de travail pour effectuer l’OCR.
- **Artefacts d’outils** — Les sorties enrichies (aperçus HTML, fichiers) sont affichées directement dans le chat.

#### Canaux de messagerie (v0.8)
- **Pont de messagerie IM au niveau de l’organisation** — abstraction `BaseChannel` pour la messagerie sortante avec Slack, Microsoft Teams, Discord, Feishu (Lark), WeCom et DingTalk. La première implémentation disponible est Feishu ; Slack / Teams / WeCom / Email sont prévus.
- **Identifiants chiffrés avec Fernet** — les secrets d’application et les clés de chiffrement sont chiffrés au repos ; chaque signature de callback entrant est vérifiée.
- **Cartes d’approbation interactives** — le `GateHook` natif du canal (Feishu aujourd’hui, Slack/Teams ensuite) publie une carte Approuver / Rejeter dans votre groupe lorsqu’un appel d’outil sensible est déclenché ; l’outil reste bloqué jusqu’à ce qu’un membre du groupe sélectionne une décision. Une approbation avec intervention humaine, sans moteur de workflow personnalisé.
- **Routage des approbations configurable par agent** — trois modes (Automatique / Inline uniquement / Canal uniquement), avec un sélecteur de périmètre pour l’approbateur (initiateur / propriétaire de l’agent / tout membre de l’organisation). Une seule piste d’audit renseigne `approver_user_id` et `decided_at`, que la décision provienne du chat ou du canal. Le mode Automatique revient au mode Inline si aucun canal n’est associé, afin que les agents disposent toujours d’une véritable expérience d’approbation.
- **Notifications de fin de tâche** — les agents ReAct ou DAG exécutant des tâches longues peuvent envoyer une carte récapitulative au canal de l’organisation lorsque le travail est terminé. Configuration par agent dans Paramètres → Agent → Notifications.
- **Interface de navigation et de sélection** — plus besoin de copier des identifiants de canal bruts depuis la console du fournisseur ; le portail appelle l’API de la plateforme IM et affiche un sélecteur de groupe.

#### Plateforme
- **Multi-tenant** — Authentification JWT, isolation des organisations, panneau d’administration avec analyses d’utilisation et métriques des connecteurs. Prise en charge de plusieurs workers via `WORKERS=N`, avec un broker d’interruptions Redis pour le relais entre workers.
- **Marketplace** — Publiez et abonnez-vous à des agents, des connecteurs API et des serveurs MCP, ainsi qu’à des compétences et des workflows lorsque ces modules sont activés. Les bases de connaissances et les connecteurs de bases de données restent privés et accessibles uniquement à leur propriétaire.
- **Compétences globales (SOP)** — Procédures opérationnelles réutilisables chargées pour chaque utilisateur ; le mode progressif réduit les tokens d’environ 80 %. Module facultatif, désactivé par défaut.
- **Facturation Stripe et quotas par utilisateur** — Mise à niveau facultative vers le forfait Pro via Stripe Checkout + Customer Portal. Chaîne de quotas (remplacement par utilisateur → niveau du forfait → valeur par défaut du système), avec `0` pour un quota illimité. Un indicateur de fonctionnalité administrateur contrôle l’ensemble du pipeline ; les déploiements privés sans Stripe restent épurés.
- **Centre d’évaluation** — Gestion des jeux de données de test, exécutions d’évaluation en parallèle avec jugements évalués par LLM, et affichage des résultats réussite/échec, latence et tokens pour chaque cas, avec interrogation automatique.
- **Récupération des conversations** — Les lignes `tool_result` synthétiques sont conservées après les tours interrompus ; les clients se reconnectent automatiquement aux flux SSE interrompus via `/chat/resume`, avec une temporisation exponentielle et un indicateur « Reconnexion… ».
- **6 langues** — EN, ZH, JA, KO, DE, FR. Les traductions sont [entièrement automatisées](https://docs.one.fim.ai/contributing#i18n) : un glossaire unique pilote chaque appel de traduction LLM (JSON, MDX, README), et le hook de pre-commit refuse les modifications manuelles des fichiers de locale générés.
- **Assistant de configuration au premier démarrage**, thème sombre/clair, palette de commandes, SSE en streaming, visualisation des DAG.

> Pour aller plus loin : [Architecture](https://docs.one.fim.ai/architecture/system-overview) · [Système de hooks](https://docs.one.fim.ai/architecture/hook-system) · [Canaux](https://docs.one.fim.ai/configuration/channels/overview) · [Modes d’exécution](https://docs.one.fim.ai/concepts/execution-modes) · [Pourquoi FIM One](https://docs.one.fim.ai/why) · [Paysage concurrentiel](https://docs.one.fim.ai/strategy/competitive-landscape)

## Architecture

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

Chaque connecteur et chaque canal constituent un pont standardisé : l’agent ne sait pas et ne se soucie pas de savoir s’il communique avec SAP, un système de contrats personnalisé ou un groupe Feishu. Le système de hooks exécute du code de la plateforme en dehors de la boucle du LLM pour gérer les approbations, l’audit et les limites de débit ; les canaux acheminent les notifications sortantes et les cartes d’approbation vers des plateformes de messagerie instantanée externes. Consultez [l’architecture des connecteurs](https://docs.one.fim.ai/architecture/connector-architecture), le [système de hooks](https://docs.one.fim.ai/architecture/hook-system) et les [canaux](https://docs.one.fim.ai/configuration/channels/overview) pour plus de détails.

## Configuration

FIM One fonctionne avec **n'importe quel fournisseur compatible OpenAI** :

| Fournisseur        | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| ------------------ | ------------- | ------------------------------ | -------------------- |
| **OpenAI**         | `sk-...`      | *(par défaut)*                 | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama** (local) | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

Fichier `.env` minimal :

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> Référence complète : [Variables d'environnement](https://docs.one.fim.ai/configuration/environment-variables)

## Stack technique

| Couche      | Technologie                                                         |
| ----------- | ------------------------------------------------------------------- |
| Backend     | Python 3.11+, FastAPI, SQLAlchemy, Alembic, asyncio                |
| Frontend    | Next.js 15, React 18, Tailwind CSS, shadcn/ui, React Flow v12      |
| IA / RAG    | LLM compatibles avec OpenAI, Jina AI (intégration + recherche), LanceDB |
| Base de données | SQLite (développement) / PostgreSQL (production)               |
| Messagerie  | Abstraction `BaseChannel` (Feishu/Lark intégrés), identifiants chiffrés avec Fernet, vérification de signature HMAC |
| Infrastructure | Docker, uv, pnpm, diffusion SSE en continu                     |

## Développement

```bash
uv sync --all-extras          # install dependencies
pytest                         # run tests
pytest --cov=fim_one           # with coverage
ruff check src/ tests/         # lint
mypy src/                      # type check
bash scripts/setup-hooks.sh    # install git hooks (enables auto i18n)
```

## Feuille de route

Consultez la [Feuille de route](https://docs.one.fim.ai/roadmap) complète pour l'historique des versions et les fonctionnalités prévues.

## FAQ

Questions fréquemment posées sur le déploiement, les fournisseurs de LLM, la configuration système, et bien d'autres — consultez la [FAQ](https://docs.one.fim.ai/faq).

## Contribuer

Nous accueillons les contributions de toutes sortes — code, documentation, traductions, rapports de bugs et idées.

> **Programme Pioneer** : les 100 premiers contributeurs dont une PR est fusionnée sont reconnus comme **Contributeurs fondateurs** et bénéficient de crédits permanents, d’un badge et d’une assistance prioritaire pour les problèmes. [En savoir plus &rarr;](CONTRIBUTING.md#-pioneer-program)

**Liens rapides :**

- [**Guide de contribution**](CONTRIBUTING.md) — configuration, conventions et processus des PR
- [**Conventions de développement**](https://docs.one.fim.ai/contributing) — sécurité des types, tests et normes de qualité du code
- [**Issues adaptées aux débutants**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — sélectionnées pour les nouveaux contributeurs
- [**Issues ouvertes**](https://github.com/fim-ai/fim-one/issues) — bugs et demandes de fonctionnalités

**Sécurité :** n’ouvrez pas d’issue publique pour signaler une vulnérabilité sensible. Signalez-la en privé via les [avis de sécurité GitHub](https://github.com/fim-ai/fim-one/security/advisories/new) ou par e-mail à security@fim.ai. Consultez [SECURITY.md](SECURITY.md).

## Activité

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## Contributeurs

Merci à ces merveilleuses personnes ([légende des emojis](https://allcontributors.org/docs/en/emoji-key)) :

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

Ce projet suit la spécification [all-contributors](https://allcontributors.org/). Les contributions de toute nature sont les bienvenues !

## À propos de FIM

FIM One est développé par [FIM](https://fim.ai). FIM est une marque partagée par deux entreprises indépendantes : FIM Labs Pte. Ltd. (Singapour) et Beijing FIM Network Technology Co., Ltd. (Beijing, fondée en 2013).

## Licence

Licence FIM One Source Available. Il ne s'agit **pas** d'une licence open source approuvée par l'OSI.

**Autorisé** : utilisation interne, modification, distribution avec licence intacte, intégration dans des applications non concurrentes.

**Restreint** : SaaS multi-locataire, plateformes d'agents concurrentes, revente de marque blanche, suppression de la marque.

Pour les demandes de licence commerciale, veuillez ouvrir un problème sur [GitHub](https://github.com/fim-ai/fim-one).

Voir [LICENSE](LICENSE) pour les conditions complètes.

---

<div align="center">

🌐 [Site web](https://one.fim.ai/) · 📖 [Documentation](https://docs.one.fim.ai) · 📋 [Journal des modifications](https://docs.one.fim.ai/changelog) · 🐛 [Signaler un bug](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

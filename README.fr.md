<div align="center">

![FIM One Banner](./assets/banner.jpg)

![Python 3.11.5+](https://img.shields.io/badge/python-3.11.5%2B-blue)
[![CI](https://github.com/fim-ai/fim-one/actions/workflows/test.yml/badge.svg)](https://github.com/fim-ai/fim-one/actions/workflows/test.yml)
![License](https://img.shields.io/badge/license-Source%20Available-orange)
[![Discord](https://img.shields.io/discord/1480638265206771742?logo=discord&label=discord)](https://discord.gg/z64czxdC7z)
[![Follow on X](https://img.shields.io/twitter/follow/FIM_Labs?style=social)](https://x.com/FIM_Labs)

**FIM One n’a émis ni autorisé aucune cryptomonnaie ni aucun token.**

[🌐 English](README.md) | [🇨🇳 中文](README.zh.md) | [🇯🇵 日本語](README.ja.md) | [🇰🇷 한국어](README.ko.md) | [🇩🇪 Deutsch](README.de.md) | [🇫🇷 Français](README.fr.md)

**Plateforme tout-en-un pour les entreprises internationales et chinoises.**
*Connectez tous les systèmes que vous utilisez déjà — des SaaS internationaux aux solutions de la stack chinoise — via un cœur d’agent unique.*

🌐 [Site web](https://one.fim.ai/) · 📖 [Documentation](https://docs.one.fim.ai) · 📋 [Journal des modifications](https://docs.one.fim.ai/changelog) · 🐛 [Signaler un bug](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

> [!TIP]
> **☁️ Évitez la configuration — essayez FIM One sur le Cloud.**
> Une version gérée est disponible sur [cloud.one.fim.ai](https://cloud.one.fim.ai/) — sans Docker, sans clés API et sans configuration. Connectez-vous et commencez à connecter vos systèmes en quelques secondes. _Accès anticipé, vos retours sont les bienvenus._

https://github.com/user-attachments/assets/8a0e1136-ffbc-4950-86bd-b2f8884214af

---

## Vue d’ensemble

Les entreprises internationales utilisent une multitude de systèmes qui ne communiquent pas entre eux — ERP, CRM, OA, RH, finance, bases de données et plateformes de messagerie instantanée répartis dans différentes régions. FIM One est la **plateforme d’agents tout-en-un** qui relie tous les systèmes que vous utilisez déjà à un même cœur d’agent — le SaaS mondial d’un côté, l’ensemble de la pile chinoise (Feishu, WeCom, DingTalk, DM, Kingbase, etc.) de l’autre. Un seul cerveau. Tous les systèmes. SaaS mondial × écosystème chinois.

| Mode           | Description                                              | Accès                  |
| -------------- | -------------------------------------------------------- | ---------------------- |
| **Autonome**   | Assistant IA polyvalent — recherche, code, base de connaissances | Portail                |
| **Copilot**    | IA intégrée à l’interface utilisateur d’un système hôte | Script d’intégration / API |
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
echo "FIM_SETUP_TOKEN=$(openssl rand -hex 16)" >> .env   # asked for when you create the admin account

docker compose up --build -d
```

Ouvrez http://localhost:3000 — lors du premier lancement, vous créerez un compte administrateur avec le jeton de configuration (`grep FIM_SETUP_TOKEN .env`).

```bash
docker compose up -d          # start
docker compose down           # stop
docker compose logs -f        # view logs
```

### Développement local

Prérequis : Python 3.11.5+, [uv](https://docs.astral.sh/uv/), Node.js 18+, pnpm.

```bash
git clone https://github.com/fim-ai/fim-one.git && cd fim-one

cp example.env .env           # Edit: set LLM_API_KEY

uv sync --all-extras
cd frontend && pnpm install && cd ..

./start.sh dev                # hot reload: Python --reload + Next.js HMR
```

| Commande          | Ce qui démarre                  | URL                            |
| ---------------- | --------------------------------- | ------------------------------ |
| `./start.sh`         | Next.js + FastAPI                 | localhost:3000 (interface) + :8000    |
| `./start.sh dev`     | Identique, avec rechargement à chaud             | Identique                           |
| `./start.sh dev:api` | API uniquement, mode développement (rechargement à chaud)   | localhost:8000                 |
| `./start.sh dev:ui`  | Frontend uniquement, mode développement (HMR)    | localhost:3000                 |
| `./start.sh api`     | FastAPI uniquement (sans interface)           | localhost:8000/api             |

> Pour le déploiement en production (Docker, proxy inverse, mises à jour sans interruption), consultez le [guide de déploiement](https://docs.one.fim.ai/quickstart#production-deployment).

## Fonctionnalités principales

#### Connectivité transfrontalière
- **Trois modes de déploiement** — Assistant autonome, Copilot intégré ou Hub centralisé ; même noyau d’agent.
- **Tout système, un seul modèle** — Connectez des API, des bases de données et des serveurs MCP. Les actions sont automatiquement enregistrées comme outils d’agent avec injection de l’authentification. Les méta-outils à divulgation progressive réduisent de plus de 80 % l’utilisation des tokens pour tous les types d’outils.
- **Connecteurs de bases de données** — PostgreSQL, MySQL et les bases de données d’entreprise courantes en Chine (DM, KingbaseES, HighGo), auxquelles la plupart des plateformes internationales ne peuvent pas accéder. Introspection du schéma et annotation optimisée par l’IA.
- **Trois façons de créer** — Importer une spécification OpenAPI, utiliser un générateur par chat avec l’IA ou connecter directement des serveurs MCP.

#### Planification et exécution
- **Planification dynamique en DAG** — Le LLM décompose les objectifs en graphes de dépendances à l’exécution. Aucun workflow codé en dur.
- **Exécution concurrente** — Les étapes indépendantes s’exécutent en parallèle via asyncio ; replanification automatique jusqu’à 3 tours au total (le plan initial plus 2 replanifications).
- **Agent ReAct** — Boucle structurée de raisonnement et d’action avec récupération automatique après erreur.
- **Harnais d’agent** — Environnement d’exécution de niveau production : ContextGuard pour la gestion du budget de tokens en 5 couches, méta-outils à divulgation progressive pour maintenir une surface d’outils maîtrisable, et boucles d’autoréflexion pour limiter la dérive par rapport à l’objectif.
- **Système de hooks** — Mise en application déterministe exécutée en dehors de la boucle du LLM. Première fonctionnalité livrée : `ApprovalGateHook` soumet les appels d’outils sensibles à l’approbation d’un humain via une carte d’approbation dans le chat ou dans un groupe Feishu. Extensible à la journalisation d’audit, aux protections en mode lecture seule et aux limites de débit (v0.9).
- **Garde-fous de contenu** — Sécurité en trois couches : hooks de permissions d’outils (actions), vérifications des identifiants / SSRF / authentification MCP (protocoles), et garde-fous de contenu (texte en entrée/sortie). Le détecteur de phrases de jailbreak par défaut interrompt le tour avant l’appel du LLM, économisant des tokens et affichant clairement dans le chat un avis de blocage. Les garde-fous de sortie sont facultatifs via `FIM_GUARDRAILS_OUTPUT`.
- **Routage automatique** — Le mode automatique classe chaque requête et l’achemine vers ReAct ou DAG. Sélectionnable par agent et par message ; ReAct est utilisé par défaut.
- **Réflexion approfondie** — Raisonnement par chaîne de pensée pour OpenAI o-series, Gemini 2.5+ et Claude.
- **Observabilité du cache de prompts** — Les nombres de tokens `read/create` du cache de prompts d’Anthropic sont capturés à chaque tour, exposés dans la charge utile `done` du chat et consignés afin que les opérateurs puissent vérifier les accès au cache et détecter les relais qui n’appliquent pas la remise.

#### Workflow et outils
- **Éditeur de workflow visuel** — 15 types de nœuds, canevas avec glisser-déposer (React Flow v12), import/export au format JSON. Module facultatif, désactivé par défaut ; un administrateur peut l’activer dans Administration → Paramètres → Modules.
- **Gestion intelligente des fichiers** — Les fichiers importés sont automatiquement intégrés au contexte (s’ils sont petits) ou peuvent être lus à la demande via l’outil `read_uploaded_file`. Traitement intelligent des documents : les fichiers PDF, DOCX et PPTX bénéficient d’un traitement tenant compte de la vision, avec extraction des images intégrées lorsque le modèle prend en charge la vision. Le mode PDF intelligent extrait le texte des pages riches en texte et convertit les pages numérisées en images.
- **Conversion universelle des documents** — L’outil intégré `convert_to_markdown` convertit les PDF, fichiers Word, Excel, PowerPoint, HTML, images, fichiers audio, fichiers Outlook `.msg`, EPUB et transcriptions YouTube en Markdown propre via Microsoft MarkItDown. Les LLM prenant en charge la vision effectuent l’OCR des images intégrées et des pages numérisées — compatible avec Claude, Gemini, Bedrock et tout fournisseur pris en charge par LiteLLM, sans code d’adaptateur spécifique à chaque fournisseur.
- **Outils enfichables** — Exécution de Python, Node.js et de commandes shell avec sandbox Docker facultative (`CODE_EXEC_BACKEND=docker`).
- **Édition de correctifs V4A** — Au-delà de `find_replace`, les agents peuvent appliquer des correctifs par blocs de lignes avec correspondance floue des espaces via `file_ops.apply_patch` — une méthode robuste pour les modifications multilignes lorsque la correspondance exacte d’une sous-chaîne serait fragile.
- **Pipeline RAG complet** — Intégration Jina + LanceDB + recherche hybride + reranker + citations intégrées `[N]`. L’ingestion tenant compte de la vision achemine les PDF numérisés et les images intégrées aux documents Office vers le LLM de vision par défaut de l’espace de travail pour effectuer l’OCR.
- **Artefacts des outils** — Les sorties enrichies (aperçus HTML, fichiers) sont affichées directement dans le chat.

#### Canaux de messagerie (v0.8)
- **Pont de messagerie au niveau de l’organisation** — abstraction `BaseChannel` pour la messagerie sortante, avec des implémentations pour Feishu, Lark, Slack, WeCom et les e-mails.
- **Identifiants chiffrés avec Fernet** — les secrets d’application et les clés de chiffrement sont chiffrés au repos ; la signature de chaque callback entrant est vérifiée.
- **Cartes d’approbation interactives** — `GateHook` natif du canal (Feishu aujourd’hui, Slack/Teams ensuite) publie une carte Approuver / Rejeter dans votre groupe lorsqu’un appel d’outil sensible est déclenché ; l’outil reste bloqué jusqu’à ce qu’un membre du groupe sélectionne une décision. Une approbation avec intervention humaine, sans moteur de workflow personnalisé.
- **Routage des approbations configurable par agent** — trois modes (Automatique / Inline uniquement / Canal uniquement), avec un sélecteur de périmètre des approbateurs (initiateur / propriétaire de l’agent / tout membre de l’organisation). Un même chemin d’audit renseigne `approver_user_id` et `decided_at`, que la décision provienne du chat ou du canal. En mode automatique, le système revient au mode inline si aucun canal n’est associé, afin que les agents disposent toujours d’une véritable expérience d’approbation.
- **Notifications de fin de tâche** — les agents ReAct ou DAG exécutant des tâches longues peuvent envoyer une carte récapitulative au canal de l’organisation lorsque le travail est terminé. Configuration par agent dans Paramètres → Agent → Notifications.
- **Interface de sélection par exploration** — plus besoin de copier des identifiants de canaux bruts depuis la console du fournisseur ; le portail appelle l’API de la plateforme de messagerie instantanée et affiche un sélecteur de groupes.

#### Plateforme
- **Multi-locataire** — Authentification JWT, isolation des organisations, panneau d’administration avec analyses d’utilisation et métriques des connecteurs. Prise en charge de plusieurs workers via `WORKERS=N`, avec un broker d’interruptions Redis pour le relais entre workers.
- **Marketplace** — Publiez et abonnez-vous à des agents, des connecteurs d’API et des serveurs MCP, ainsi qu’à des compétences et des workflows lorsque ces modules sont activés. Les bases de connaissances et les connecteurs de bases de données restent privés et appartiennent à leur propriétaire.
- **Compétences globales (SOP)** — Procédures opérationnelles réutilisables chargées pour chaque utilisateur ; le mode progressif réduit le nombre de tokens d’environ 80 %. Module facultatif, désactivé par défaut.
- **Facturation Stripe et quotas par utilisateur** — Mise à niveau facultative vers le forfait Pro via Stripe Checkout + Customer Portal. Chaîne de quotas (remplacement par utilisateur → niveau de forfait → valeur par défaut du système), avec `0` pour un quota illimité. Un feature flag d’administration contrôle l’ensemble du pipeline ; les déploiements privés sans Stripe restent propres.
- **Centre d’évaluation** — Gestion des jeux de données de test, exécutions d’évaluation en parallèle avec des jugements évalués par un LLM, visualiseur des résultats réussite/échec, latence et tokens par cas, avec interrogation automatique.
- **Récupération des conversations** — Les lignes synthétiques `tool_result` sont conservées après les tours interrompus ; les clients se reconnectent automatiquement aux flux SSE interrompus via `/chat/resume`, avec une temporisation exponentielle et un indicateur « Reconnexion… ».
- **7 langues** — EN, ZH, ZH-TW, JA, KO, DE, FR. Les traductions sont [entièrement automatisées](https://docs.one.fim.ai/contributing#i18n) : un glossaire unique pilote chaque appel de traduction LLM (JSON, MDX, README), et le hook de pre-commit refuse les modifications manuelles des fichiers de langue générés.
- **Assistant de configuration initiale**, thème sombre/clair, palette de commandes, flux SSE, visualisation des DAG.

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

Chaque connecteur et chaque canal constituent un pont standardisé : l’agent ne sait pas et ne se soucie pas de savoir s’il communique avec SAP, un système de contrats personnalisé ou un groupe Feishu. Le système de hooks exécute le code de la plateforme en dehors de la boucle du LLM pour gérer les approbations, l’audit et les limites de débit ; les canaux acheminent les notifications sortantes et les cartes d’approbation vers les plateformes de messagerie instantanée externes. Consultez [Architecture des connecteurs](https://docs.one.fim.ai/architecture/connector-architecture), [Système de hooks](https://docs.one.fim.ai/architecture/hook-system) et [Canaux](https://docs.one.fim.ai/configuration/channels/overview) pour plus de détails.

## Configuration

FIM One fonctionne avec **n’importe quel fournisseur compatible avec OpenAI** :

| Fournisseur           | `LLM_API_KEY` | `LLM_BASE_URL`                 | `LLM_MODEL`         |
| --------------------- | ------------- | ------------------------------ | ------------------- |
| **OpenAI**         | `sk-...`      | *(par défaut)*                    | `gpt-4o`             |
| **DeepSeek**       | `sk-...`      | `https://api.deepseek.com/v1`  | `deepseek-chat`      |
| **Anthropic**      | `sk-ant-...`  | `https://api.anthropic.com/v1` | `claude-sonnet-4-6`  |
| **Ollama** (local) | `ollama`      | `http://localhost:11434/v1`    | `qwen2.5:14b`        |

`.env` minimal :

```bash
LLM_API_KEY=sk-your-key
# LLM_BASE_URL=https://api.openai.com/v1   # default
# LLM_MODEL=gpt-4o                         # default
JINA_API_KEY=jina_...                       # unlocks web tools + RAG
```

> Référence complète : [Variables d’environnement](https://docs.one.fim.ai/configuration/environment-variables)

## Stack technique

| Couche      | Technologie                                                         |
| ----------- | ------------------------------------------------------------------- |
| Backend     | Python 3.11.5+, FastAPI, SQLAlchemy, Alembic, asyncio              |
| Frontend    | Next.js 15, React 18, Tailwind CSS, shadcn/ui, React Flow v12     |
| IA / RAG    | LLM compatibles avec OpenAI, Jina AI (embed + search), LanceDB    |
| Base de données | SQLite (dev) / PostgreSQL                                      |
| Messagerie  | Abstraction `BaseChannel` (Feishu/Lark incluse), identifiants chiffrés avec Fernet, vérification de signature HMAC |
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

Consultez la [feuille de route](https://docs.one.fim.ai/roadmap) complète pour connaître l’historique des versions et les fonctionnalités prévues.

## FAQ

Questions fréquentes sur le déploiement, les fournisseurs de LLM, la configuration système et bien plus encore — consultez la [FAQ](https://docs.one.fim.ai/faq).

## Contribuer

Nous accueillons les contributions de toutes sortes — code, documentation, traductions, rapports de bugs et idées.

> **Programme des pionniers** : les 100 premiers contributeurs dont la PR est fusionnée sont reconnus comme **contributeurs fondateurs**, avec des crédits permanents, un badge et un support prioritaire pour leurs problèmes. [En savoir plus &rarr;](CONTRIBUTING.md#-pioneer-program)

**Liens rapides :**

- [**Guide de contribution**](CONTRIBUTING.md) — configuration, conventions et processus des PR
- [**Conventions de développement**](https://docs.one.fim.ai/contributing) — sûreté des types, tests et normes de qualité du code
- [**Problèmes adaptés aux débutants**](https://github.com/fim-ai/fim-one/labels/good%20first%20issue) — sélectionnés pour les nouveaux contributeurs
- [**Problèmes ouverts**](https://github.com/fim-ai/fim-one/issues) — bugs et demandes de fonctionnalités

**Sécurité :** n’ouvrez pas de problème public pour signaler une vulnérabilité sensible. Signalez-la en privé via les [avis de sécurité GitHub](https://github.com/fim-ai/fim-one/security/advisories/new) ou envoyez un e-mail à security@fim.ai. Consultez [SECURITY.md](SECURITY.md).

## Activité

![Alt](https://repobeats.axiom.co/api/embed/49402c7d85e343e9cb5909da7b48db1930c76554.svg "Repobeats analytics image")

## Contributeurs

Merci à toutes ces merveilleuses personnes ([clé des emojis](https://allcontributors.org/docs/en/emoji-key)) :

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
      <td align="center" valign="top" width="12.5%"><a href="https://portfolio-alexgonzalez33.vercel.app/"><img src="https://avatars.githubusercontent.com/u/82875882?v=4?s=80" width="80px;" alt="alexcastgonz"/><br /><sub><b>alexcastgonz</b></sub></a><br /><a href="https://github.com/fim-ai/fim-one/issues?q=author%3Apcbeingused333" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused333" title="Documentation">📖</a> <a href="https://github.com/fim-ai/fim-one/commits?author=pcbeingused333" title="Tests">⚠️</a> <a href="#projectManagement-tao-hpu" title="Project Management">📆</a> <a href="#ideas-tao-hpu" title="Ideas, Planning, & Feedback">🤔</a> <a href="#infra-tao-hpu" title="Infrastructure (Hosting, Build-Tools, etc)">🚇</a> <a href="https://github.com/fim-ai/fim-one/issues?q=author%3Atao-hpu" title="Bug reports">🐛</a> <a href="https://github.com/fim-ai/fim-one/commits?author=tao-hpu" title="Tests">⚠️</a> <a href="#security-tao-hpu" title="Security">🛡️</a></td>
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

FIM One Source Available License. Il ne s’agit **pas** d’une licence open source approuvée par l’OSI.

**Autorisé** : utilisation interne, modification, distribution avec la licence intacte, intégration dans des applications non concurrentes.

**Restreint** : SaaS multi-tenant, plateformes d’agents concurrentes, personnalisation en marque blanche, suppression de la marque.

Pour toute demande de licence commerciale, veuillez ouvrir une issue sur [GitHub](https://github.com/fim-ai/fim-one).

Consultez [LICENSE](LICENSE) pour connaître l’intégralité des conditions.

---

<div align="center">

🌐 [Site web](https://one.fim.ai/) · 📖 [Documentation](https://docs.one.fim.ai) · 📋 [Journal des modifications](https://docs.one.fim.ai/changelog) · 🐛 [Signaler un bug](https://github.com/fim-ai/fim-one/issues) · 💬 [Discord](https://discord.gg/z64czxdC7z) · 🐦 [X](https://x.com/FIM_Labs) · 🏆 [Product Hunt](https://www.producthunt.com/products/fim-one)

</div>

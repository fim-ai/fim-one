# Security Policy

> See also: [Security on the docs site](https://docs.one.fim.ai/security) for a quick overview with self-hosted best practices.

## Supported Versions

| Version | Supported |
|---------|-----------|
| Latest release | Yes |
| Previous minor | Security fixes only |
| Older | No |

We recommend always running the latest version. Security patches are backported to the previous minor release on a best-effort basis.

## Reporting a Vulnerability

**Please do NOT open a public GitHub issue for security vulnerabilities.**

### For sensitive vulnerabilities

Use [GitHub Security Advisories](https://github.com/fim-ai/fim-one/security/advisories/new) to report vulnerabilities privately. This ensures the report is only visible to maintainers until a fix is released.

Alternatively, email **security@fim.ai** with:

- A description of the vulnerability
- Steps to reproduce (or a proof-of-concept)
- Affected versions
- Potential impact assessment

### For non-sensitive issues

For low-severity issues (e.g., missing security headers, informational disclosures that don't expose sensitive data), you may open a regular GitHub issue with the `security` label.

## Response Timeline

| Stage | Target |
|-------|--------|
| **Acknowledgment** | Within 48 hours (business days) |
| **Initial assessment** | Within 5 business days |
| **Fix development** | Depends on severity (critical: ASAP, high: 2 weeks, medium/low: next release) |
| **Public disclosure** | After fix is released and users have had time to update |

## Scope

The following are in scope for security reports:

- Authentication and authorization bypass
- SQL injection, command injection, or code execution
- Cross-site scripting (XSS) or cross-site request forgery (CSRF)
- Credential or API key exposure
- Privilege escalation between users or organizations
- Data leakage across tenant boundaries

The following are **out of scope**:

- Vulnerabilities in third-party dependencies (report upstream; we monitor via Dependabot)
- Social engineering attacks
- Denial of service (DoS) without a realistic attack vector
- Issues in the demo/cloud environment that don't affect self-hosted deployments

## Security Best Practices for Self-Hosted Deployments

- Keep your `.env` file out of version control (it's in `.gitignore` by default)
- Use strong, unique values for `JWT_SECRET_KEY`
- Run behind a reverse proxy (nginx, Caddy) with TLS in production
- Use PostgreSQL (not SQLite) for multi-user production deployments
- Regularly update to the latest release

## Recognition

We appreciate responsible disclosure. Contributors who report valid security vulnerabilities will be credited in the release notes (unless they prefer to remain anonymous).

### Acknowledgements

| Reporter | Advisory | Fixed in |
|----------|----------|----------|
| [kta1kri](https://github.com/kta1kri) | [GHSA-fr6j-vx23-x4c7](https://github.com/fim-ai/fim-one/security/advisories/GHSA-fr6j-vx23-x4c7): stored database connector password sent to an attacker-chosen host via test-connection | 0.9.1 |
| [hackchang](https://github.com/hackchang) | [GHSA-4q6v-4jvw-h98p](https://github.com/fim-ai/fim-one/security/advisories/GHSA-4q6v-4jvw-h98p): DNS rebinding in workflow webhook delivery | 0.9.2 |
| [ttyang57](https://github.com/ttyang57) | [GHSA-j575-3grh-pvcw](https://github.com/fim-ai/fim-one/security/advisories/GHSA-j575-3grh-pvcw): API key scopes stored but not enforced | 0.9.3 |
| [ttyang57](https://github.com/ttyang57) | [GHSA-x8r3-xjc7-ph3c](https://github.com/fim-ai/fim-one/security/advisories/GHSA-x8r3-xjc7-ph3c): two-factor temporary token accepted for linking a sign-in provider | 0.9.3 |
| [Muhammad Subhan](https://github.com/Subhan1794) | [GHSA-8f8r-cj2j-6672](https://github.com/fim-ai/fim-one/security/advisories/GHSA-8f8r-cj2j-6672): database builder tools do not check connector ownership | next release |
| [Muhammad Subhan](https://github.com/Subhan1794) | [GHSA-v979-wqwc-p93p](https://github.com/fim-ai/fim-one/security/advisories/GHSA-v979-wqwc-p93p): MCP server URLs reaching internal addresses via DNS rebinding | next release |
| [Muhammad Subhan](https://github.com/Subhan1794) | [GHSA-jj7x-hp5r-4mfc](https://github.com/fim-ai/fim-one/security/advisories/GHSA-jj7x-hp5r-4mfc): subscriptions granting another organization's shared resources | next release |
| Zachariah Mithani (AploSec) | [GHSA-pxc2-cgp6-88fp](https://github.com/fim-ai/fim-one/security/advisories/GHSA-pxc2-cgp6-88fp): OAuth sign-in state not bound to the browser | next release |
| [Wei Wang](https://github.com/curryadmin) (CAICT) | [GHSA-8fc7-58fm-rg55](https://github.com/fim-ai/fim-one/security/advisories/GHSA-8fc7-58fm-rg55): `python_exec` on the `local` backend reaching the application's keys | next release |

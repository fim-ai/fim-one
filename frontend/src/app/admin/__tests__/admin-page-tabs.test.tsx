import { afterEach, describe, expect, it, vi } from "vitest"
import { cleanup, render, screen } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import admin from "../../../../messages/en/admin.json"
import AdminPanelPage from "@/app/admin/page"

const nav = vi.hoisted(() => ({ params: new URLSearchParams(), replace: vi.fn() }))
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: vi.fn() }),
  useSearchParams: () => nav.params,
}))
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { id: "u1", is_admin: true }, isLoading: false }),
}))
vi.mock("@/hooks/use-page-title", () => ({ usePageTitle: () => undefined }))
vi.mock("@/lib/billing-flag", () => ({
  BILLING_FLAG_CHANGED_EVENT: "billing-flag-changed",
  fetchBillingEnabled: () => Promise.resolve(false),
}))
vi.mock("@/components/admin/admin-overview", () => ({ AdminOverview: () => <div data-testid="panel">AdminOverview</div> }))
vi.mock("@/components/admin/admin-settings", () => ({ AdminSettings: () => <div data-testid="panel">AdminSettings</div> }))
vi.mock("@/components/admin/admin-users", () => ({ AdminUsers: () => <div data-testid="panel">AdminUsers</div> }))
vi.mock("@/components/admin/admin-connectors", () => ({ AdminConnectors: () => <div data-testid="panel">AdminConnectors</div> }))
vi.mock("@/components/admin/admin-audit", () => ({ AdminAudit: () => <div data-testid="panel">AdminAudit</div> }))
vi.mock("@/components/admin/admin-conversations", () => ({ AdminConversations: () => <div data-testid="panel">AdminConversations</div> }))
vi.mock("@/components/admin/admin-storage", () => ({ AdminStorage: () => <div data-testid="panel">AdminStorage</div> }))
vi.mock("@/components/admin/admin-models", () => ({ AdminModels: () => <div data-testid="panel">AdminModels</div> }))
vi.mock("@/components/admin/admin-health", () => ({ AdminHealth: () => <div data-testid="panel">AdminHealth</div> }))
vi.mock("@/components/admin/admin-security", () => ({ AdminSecurity: () => <div data-testid="panel">AdminSecurity</div> }))
vi.mock("@/components/admin/admin-api-keys", () => ({ AdminApiKeys: () => <div data-testid="panel">AdminApiKeys</div> }))
vi.mock("@/components/admin/admin-agents", () => ({ AdminAgents: () => <div data-testid="panel">AdminAgents</div> }))
vi.mock("@/components/admin/admin-knowledge-bases", () => ({ AdminKnowledgeBases: () => <div data-testid="panel">AdminKnowledgeBases</div> }))
vi.mock("@/components/admin/admin-content", () => ({ AdminContent: () => <div data-testid="panel">AdminContent</div> }))
vi.mock("@/components/admin/admin-analytics", () => ({ AdminAnalytics: () => <div data-testid="panel">AdminAnalytics</div> }))
vi.mock("@/components/admin/admin-asset-usage", () => ({ AdminAssetUsage: () => <div data-testid="panel">AdminAssetUsage</div> }))
vi.mock("@/components/admin/admin-mcp-hub", () => ({ AdminMcpHub: () => <div data-testid="panel">AdminMcpHub</div> }))
vi.mock("@/components/admin/admin-tools", () => ({ AdminTools: () => <div data-testid="panel">AdminTools</div> }))
vi.mock("@/components/admin/admin-workflows", () => ({ AdminWorkflows: () => <div data-testid="panel">AdminWorkflows</div> }))
vi.mock("@/components/admin/admin-organizations", () => ({ AdminOrganizations: () => <div data-testid="panel">AdminOrganizations</div> }))
vi.mock("@/components/admin/admin-skills", () => ({ AdminSkills: () => <div data-testid="panel">AdminSkills</div> }))
vi.mock("@/components/admin/admin-eval", () => ({ AdminEval: () => <div data-testid="panel">AdminEval</div> }))
vi.mock("@/components/admin/admin-credentials", () => ({ AdminCredentials: () => <div data-testid="panel">AdminCredentials</div> }))
vi.mock("@/components/admin/admin-reviews", () => ({ AdminReviews: () => <div data-testid="panel">AdminReviews</div> }))
vi.mock("@/components/admin/admin-schedules", () => ({ AdminSchedules: () => <div data-testid="panel">AdminSchedules</div> }))
vi.mock("@/components/admin/admin-notifications", () => ({ AdminNotifications: () => <div data-testid="panel">AdminNotifications</div> }))
vi.mock("@/components/admin/admin-traces", () => ({ AdminTraces: () => <div data-testid="panel">AdminTraces</div> }))
vi.mock("@/components/admin/admin-hooks", () => ({ AdminHooks: () => <div data-testid="panel">AdminHooks</div> }))
vi.mock("@/components/admin/admin-packages", () => ({ AdminPackages: () => <div data-testid="panel">AdminPackages</div> }))
vi.mock("@/components/admin/admin-market", () => ({ AdminMarket: () => <div data-testid="panel">AdminMarket</div> }))
vi.mock("@/components/admin/admin-billing-plans", () => ({ AdminBillingPlans: () => <div data-testid="panel">AdminBillingPlans</div> }))
vi.mock("@/components/admin/admin-billing-subscriptions", () => ({ AdminBillingSubscriptions: () => <div data-testid="panel">AdminBillingSubscriptions</div> }))
vi.mock("@/components/identity/identity-providers-manager", () => ({ IdentityProvidersManager: () => <div data-testid="panel">IdentityProvidersManager</div> }))
vi.mock("@/components/embed/embed-keys-manager", () => ({ EmbedKeysManager: () => <div data-testid="panel">EmbedKeysManager</div> }))

function show(query: string) {
  nav.params = new URLSearchParams(query)
  render(
    <NextIntlClientProvider locale="en" messages={{ admin }} timeZone="UTC">
      <AdminPanelPage />
    </NextIntlClientProvider>,
  )
}

afterEach(cleanup)

describe("Admin panel tab from the URL", () => {
  it("shows the tab the query names", () => {
    show("tab=identityProviders")
    expect(screen.getByTestId("panel").textContent).toBe("IdentityProvidersManager")
  })

  it("falls back to the overview for a tab it does not know", () => {
    for (const query of ["tab=identity-providers", "tab=nope", "tab="]) {
      show(query)
      expect(screen.getByTestId("panel").textContent).toBe("AdminOverview")
      cleanup()
    }
  })
})

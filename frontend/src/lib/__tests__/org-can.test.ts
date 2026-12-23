import { describe, expect, it } from "vitest"

import { orgCan, type UserOrg } from "@/lib/api"
import { permissionKey } from "@/components/settings/org-structure"

function org(overrides: Partial<UserOrg>): UserOrg {
  return {
    id: "o",
    name: "Acme",
    slug: "acme",
    description: null,
    icon: null,
    owner_id: "u",
    is_active: true,
    member_count: 1,
    created_at: "",
    role: "member",
    review_agents: false,
    review_connectors: false,
    review_kbs: false,
    review_mcp_servers: false,
    review_workflows: false,
    review_skills: false,
    ...overrides,
  }
}

describe("orgCan", () => {
  it("reads the permissions the server sent", () => {
    const auditor = org({ role: "member", permissions: ["audit.read"] })
    expect(orgCan(auditor, "audit.read")).toBe(true)
    expect(orgCan(auditor, "resources.publish")).toBe(false)
    expect(orgCan(auditor, "members.manage")).toBe(false)
  })

  it("falls back to the built-in role when the server sent none", () => {
    expect(orgCan(org({ role: "admin" }), "members.manage")).toBe(true)
    expect(orgCan(org({ role: "member" }), "members.manage")).toBe(false)
    expect(orgCan(org({ role: "member" }), "resources.publish")).toBe(true)
  })
})

describe("permissionKey", () => {
  it("turns a point into its message key", () => {
    expect(permissionKey("identity_providers.manage")).toBe("perm_identity_providers__manage")
  })
})

describe("the group, workspace and directory points", () => {
  it("are labelled and are not a plain member's", async () => {
    const messages: Record<string, unknown> = (await import("../../../messages/en/organizations.json")).default
    for (const point of ["groups.manage", "workspaces.manage", "directory_sync.manage"] as const) {
      expect(messages[permissionKey(point)]).toBeTruthy()
      expect(orgCan(org({ role: "member" }), point)).toBe(false)
      expect(orgCan(org({ role: "admin" }), point)).toBe(true)
    }
  })
})

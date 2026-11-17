import { describe, expect, it } from "vitest"

import { copyTargets } from "@/components/agents/copy-to-org-dialog"
import type { UserOrg } from "@/lib/api"
import { MARKET_ORG_ID } from "@/lib/constants"
import type { AgentResponse } from "@/types/agent"

const org = (id: string, extra: Partial<UserOrg> = {}): UserOrg =>
  ({ id, name: id, role: "member", ...extra }) as UserOrg

describe("copyTargets", () => {
  it("leaves out the Market, the agent's own organization and those without the publish permission", () => {
    const agent = { org_id: "a" } as AgentResponse
    const orgs = [
      org(MARKET_ORG_ID),
      org("a"),
      org("b"),
      org("c", { permissions: ["members.manage"] } as Partial<UserOrg>),
      org("d", { permissions: ["resources.publish"] } as Partial<UserOrg>),
    ]
    expect(copyTargets(orgs, agent).map((o) => o.id)).toEqual(["b", "d"])
  })
})

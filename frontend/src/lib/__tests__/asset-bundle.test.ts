import { describe, expect, it } from "vitest"

import {
  type AssetBundleFile,
  MAX_BUNDLE_MB,
  bundleFileName,
  bundleForDownload,
  bundleNeedsLabelKey,
  bundleTypeLabelKey,
  bundleWarningKey,
  importedAssetHref,
  isBundleTooLarge,
  reviewFieldLabelKey,
} from "@/lib/asset-bundle"
import messages from "../../../messages/en/assetBundle.json"

describe("bundleFileName", () => {
  it("is the agent's name as a slug, with the day", () => {
    expect(bundleFileName("Refund Helper #2", new Date("2026-11-17T08:00:00Z"))).toBe(
      "agent-bundle-refund-helper-2-20261117.json",
    )
  })

  it("still names a file when the agent's name has no ASCII letters", () => {
    expect(bundleFileName("退款助手", new Date("2026-11-17T08:00:00Z"))).toBe("agent-bundle-agent-20261117.json")
  })
})

describe("isBundleTooLarge", () => {
  it("allows a file of exactly the limit and refuses one byte more", () => {
    const limit = MAX_BUNDLE_MB * 1024 * 1024
    expect(isBundleTooLarge(limit)).toBe(false)
    expect(isBundleTooLarge(limit + 1)).toBe(true)
  })
})

describe("labels", () => {
  it("every asset type and every thing to configure the server names has a message", () => {
    for (const type of ["agent", "skill", "workflow", "connector", "mcp_server", "knowledge_base"]) {
      const key = bundleTypeLabelKey(type)
      expect(key).not.toBeNull()
      expect(messages).toHaveProperty(key as string)
    }
    for (const name of ["credentials", "db_config", "base_url", "actions", "env", "headers", "url", "args", "documents", "steps", "working_dir", "model", "sandbox", "channels"]) {
      const key = bundleNeedsLabelKey(name)
      expect(key).not.toBeNull()
      expect(messages).toHaveProperty(key as string)
    }
  })

  it("a name this build does not know has no label", () => {
    expect(bundleNeedsLabelKey("something_new")).toBeNull()
    expect(bundleTypeLabelKey("channel")).toBeNull()
  })
})

describe("importedAssetHref", () => {
  it("opens each asset where it is configured", () => {
    expect(importedAssetHref({ type: "agent", id: "a1" })).toBe("/agents/a1")
    expect(importedAssetHref({ type: "connector", id: "c1" })).toBe("/connectors/c1")
    expect(importedAssetHref({ type: "knowledge_base", id: "k1" })).toBe("/kb/k1")
    expect(importedAssetHref({ type: "mcp_server", id: "m1" })).toBe("/tools")
  })
})

describe("bundleForDownload", () => {
  it("leaves the review list out of the saved file and keeps everything else", () => {
    const bundle: AssetBundleFile = {
      format: "fim-one-asset-bundle",
      version: 1,
      agent: { name: "Helper" },
      omitted: [],
      skills: [{ name: "SK" }],
      review: [{ type: "skill", name: "SK", field: "script" }],
    }
    const file = bundleForDownload(bundle)
    expect(file).not.toHaveProperty("review")
    expect(file).toEqual({
      format: "fim-one-asset-bundle",
      version: 1,
      agent: { name: "Helper" },
      omitted: [],
      skills: [{ name: "SK" }],
    })
    expect(bundle).toHaveProperty("review")
  })
})

describe("import notes", () => {
  it("each known code has a message, and a missing name picks the nameless one", () => {
    const named = bundleWarningKey({ code: "skill_reference_missing", args: { skill: "s", type: "agent", name: "A" } })
    const nameless = bundleWarningKey({ code: "skill_reference_missing", args: { skill: "s", type: "agent", name: "" } })
    const workflow = bundleWarningKey({ code: "workflow_reference_unresolved", args: { workflow: "w", node: "n", type: "connector" } })
    expect(named).toBe("warningSkillReferenceMissing")
    expect(nameless).toBe("warningSkillReferenceMissingUnnamed")
    const switchedOff = bundleWarningKey({ code: "workflow_reference_not_enabled", args: { workflow: "w", node: "n", type: "mcp_server" } })
    expect(workflow).toBe("warningWorkflowReferenceUnresolved")
    expect(switchedOff).toBe("warningWorkflowReferenceNotEnabled")
    for (const key of [named, nameless, workflow, switchedOff]) expect(messages).toHaveProperty(key)
  })

  it("an unknown code falls back to the generic message", () => {
    expect(bundleWarningKey({ code: "something_new", args: {} })).toBe("warningOther")
    expect(messages).toHaveProperty("warningOther")
  })
})

describe("review fields", () => {
  it("every field the server names has a label", () => {
    for (const field of ["instructions", "content", "script"]) {
      const key = reviewFieldLabelKey(field)
      expect(key).not.toBeNull()
      expect(messages).toHaveProperty(key as string)
    }
    expect(reviewFieldLabelKey("other")).toBeNull()
  })
})

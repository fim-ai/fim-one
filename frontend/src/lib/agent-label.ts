/**
 * An agent's name as a reader is shown it. The AI builder's own agents are
 * stored under internal names (`__builder_connector_<id>`).
 */
export function agentLabel(name: string | null, builder: string): string {
  if (!name) return ""
  return name.startsWith("__builder_") ? builder : name
}

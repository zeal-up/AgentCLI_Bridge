export const AGENTS = ['codex', 'claude'] as const;
export type AgentKey = typeof AGENTS[number];

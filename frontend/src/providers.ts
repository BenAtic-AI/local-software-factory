import type { ProjectConfig, ProviderId } from "./types";

export const providerLabels: Record<ProviderId, string> = {
  copilot: "GitHub Copilot",
  codex: "ChatGPT subscription (Codex)",
};

export function projectProvider(config: ProjectConfig): ProviderId {
  return config.model?.provider || "copilot";
}

export function loginCommand(provider: ProviderId): string {
  return `docker compose exec factory factory login --provider ${provider}`;
}

export function defaultModelLabel(provider: ProviderId): string {
  return provider === "codex" ? "Codex default" : "Account default";
}

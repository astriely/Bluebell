const consoleNames = {
  "claude-code": "Claude Code (VS Code)",
  dsh: "DeepSeek Harness",
};

export function defaultName(id, fallback) {
  return consoleNames[id] ?? fallback ?? id;
}

export function displayName(profiles, id, fallback) {
  return profiles[id]?.display_name || defaultName(id, fallback);
}

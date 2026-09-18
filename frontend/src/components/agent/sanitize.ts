const SECRET_KEYS = new Set([
  'api_key',
  'ssh_key',
  'ssh_password',
  'consul_token',
  'password',
  'token',
  'authorization',
  'codex_api_key',
  'secret',
  'form_draft',
]);

const ALLOWED_KEYS = new Set(['route', 'title', 'selected_ids', 'selected_label', 'public_status']);

export const MAX_SELECTED_LABEL_CHARS = 200;

export type SanitizedPageContext = {
  route?: string;
  title?: string;
  selected_ids?: Record<string, number | string>;
  selected_label?: string;
  public_status?: Record<string, string>;
};

export function sanitizePageContext(raw: Record<string, unknown> | null | undefined): SanitizedPageContext {
  if (!raw) return {};
  const cleaned: SanitizedPageContext = {};
  for (const [key, value] of Object.entries(raw)) {
    if (!ALLOWED_KEYS.has(key) || SECRET_KEYS.has(key.toLowerCase())) continue;
    if (key === 'selected_label') {
      const text = typeof value === 'string' ? value.trim() : '';
      if (!text) continue;
      cleaned.selected_label =
        text.length > MAX_SELECTED_LABEL_CHARS
          ? `${text.slice(0, MAX_SELECTED_LABEL_CHARS)}…`
          : text;
      continue;
    }
    if (key === 'selected_ids' && value && typeof value === 'object' && !Array.isArray(value)) {
      const ids: Record<string, number | string> = {};
      for (const [innerKey, innerValue] of Object.entries(value as Record<string, unknown>)) {
        if (SECRET_KEYS.has(innerKey.toLowerCase())) continue;
        if (typeof innerValue === 'number' || typeof innerValue === 'string') {
          ids[innerKey] = innerValue;
        }
      }
      cleaned.selected_ids = ids;
      continue;
    }
    if (key === 'public_status' && value && typeof value === 'object' && !Array.isArray(value)) {
      const status: Record<string, string> = {};
      for (const [innerKey, innerValue] of Object.entries(value as Record<string, unknown>)) {
        if (SECRET_KEYS.has(innerKey.toLowerCase())) continue;
        if (innerValue != null) status[innerKey] = String(innerValue);
      }
      cleaned.public_status = status;
      continue;
    }
    if ((key === 'route' || key === 'title') && typeof value === 'string') {
      cleaned[key] = value;
    }
  }
  return cleaned;
}

export function sanitizeFormDraft(raw: Record<string, unknown> | null | undefined): Record<string, unknown> | null {
  if (!raw) return null;
  const cleaned: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (SECRET_KEYS.has(key.toLowerCase())) continue;
    cleaned[key] = value;
  }
  return cleaned;
}

export type AgentLayoutMode = 'split' | 'overlay' | 'hidden';

export function getAgentLayoutMode(isOpen: boolean, viewportWidth: number): AgentLayoutMode {
  if (!isOpen) return 'hidden';
  return viewportWidth >= 1024 ? 'split' : 'overlay';
}

export function shouldBlockRepeatConfirm(pendingKey: string | null, nextKey: string): boolean {
  return pendingKey === nextKey;
}

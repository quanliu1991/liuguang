import { describe, expect, it } from 'vitest';
import { getAgentLayoutMode, sanitizePageContext, shouldBlockRepeatConfirm } from './sanitize';

describe('sanitizePageContext', () => {
  it('keeps route and selected ids and drops secrets', () => {
    const result = sanitizePageContext({
      route: '/servers',
      selected_ids: { server_id: 3, ssh_password: 'nope' },
      ssh_password: 'hidden',
      form_draft: { api_key: 'sk' },
      title: '服务器管理',
    });
    expect(result).toEqual({
      route: '/servers',
      title: '服务器管理',
      selected_ids: { server_id: 3 },
    });
  });
});

describe('getAgentLayoutMode', () => {
  it('uses split on desktop and overlay on small screens', () => {
    expect(getAgentLayoutMode(false, 1440)).toBe('hidden');
    expect(getAgentLayoutMode(true, 1440)).toBe('split');
    expect(getAgentLayoutMode(true, 800)).toBe('overlay');
  });
});

describe('shouldBlockRepeatConfirm', () => {
  it('blocks duplicate confirm clicks with the same key', () => {
    expect(shouldBlockRepeatConfirm('action-1:ui-1', 'action-1:ui-1')).toBe(true);
    expect(shouldBlockRepeatConfirm(null, 'action-1:ui-1')).toBe(false);
  });
});

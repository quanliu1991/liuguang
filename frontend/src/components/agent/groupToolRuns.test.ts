import { describe, expect, it } from 'vitest';
import { groupToolRuns } from './groupToolRuns';
import type { AgentEvent } from '../../types';

function event(id: number, eventType: string, payload: Record<string, unknown> = {}): AgentEvent {
  return {
    id,
    conversation_id: 1,
    event_type: eventType,
    payload,
    created_at: null,
  };
}

describe('groupToolRuns', () => {
  it('folds a burst of tool calls into one group and pairs start with completion', () => {
    const items = groupToolRuns([
      event(1, 'user.message', { content: '看看服务器' }),
      event(2, 'tool.started', { tool_name: 'list_servers' }),
      event(3, 'tool.completed', { tool_name: 'list_servers', result: [{ id: 1 }] }),
      event(4, 'tool.started', { tool_name: 'list_models' }),
      event(5, 'tool.completed', { tool_name: 'list_models', result: [] }),
      event(6, 'message.completed', { text: '有 1 台' }),
    ]);

    expect(items.map((item) => item.kind)).toEqual(['event', 'tools', 'event']);
    const tools = items[1];
    if (tools.kind !== 'tools') throw new Error('expected tool group');
    expect(tools.runs).toEqual([
      { key: '3', toolName: 'list_servers', done: true, result: [{ id: 1 }] },
      { key: '5', toolName: 'list_models', done: true, result: [] },
    ]);
  });

  it('starts a new group when a message sits between tool calls', () => {
    const items = groupToolRuns([
      event(1, 'tool.completed', { tool_name: 'list_servers', result: [] }),
      event(2, 'message.completed', { text: '先看服务器' }),
      event(3, 'tool.completed', { tool_name: 'list_models', result: [] }),
    ]);
    expect(items.filter((item) => item.kind === 'tools')).toHaveLength(2);
  });
});

import { describe, expect, it } from 'vitest';
import { collapseActionEvents } from './collapseActionEvents';
import type { AgentEvent } from '../../types';

function event(id: number, eventType: string, payload: Record<string, unknown>): AgentEvent {
  return {
    id,
    conversation_id: 1,
    event_type: eventType,
    payload,
    created_at: null,
  };
}

describe('collapseActionEvents', () => {
  it('keeps the latest status where the proposal first appeared', () => {
    const collapsed = collapseActionEvents([
      event(1, 'user.message', { content: '部署' }),
      event(2, 'action.proposed', { id: 9, action_type: 'deploy', status: 'proposed' }),
      event(3, 'message.completed', { text: '请确认' }),
      event(4, 'action.status', { id: 9, action_type: 'deploy', status: 'succeeded' }),
    ]);

    expect(collapsed.map((item) => item.id)).toEqual([1, 4, 3]);
    expect(collapsed[1].payload.status).toBe('succeeded');
  });
});

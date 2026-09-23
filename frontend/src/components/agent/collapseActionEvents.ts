import type { AgentEvent } from '../../types';

function isActionEvent(event: AgentEvent): boolean {
  return event.event_type === 'action.proposed' || event.event_type === 'action.status';
}

function actionIdOf(event: AgentEvent): number {
  return Number(event.payload.id);
}

/** 同一次操作只保留最新状态，并留在第一次出现的位置。
 *  否则中间对话会继续渲染最初的 action.proposed，确认后按钮还在。 */
export function collapseActionEvents(events: AgentEvent[]): AgentEvent[] {
  const latest = new Map<number, AgentEvent>();
  for (const event of events) {
    if (!isActionEvent(event)) continue;
    const actionId = actionIdOf(event);
    const prev = latest.get(actionId);
    if (!prev || event.id >= prev.id) latest.set(actionId, event);
  }

  const emitted = new Set<number>();
  const output: AgentEvent[] = [];
  for (const event of events) {
    if (!isActionEvent(event)) {
      output.push(event);
      continue;
    }
    const actionId = actionIdOf(event);
    if (emitted.has(actionId)) continue;
    emitted.add(actionId);
    output.push(latest.get(actionId) ?? event);
  }
  return output;
}

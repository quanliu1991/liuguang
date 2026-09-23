import type { AgentEvent } from '../../types';

export type ToolRun = {
  key: string;
  toolName: string;
  done: boolean;
  result?: unknown;
};

export type ToolRunGroup = {
  kind: 'tools';
  key: string;
  runs: ToolRun[];
};

export type StreamItem =
  | { kind: 'event'; event: AgentEvent }
  | ToolRunGroup;

function isToolEvent(event: AgentEvent): boolean {
  return event.event_type === 'tool.started' || event.event_type === 'tool.completed';
}

function toolNameOf(event: AgentEvent): string {
  const name = event.payload.tool_name;
  return typeof name === 'string' && name ? name : 'tool';
}

function toRuns(events: AgentEvent[]): ToolRun[] {
  const runs: ToolRun[] = [];
  for (const event of events) {
    const toolName = toolNameOf(event);
    if (event.event_type === 'tool.started') {
      runs.push({ key: String(event.id), toolName, done: false });
      continue;
    }
    const pending = [...runs].reverse().find((run) => run.toolName === toolName && !run.done);
    if (pending) {
      pending.key = String(event.id);
      pending.done = true;
      pending.result = event.payload.result;
      continue;
    }
    runs.push({
      key: String(event.id),
      toolName,
      done: true,
      result: event.payload.result,
    });
  }
  return runs;
}

/** 连续的 tool.started / tool.completed 收成一组，中间的消息会把组切开。 */
export function groupToolRuns(events: AgentEvent[]): StreamItem[] {
  const items: StreamItem[] = [];
  let buffer: AgentEvent[] = [];

  const flush = () => {
    if (buffer.length === 0) return;
    const runs = toRuns(buffer);
    if (runs.length > 0) {
      items.push({ kind: 'tools', key: `tools-${buffer[0].id}`, runs });
    }
    buffer = [];
  };

  for (const event of events) {
    if (isToolEvent(event)) {
      buffer.push(event);
      continue;
    }
    flush();
    items.push({ kind: 'event', event });
  }
  flush();
  return items;
}

import { useState } from 'react';
import ActionCard from './ActionCard';
import MarkdownMessage from './MarkdownMessage';
import ProgressCard from './ProgressCard';
import ToolRunGroup from './ToolRunGroup';
import { collapseActionEvents } from './collapseActionEvents';
import { groupToolRuns } from './groupToolRuns';
import type { AgentAction, AgentEvent } from '../../types';

const VISIBLE_EVENT_COUNT = 40;

function asAction(payload: Record<string, unknown>): AgentAction | null {
  if (typeof payload.id !== 'number' || typeof payload.action_type !== 'string') {
    return null;
  }
  return payload as unknown as AgentAction;
}

/** 把 message.delta 流折叠成完整句：后端每个增量单独 append_event，
 * 逐条渲染会产出 N 个碎气泡，且 completed 全文再现一次造成视觉重复。
 *  连续 delta 合并为一个气泡；同一 turn 出现 completed 时丢弃其前的 delta。 */
function collapseDeltas(events: AgentEvent[]): AgentEvent[] {
  const out: AgentEvent[] = [];
  let deltaBuffer: AgentEvent | null = null;
  const flush = () => {
    if (deltaBuffer) {
      out.push(deltaBuffer);
      deltaBuffer = null;
    }
  };
  for (const event of events) {
    if (event.event_type === 'message.delta') {
      const text = String(event.payload.text || '');
      if (!text) continue;
      if (deltaBuffer) {
        deltaBuffer = {
          ...deltaBuffer,
          payload: { ...deltaBuffer.payload, text: String(deltaBuffer.payload.text || '') + text },
        };
      } else {
        deltaBuffer = { ...event, payload: { ...event.payload, text } };
      }
      continue;
    }
    if (event.event_type === 'message.completed') {
      // completed 是全文：其前的 delta 是同一句话的碎片，直接丢弃
      deltaBuffer = null;
      out.push(event);
      continue;
    }
    flush();
    out.push(event);
  }
  flush();
  return out;
}

/** 同一部署只保留最新一条进度，避免每一步一张卡片，也避免 0% 的旧事件盖住失败结果。 */
function latestProgressOnly(events: AgentEvent[]): AgentEvent[] {
  const lastIndex = new Map<string, number>();
  events.forEach((event, index) => {
    if (event.event_type !== 'deployment.progress') return;
    const deployId = event.payload.deployment_id;
    lastIndex.set(deployId == null ? `event-${event.id}` : String(deployId), index);
  });
  return events.filter((event, index) => {
    if (event.event_type !== 'deployment.progress') return true;
    const deployId = event.payload.deployment_id;
    const key = deployId == null ? `event-${event.id}` : String(deployId);
    return lastIndex.get(key) === index;
  });
}

export default function EventStream({ events }: { events: AgentEvent[] }) {
  const anchorId = events[0]?.id ?? 0;
  const [shownAnchor, setShownAnchor] = useState(anchorId);
  const [showAll, setShowAll] = useState(false);
  if (shownAnchor !== anchorId) {
    setShownAnchor(anchorId);
    setShowAll(false);
  }
  const collapsed = groupToolRuns(latestProgressOnly(collapseDeltas(collapseActionEvents(events))));
  const hiddenCount = showAll ? 0 : Math.max(0, collapsed.length - VISIBLE_EVENT_COUNT);
  const visible = hiddenCount > 0 ? collapsed.slice(-VISIBLE_EVENT_COUNT) : collapsed;
  return (
    <div className="flex flex-col gap-3">
      {hiddenCount > 0 && (
        <button
          type="button"
          className="self-center rounded-full border border-border px-3 py-1 text-xs text-text-secondary"
          onClick={() => setShowAll(true)}
        >
          更早的 {hiddenCount} 条
        </button>
      )}
      {visible.map((item) => {
        if (item.kind === 'tools') {
          return <ToolRunGroup key={item.key} runs={item.runs} />;
        }
        const event = item.event;
        if (event.event_type === 'message.delta') {
          const text = String(event.payload.text || '');
          if (!text) return null;
          return (
            <div key={event.id} className="rounded-2xl bg-primary/[0.06] px-4 py-3 text-sm text-text-primary whitespace-pre-wrap">
              {text}
            </div>
          );
        }
        if (event.event_type === 'message.completed') {
          const text = String(event.payload.text || '');
          if (!text) return null;
          return (
            <div key={event.id} className="rounded-2xl bg-primary/[0.06] px-4 py-3">
              <MarkdownMessage content={text} />
            </div>
          );
        }
        if (event.event_type === 'user.message' || event.event_type === 'turn.started') {
          const text = String(event.payload.content || '');
          if (!text) return null;
          return (
            <div key={event.id} className="self-end max-w-[80%] rounded-2xl bg-[var(--bg-muted)] px-4 py-3 text-sm text-text-primary">
              {text}
            </div>
          );
        }
        if (event.event_type === 'action.proposed' || event.event_type === 'action.status') {
          const action = asAction(event.payload);
          if (!action) return null;
          return <ActionCard key={event.id} action={action} />;
        }
        if (event.event_type === 'deployment.progress') {
          return (
            <ProgressCard
              key={event.id}
              percent={Number(event.payload.percent || 0)}
              message={String(event.payload.message || '')}
              status={String(event.payload.status || '')}
            />
          );
        }
        if (event.event_type === 'turn.failed') {
          return (
            <div key={event.id} className="rounded-2xl bg-red-50 px-4 py-3 text-sm text-red-600">
              {String(event.payload.error || '智能体回合失败，可重试')}
            </div>
          );
        }
        return null;
      })}
    </div>
  );
}

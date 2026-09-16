import ActionCard from './ActionCard';
import MarkdownMessage from './MarkdownMessage';
import ProgressCard from './ProgressCard';
import QueryResultCard from './QueryResultCard';
import type { AgentAction, AgentEvent } from '../../types';

function asAction(payload: Record<string, unknown>): AgentAction | null {
  if (typeof payload.id !== 'number' || typeof payload.action_type !== 'string') {
    return null;
  }
  return payload as unknown as AgentAction;
}

export default function EventStream({ events }: { events: AgentEvent[] }) {
  return (
    <div className="flex flex-col gap-3">
      {events.map((event) => {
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
            <div key={event.id} className="self-end rounded-2xl bg-white px-4 py-3 text-sm text-text-primary shadow-card">
              {text}
            </div>
          );
        }
        if (event.event_type === 'tool.completed') {
          return (
            <QueryResultCard
              key={event.id}
              toolName={String(event.payload.tool_name || 'tool')}
              result={event.payload.result}
            />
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

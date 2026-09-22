import { useEffect, useMemo, useRef } from 'react';
import { Bot, Plus, Trash2, X } from 'lucide-react';
import { Button, Drawer, Popconfirm, Select, Spin } from 'antd';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import {
  createAgentConversation,
  deleteAgentConversation,
  getAgentConversations,
  getAgentConversation,
  getAgentEvents,
  getAgentStreamUrl,
} from '../../api';
import { getAgentLayoutMode } from './sanitize';
import { useAgentRouteContext } from './useAgentPageContext';
import Composer from './Composer';
import EventStream from './EventStream';
import PanelResizeHandle from './PanelResizeHandle';
import type { AgentEvent } from '../../types';

function latestActionEvents(events: AgentEvent[]): AgentEvent[] {
  const latestAction = new Map<number, AgentEvent>();
  const output: AgentEvent[] = [];
  for (const event of events) {
    if (event.event_type === 'action.proposed' || event.event_type === 'action.status') {
      const actionId = Number(event.payload.id);
      latestAction.set(actionId, event);
      continue;
    }
    output.push(event);
  }
  return [...output, ...latestAction.values()].sort((a, b) => a.id - b.id);
}

export default function AgentPanel() {
  useAgentRouteContext();
  const open = useAgentPanelStore((state) => state.open);
  const viewportWidth = useAgentPanelStore((state) => state.viewportWidth);
  const panelWidth = useAgentPanelStore((state) => state.panelWidth);
  const conversations = useAgentPanelStore((state) => state.conversations);
  const conversationId = useAgentPanelStore((state) => state.conversationId);
  const events = useAgentPanelStore((state) => state.events);
  const error = useAgentPanelStore((state) => state.error);
  const lastEventId = useAgentPanelStore((state) => state.lastEventId);
  const sending = useAgentPanelStore((state) => state.sending);
  const setOpen = useAgentPanelStore((state) => state.setOpen);
  const setViewportWidth = useAgentPanelStore((state) => state.setViewportWidth);
  const setConversations = useAgentPanelStore((state) => state.setConversations);
  const setConversationId = useAgentPanelStore((state) => state.setConversationId);
  const resetEvents = useAgentPanelStore((state) => state.resetEvents);
  const appendEvents = useAgentPanelStore((state) => state.appendEvents);
  const setError = useAgentPanelStore((state) => state.setError);
  const mode = getAgentLayoutMode(open, viewportWidth);
  const visibleEvents = useMemo(() => latestActionEvents(events), [events]);

  useEffect(() => {
    const onResize = () => setViewportWidth(window.innerWidth);
    onResize();
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [setViewportWidth]);

  useEffect(() => {
    let cancelled = false;
    void getAgentConversations()
      .then(async (res) => {
        if (cancelled) return;
        const items = res.data as typeof conversations;
        setConversations(items);
        if (!conversationId) {
          if (items.length) {
            setConversationId(items[0].id);
          } else {
            const created = await createAgentConversation('智能体会话');
            if (cancelled) return;
            setConversations([created.data, ...items]);
            setConversationId(created.data.id);
          }
        }
      })
      .catch(() => {
        if (!cancelled) setError('无法加载智能体会话');
      });
    return () => {
      cancelled = true;
    };
  }, [conversationId, setConversationId, setConversations, setError]);

  const lastEventIdRef = useRef(0);
  lastEventIdRef.current = lastEventId;

  useEffect(() => {
    if (!conversationId) return undefined;
    let cancelled = false;
    let source: EventSource | null = null;
    let reconnectTimer: number | undefined;
    let flushTimer: number | undefined;
    const queued: AgentEvent[] = [];
    // 指数退避重连：固定 1.2s 重连在服务端长时间不可用时产生连接风暴
    let backoffMs = 1200;
    const maxBackoffMs = 30000;

    const flushQueued = () => {
      flushTimer = undefined;
      if (cancelled || queued.length === 0) return;
      appendEvents(queued.splice(0));
    };

    const enqueue = (event: AgentEvent) => {
      if (typeof event.id === 'number') {
        lastEventIdRef.current = Math.max(lastEventIdRef.current, event.id);
      }
      queued.push(event);
      if (flushTimer == null) {
        flushTimer = window.setTimeout(flushQueued, 80);
      }
    };

    const pollOnce = () => {
      void getAgentEvents(conversationId, lastEventIdRef.current)
        .then((res) => {
          if (!cancelled) appendEvents(res.data || []);
        })
        .catch(() => undefined);
    };

    const connect = () => {
      if (cancelled) return;
      source?.close();
      source = new EventSource(getAgentStreamUrl(conversationId, lastEventIdRef.current));
      source.onopen = () => {
        backoffMs = 1200;
      };
      source.onmessage = (message) => {
        try {
          enqueue(JSON.parse(message.data) as AgentEvent);
        } catch {
          setError('智能体事件解析失败');
        }
      };
      source.onerror = () => {
        source?.close();
        source = null;
        pollOnce();
        if (!cancelled) {
          reconnectTimer = window.setTimeout(connect, backoffMs);
          backoffMs = Math.min(backoffMs * 2, maxBackoffMs);
        }
      };
    };

    // 先拉完整历史再开 SSE。若 after_id 还是 0，服务端会把几百条事件逐条推过来，
    // 每条都触发一次整表重绘，页面会弹出“无响应”。
    void getAgentConversation(conversationId)
      .then((res) => {
        if (cancelled) return;
        const history = (res.data.events || []) as AgentEvent[];
        resetEvents(history);
        const lastId = history.length ? history[history.length - 1].id : 0;
        lastEventIdRef.current = lastId;
        connect();
      })
      .catch(() => {
        if (!cancelled) setError('无法加载对话记录');
      });

    return () => {
      cancelled = true;
      if (reconnectTimer) window.clearTimeout(reconnectTimer);
      if (flushTimer) window.clearTimeout(flushTimer);
      source?.close();
    };
  }, [appendEvents, conversationId, resetEvents, setError]);

  const handleNewConversation = async () => {
    try {
      const created = await createAgentConversation('新对话');
      setConversations([created.data, ...conversations]);
      setConversationId(created.data.id);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建对话失败');
    }
  };

  const handleDeleteConversation = async () => {
    if (!conversationId || sending) return;
    const currentId = conversationId;
    try {
      await deleteAgentConversation(currentId);
      const remaining = conversations.filter((item) => item.id !== currentId);
      if (remaining.length) {
        setConversations(remaining);
        setConversationId(remaining[0].id);
      } else {
        const created = await createAgentConversation('新对话');
        setConversations([created.data]);
        setConversationId(created.data.id);
      }
      setError(null);
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      setError(typeof detail === 'string' && detail ? detail : '删除对话失败');
    }
  };

  const panel = (
    <div className="flex h-full flex-col bg-white/95 backdrop-blur-xl">
      <div className="flex items-center justify-between border-b border-border px-4 py-3">
        <div className="flex items-center gap-2 text-text-primary">
          <Bot size={18} />
          <span className="font-medium">智能体</span>
        </div>
        <div className="flex items-center gap-2">
          <Button size="small" icon={<Plus size={14} />} onClick={() => void handleNewConversation()} title="新对话" />
          <Popconfirm
            title="删除当前对话？"
            description="这条对话里的消息和操作记录会一并删除。"
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true }}
            onConfirm={() => void handleDeleteConversation()}
            disabled={!conversationId || sending}
          >
            <Button
              size="small"
              danger
              icon={<Trash2 size={14} />}
              disabled={!conversationId || sending}
              title="删除当前对话"
            />
          </Popconfirm>
          <Button size="small" type="text" icon={<X size={16} />} onClick={() => setOpen(false)} />
        </div>
      </div>
      <div className="border-b border-border px-3 py-2">
        <Select
          className="w-full"
          value={conversationId ?? undefined}
          onChange={(value) => setConversationId(value)}
          options={conversations.map((item) => ({ value: item.id, label: item.title }))}
          placeholder="加载会话中…"
        />
      </div>
      <div className="flex-1 overflow-auto p-4">
        {sending && <Spin className="mb-3" />}
        {error && <div className="mb-3 text-xs text-red-500">{error}</div>}
        <EventStream events={visibleEvents} />
      </div>
      <Composer />
    </div>
  );

  if (mode === 'overlay') {
    return (
      <Drawer
        open={open}
        onClose={() => setOpen(false)}
        width={panelWidth}
        closable={false}
        styles={{ body: { padding: 0, position: 'relative' } }}
      >
        <PanelResizeHandle side="left" />
        {panel}
      </Drawer>
    );
  }

  return (
    <aside
      className="fixed right-0 z-30 border-l border-border bg-white shadow-sidebar"
      style={{
        width: panelWidth,
        top: 72,
        height: 'calc(100% - 72px)',
        transform: mode === 'split' ? 'translateX(0)' : 'translateX(100%)',
        pointerEvents: mode === 'split' ? 'auto' : 'none',
        transition: mode === 'split' ? 'transform 200ms ease' : 'transform 200ms ease',
      }}
    >
      <PanelResizeHandle side="left" />
      {panel}
    </aside>
  );
}

export function AgentToggleButton() {
  const toggle = useAgentPanelStore((state) => state.toggle);
  const open = useAgentPanelStore((state) => state.open);
  return (
    <button
      type="button"
      onClick={toggle}
      className={`group relative flex h-10 items-center gap-2 rounded-full px-4 text-sm font-semibold transition-all duration-200 ${
        open
          ? 'bg-primary/[0.10] text-primary'
          : 'bg-gradient-to-r from-primary to-primary-light text-white shadow-md hover:shadow-lg hover:scale-[1.02] active:scale-[0.98]'
      }`}
      aria-label={open ? '收起智能体' : '打开智能体'}
      title={open ? '收起智能体' : '打开智能体'}
    >
      <Bot size={18} className={open ? '' : 'animate-pulse'} />
      <span>智能体</span>
      {!open && (
        <span className="absolute -top-1 -right-1 flex h-2.5 w-2.5">
          <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-primary-light opacity-75" />
          <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-primary" />
        </span>
      )}
    </button>
  );
}


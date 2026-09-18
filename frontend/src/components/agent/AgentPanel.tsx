import { useEffect, useMemo, useRef } from 'react';
import { Bot, Plus, X } from 'lucide-react';
import { Button, Drawer, Select, Spin } from 'antd';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import {
  createAgentConversation,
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

  useEffect(() => {
    if (!conversationId) return;
    let cancelled = false;
    void getAgentConversation(conversationId)
      .then((res) => {
        // 会话切换竞态守卫：慢响应晚到不能覆盖已切走的事件列表
        if (!cancelled) resetEvents(res.data.events || []);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [conversationId, resetEvents]);

  const lastEventIdRef = useRef(0);
  lastEventIdRef.current = lastEventId;

  useEffect(() => {
    if (!conversationId) return undefined;
    let cancelled = false;
    let source: EventSource | null = null;
    let reconnectTimer: number | undefined;
    // 指数退避重连：固定 1.2s 重连在服务端长时间不可用时产生连接风暴
    let backoffMs = 1200;
    const maxBackoffMs = 30000;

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
        backoffMs = 1200; // 连接成功后重置退避
      };
      source.onmessage = (message) => {
        try {
          const parsed = JSON.parse(message.data) as AgentEvent;
          appendEvents([parsed]);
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

    connect();
    return () => {
      cancelled = true;
      if (reconnectTimer) window.clearTimeout(reconnectTimer);
      source?.close();
    };
  }, [appendEvents, conversationId, setError]);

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

  const panel = (
    <div className="flex h-full flex-col bg-white/95 backdrop-blur-xl">
      <div className="flex items-center justify-between border-b border-border px-4 py-3">
        <div className="flex items-center gap-2 text-text-primary">
          <Bot size={18} />
          <span className="font-medium">智能体</span>
        </div>
        <div className="flex items-center gap-2">
          <Button size="small" icon={<Plus size={14} />} onClick={() => void handleNewConversation()} />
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


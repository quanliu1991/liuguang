import { create } from 'zustand';
import type { AgentConversation, AgentEvent, AgentMessage, AgentPageContext } from '../types';

export const AGENT_PANEL_WIDTH_STORAGE_KEY = 'liuguang-agent-panel-width';
export const AGENT_PANEL_OPEN_STORAGE_KEY = 'liuguang-agent-panel-open';
export const AGENT_PANEL_DEFAULT_WIDTH = 520;
export const AGENT_PANEL_MIN_WIDTH = 360;
export const AGENT_PANEL_MAX_WIDTH_RATIO = 0.6;

export function clampAgentPanelWidth(width: number, maxWidth?: number): number {
  const upper = maxWidth ?? (typeof window !== 'undefined' ? window.innerWidth * AGENT_PANEL_MAX_WIDTH_RATIO : 960);
  return Math.min(Math.max(width, AGENT_PANEL_MIN_WIDTH), upper);
}

function loadPanelWidth(): number {
  if (typeof window === 'undefined') return AGENT_PANEL_DEFAULT_WIDTH;
  const raw = window.localStorage.getItem(AGENT_PANEL_WIDTH_STORAGE_KEY);
  const parsed = raw ? Number(raw) : NaN;
  if (!Number.isFinite(parsed)) return AGENT_PANEL_DEFAULT_WIDTH;
  return clampAgentPanelWidth(parsed);
}

// 智能体是主功能：首次访问（无本地偏好）默认打开；
// 用户主动收起/打开后记住选择，下次访问沿用
function loadPanelOpen(): boolean {
  if (typeof window === 'undefined') return true;
  const raw = window.localStorage.getItem(AGENT_PANEL_OPEN_STORAGE_KEY);
  if (raw === '0') return false;
  if (raw === '1') return true;
  return true; // 默认打开
}

type AgentPanelState = {
  open: boolean;
  viewportWidth: number;
  panelWidth: number;
  panelResizing: boolean;
  conversations: AgentConversation[];
  conversationId: number | null;
  messages: AgentMessage[];
  events: AgentEvent[];
  sending: boolean;
  lastEventId: number;
  confirmingKey: string | null;
  pageContext: AgentPageContext;
  formDraft: Record<string, unknown> | null;
  error: string | null;
  setOpen: (open: boolean) => void;
  toggle: () => void;
  setViewportWidth: (width: number) => void;
  setPanelWidth: (width: number) => void;
  setPanelResizing: (resizing: boolean) => void;
  setConversations: (items: AgentConversation[]) => void;
  setConversationId: (id: number | null) => void;
  setMessages: (items: AgentMessage[]) => void;
  appendEvents: (items: AgentEvent[]) => void;
  resetEvents: (items?: AgentEvent[]) => void;
  setSending: (sending: boolean) => void;
  setConfirmingKey: (key: string | null) => void;
  setPageContext: (ctx: AgentPageContext) => void;
  setFormDraft: (draft: Record<string, unknown> | null) => void;
  setError: (error: string | null) => void;
};

export const useAgentPanelStore = create<AgentPanelState>((set) => ({
  open: loadPanelOpen(),
  viewportWidth: typeof window === 'undefined' ? 1440 : window.innerWidth,
  panelWidth: loadPanelWidth(),
  panelResizing: false,
  conversations: [],
  conversationId: null,
  messages: [],
  events: [],
  sending: false,
  lastEventId: 0,
  confirmingKey: null,
  pageContext: { route: '/' },
  formDraft: null,
  error: null,
  setOpen: (open) => {
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(AGENT_PANEL_OPEN_STORAGE_KEY, open ? '1' : '0');
    }
    set({ open });
  },
  toggle: () => {
    set((state) => {
      const next = !state.open;
      if (typeof window !== 'undefined') {
        window.localStorage.setItem(AGENT_PANEL_OPEN_STORAGE_KEY, next ? '1' : '0');
      }
      return { open: next };
    });
  },
  setViewportWidth: (viewportWidth) =>
    set((state) => ({
      viewportWidth,
      panelWidth: clampAgentPanelWidth(state.panelWidth),
    })),
  setPanelWidth: (panelWidth) => {
    const next = clampAgentPanelWidth(panelWidth);
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(AGENT_PANEL_WIDTH_STORAGE_KEY, String(next));
    }
    set({ panelWidth: next });
  },
  setPanelResizing: (panelResizing) => set({ panelResizing }),
  setConversations: (conversations) => set({ conversations }),
  setConversationId: (conversationId) => set({ conversationId, events: [], messages: [], lastEventId: 0 }),
  setMessages: (messages) => set({ messages }),
  appendEvents: (items) =>
    set((state) => {
      const merged = [...state.events];
      for (const item of items) {
        if (!merged.some((existing) => existing.id === item.id)) {
          merged.push(item);
        }
      }
      merged.sort((a, b) => a.id - b.id);
      return {
        events: merged,
        lastEventId: merged.length ? merged[merged.length - 1].id : state.lastEventId,
      };
    }),
  resetEvents: (items = []) =>
    set({
      events: items,
      lastEventId: items.length ? items[items.length - 1].id : 0,
    }),
  setSending: (sending) => set({ sending }),
  setConfirmingKey: (confirmingKey) => set({ confirmingKey }),
  setPageContext: (pageContext) => set({ pageContext }),
  setFormDraft: (formDraft) => set({ formDraft }),
  setError: (error) => set({ error }),
}));

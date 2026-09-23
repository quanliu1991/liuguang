import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button, Input, Tag } from 'antd';
import { AudioLines, MousePointerClick, Plus, Send } from 'lucide-react';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { getAgentEvents, sendAgentMessage } from '../../api';
import { rememberConversationTitle } from './conversation';
import { sanitizePageContext } from './sanitize';
import { clearAgentSelection } from './useAgentPageContext';
import type { AgentEvent } from '../../types';

async function waitForTurn(
  conversationId: number,
  afterId: number,
  onEvents: (events: AgentEvent[]) => void,
): Promise<void> {
  let cursor = afterId;
  for (let attempt = 0; attempt < 90; attempt += 1) {
    const res = await getAgentEvents(conversationId, cursor);
    const batch = (res.data || []) as AgentEvent[];
    if (batch.length) {
      onEvents(batch);
      cursor = batch[batch.length - 1].id;
      const done = batch.some(
        (event) => event.event_type === 'turn.completed' || event.event_type === 'turn.failed',
      );
      if (done) return;
    }
    await new Promise((resolve) => window.setTimeout(resolve, 500));
  }
}

export async function submitAgentMessage(raw: string): Promise<boolean> {
  const store = useAgentPanelStore.getState();
  const conversationId = store.conversationId;
  if (!conversationId) {
    store.setError('会话尚未就绪，请稍候再试或新建对话');
    return false;
  }
  const content = raw.trim();
  if (!content || store.sending) return false;

  const afterId = store.lastEventId;
  const safeContext = sanitizePageContext({ ...store.pageContext } as Record<string, unknown>);
  store.setSending(true);
  store.setError(null);
  try {
    const sent = await sendAgentMessage(conversationId, content, safeContext, store.formDraft);
    const title = sent.data?.title;
    if (typeof title === 'string' && title) {
      rememberConversationTitle(conversationId, title);
    }
    store.setFormDraft(null);
    await waitForTurn(conversationId, afterId, store.appendEvents);
    return true;
  } catch (error) {
    const message =
      error && typeof error === 'object' && 'response' in error
        ? String((error as { response?: { data?: { detail?: string } } }).response?.data?.detail || '')
        : '';
    store.setError(message || (error instanceof Error ? error.message : '发送失败'));
    return false;
  } finally {
    store.setSending(false);
  }
}

const dockLinks = [
  { to: '/deploy', label: '创建部署' },
  { to: '/status', label: '部署列表' },
  { to: '/twin', label: '算力孪生' },
  { to: '/servers', label: '服务器' },
];

function selectionLabel(safeContext: ReturnType<typeof sanitizePageContext>): string {
  if (safeContext.selected_label) return safeContext.selected_label;
  return Object.entries(safeContext.selected_ids || {})
    .map(([key, value]) => `${key}=${value}`)
    .join(', ');
}

export default function Composer({ variant = 'panel' }: { variant?: 'panel' | 'dock' }) {
  const [text, setText] = useState('');
  const conversationId = useAgentPanelStore((state) => state.conversationId);
  const sending = useAgentPanelStore((state) => state.sending);
  const pageContext = useAgentPanelStore((state) => state.pageContext);
  const formDraft = useAgentPanelStore((state) => state.formDraft);
  const safeContext = useMemo(
    () => sanitizePageContext({ ...pageContext } as Record<string, unknown>),
    [pageContext],
  );

  const navigate = useNavigate();
  const error = useAgentPanelStore((state) => state.error);
  const canSend = Boolean(conversationId) && Boolean(text.trim()) && !sending;

  const handleSend = async () => {
    const content = text.trim();
    if (!content || sending) return;
    setText('');
    const ok = await submitAgentMessage(content);
    if (!ok) setText((current) => (current.trim() ? current : content));
  };

  const hasSelection = Object.keys(safeContext.selected_ids || {}).length > 0;

  if (variant === 'dock') {
    return (
      <div className="mx-auto w-full max-w-[760px] px-6 pb-6">
        {error && <div className="mb-2 text-xs text-red-400">{error}</div>}
        {formDraft && (
          <div className="mb-2 text-xs text-text-secondary">已引用当前表单（不含密钥）</div>
        )}
        {hasSelection && (
          <div className="mb-2">
            <Tag
              icon={<MousePointerClick size={12} />}
              color="geekblue"
              closable
              className="!m-0"
              onClose={(e) => {
                e.preventDefault();
                clearAgentSelection();
              }}
            >
              {selectionLabel(safeContext)}
            </Tag>
          </div>
        )}
        <div
          className="rounded-2xl border px-4 pt-3 pb-2"
          style={{
            background: 'var(--composer-bg)',
            borderColor: 'rgba(91,140,255,0.28)',
            boxShadow: 'var(--composer-shadow)',
          }}
        >
          <textarea
            value={text}
            onChange={(event) => setText(event.target.value)}
            rows={2}
            placeholder="发消息，描述要处理的部署…"
            disabled={!conversationId || sending}
            className="w-full resize-none bg-transparent text-sm text-text-primary outline-none placeholder:text-[var(--text-muted)] disabled:opacity-60"
            onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                void handleSend();
              }
            }}
          />
          <div className="mt-1 flex items-center gap-1.5">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-secondary)]">
              <Plus size={16} />
            </span>
            {dockLinks.map((link) => (
              <button
                key={link.to}
                type="button"
                onClick={() => navigate(link.to)}
                className="rounded-full px-2.5 py-1 text-xs text-[var(--text-secondary)] transition-colors hover:bg-[var(--hover)]"
              >
                {link.label}
              </button>
            ))}
            <div className="ml-auto flex items-center gap-2">
              <span className="text-xs text-[var(--text-muted)]">Enter 发送</span>
              <button
                type="button"
                aria-label="发送"
                disabled={!canSend}
                onClick={() => void handleSend()}
                className="flex h-8 w-8 items-center justify-center rounded-full bg-primary text-white disabled:bg-[var(--hover-strong)] disabled:text-[var(--text-muted)]"
              >
                {sending ? <AudioLines size={14} /> : <Send size={14} />}
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="border-t border-border p-3">
      {formDraft && (
        <div className="mb-2 rounded-xl bg-primary/[0.06] px-3 py-2 text-xs text-text-secondary">
          已引用当前表单（不含密钥）
        </div>
      )}
      {/* 发送前回显：让用户看到智能体将感知到的页面与选中，可一键清除 */}
      <div className="mb-2 flex flex-wrap items-center gap-1.5 text-xs text-text-muted">
        <span>智能体感知：</span>
        <Tag color="blue" className="!m-0">
          {safeContext.title || safeContext.route}
        </Tag>
        {hasSelection ? (
          <Tag
            icon={<MousePointerClick size={12} />}
            color="geekblue"
            closable
            className="!m-0"
            onClose={(e) => {
              e.preventDefault();
              clearAgentSelection();
            }}
          >
            {selectionLabel(safeContext)}
          </Tag>
        ) : (
          <span className="text-text-muted">未选中任何条目（点击列表行可选中）</span>
        )}
      </div>
      {!conversationId && (
        <div className="mb-2 text-xs text-text-muted">正在准备会话…</div>
      )}
      <div className="flex items-end gap-2">
        <Input.TextArea
          value={text}
          onChange={(event) => setText(event.target.value)}
          autoSize={{ minRows: 2, maxRows: 6 }}
          placeholder="描述要部署或下线的模型…"
          disabled={!conversationId || sending}
          onPressEnter={(event) => {
            if (!event.shiftKey) {
              event.preventDefault();
              void handleSend();
            }
          }}
        />
        <Button
          type="primary"
          icon={<Send size={16} />}
          loading={sending}
          disabled={!canSend}
          onClick={() => void handleSend()}
        />
      </div>
    </div>
  );
}

import { useMemo, useState } from 'react';
import { Button, Input } from 'antd';
import { Send } from 'lucide-react';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { getAgentEvents, sendAgentMessage } from '../../api';
import { sanitizePageContext } from './sanitize';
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

export default function Composer() {
  const [text, setText] = useState('');
  const conversationId = useAgentPanelStore((state) => state.conversationId);
  const sending = useAgentPanelStore((state) => state.sending);
  const pageContext = useAgentPanelStore((state) => state.pageContext);
  const formDraft = useAgentPanelStore((state) => state.formDraft);
  const lastEventId = useAgentPanelStore((state) => state.lastEventId);
  const setSending = useAgentPanelStore((state) => state.setSending);
  const setFormDraft = useAgentPanelStore((state) => state.setFormDraft);
  const setError = useAgentPanelStore((state) => state.setError);
  const appendEvents = useAgentPanelStore((state) => state.appendEvents);
  const safeContext = useMemo(
    () => sanitizePageContext({ ...pageContext } as Record<string, unknown>),
    [pageContext],
  );

  const canSend = Boolean(conversationId) && Boolean(text.trim()) && !sending;

  const handleSend = async () => {
    if (!conversationId) {
      setError('会话尚未就绪，请稍候再试或新建对话');
      return;
    }
    if (!text.trim() || sending) return;

    const content = text.trim();
    const afterId = lastEventId;
    setSending(true);
    setError(null);
    try {
      await sendAgentMessage(conversationId, content, safeContext, formDraft);
      setText('');
      setFormDraft(null);
      await waitForTurn(conversationId, afterId, appendEvents);
    } catch (error) {
      const message =
        error && typeof error === 'object' && 'response' in error
          ? String((error as { response?: { data?: { detail?: string } } }).response?.data?.detail || '')
          : '';
      setError(message || (error instanceof Error ? error.message : '发送失败'));
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="border-t border-border p-3">
      {formDraft && (
        <div className="mb-2 rounded-xl bg-primary/[0.06] px-3 py-2 text-xs text-text-secondary">
          已引用当前表单（不含密钥）
        </div>
      )}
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

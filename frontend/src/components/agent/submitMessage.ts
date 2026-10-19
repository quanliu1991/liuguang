import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { getAgentEvents, sendAgentMessage } from '../../api';
import { rememberConversationTitle } from './conversation';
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

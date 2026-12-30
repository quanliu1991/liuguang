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
  // 后端一轮最长约 120s；90×500ms=45s 会提前停转圈，用户重试会撞上「会话正在运行」
  for (let attempt = 0; attempt < 260; attempt += 1) {
    // 用户切到别的会话：立即停止轮询，事件改由该会话自己的 SSE/挂载流程补齐，
    // 否则旧会话的事件会经全局 store.appendEvents 混入新会话的界面
    if (useAgentPanelStore.getState().conversationId !== conversationId) return;
    const res = await getAgentEvents(conversationId, cursor);
    const batch = (res.data || []) as AgentEvent[];
    if (batch.length) {
      // await 之后会话可能已被切走，写入前再校验一次
      if (useAgentPanelStore.getState().conversationId !== conversationId) return;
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
    // 会话已被切换时不要动新会话的 sending 状态（新会话有自己的发送流程）
    if (useAgentPanelStore.getState().conversationId === conversationId) {
      store.setSending(false);
    }
  }
}

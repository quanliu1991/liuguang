import { createAgentConversation, deleteAgentConversation } from '../../api';
import { useAgentPanelStore } from '../../stores/agentPanelStore';

export async function startNewAgentConversation(): Promise<void> {
  const { conversations, setConversations, setConversationId, setError } = useAgentPanelStore.getState();
  try {
    const created = await createAgentConversation('新对话');
    setConversations([created.data, ...conversations]);
    setConversationId(created.data.id);
    setError(null);
  } catch (err) {
    setError(err instanceof Error ? err.message : '创建对话失败');
  }
}

export function rememberConversationTitle(conversationId: number, title: string): void {
  const { conversations, setConversations } = useAgentPanelStore.getState();
  setConversations(
    conversations.map((item) => (item.id === conversationId ? { ...item, title } : item)),
  );
}

export async function deleteAgentConversationById(id: number): Promise<void> {
  const {
    conversations,
    conversationId,
    sending,
    setConversations,
    setConversationId,
    setError,
  } = useAgentPanelStore.getState();
  if (sending && conversationId === id) {
    setError('对话正在进行，结束后再删除');
    return;
  }
  try {
    await deleteAgentConversation(id);
    const remaining = conversations.filter((item) => item.id !== id);
    if (conversationId !== id) {
      setConversations(remaining);
    } else if (remaining.length) {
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
}

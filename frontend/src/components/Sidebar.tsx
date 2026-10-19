import React, { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import LiuGuangLogo from './LiuGuangLogo';
import { deleteAgentConversationById, startNewAgentConversation } from './agent/conversation';
import { useAgentPanelStore } from '../stores/agentPanelStore';
import { Popconfirm } from 'antd';
import {
  BookMarked,
  BookOpen,
  Brain,
  ChevronRight,
  Cpu,
  ListChecks,
  MessageSquarePlus,
  Moon,
  Network,
  Rocket,
  Search,
  Server,
  ShieldCheck,
  Sun,
  X,
} from 'lucide-react';
import { getTheme, subscribeTheme, toggleTheme, type ThemeMode } from '../theme';

type NavItem = {
  key: string;
  icon: React.ComponentType<{ size?: number; strokeWidth?: number; className?: string }>;
  label: string;
};

const primaryItems: NavItem[] = [
  { key: '/deploy', icon: Rocket, label: '标准部署' },
  { key: '/status', icon: ListChecks, label: '部署列表' },
  { key: '/twin', icon: Cpu, label: '算力孪生' },
];

const resourceItems: NavItem[] = [
  { key: '/servers', icon: Server, label: '服务器' },
  { key: '/models', icon: Brain, label: '模型' },
  { key: '/plans', icon: BookMarked, label: '标准方案' },
  { key: '/recipes', icon: BookOpen, label: '方案市场' },
];

const moreItems: NavItem[] = [
  { key: '/deploy-advanced', icon: Rocket, label: '高级部署' },
  { key: '/images', icon: Network, label: '镜像版本' },
  { key: '/code-audit', icon: ShieldCheck, label: '代码审计' },
];

function matches(label: string, query: string) {
  return !query || label.toLowerCase().includes(query.toLowerCase());
}

const Sidebar: React.FC = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const [searching, setSearching] = useState(false);
  const [moreOpen, setMoreOpen] = useState(
    () => moreItems.some((item) => item.key === location.pathname),
  );
  const showMore = moreOpen
    || moreItems.some((item) => item.key === location.pathname)
    || (Boolean(query) && moreItems.some((item) => matches(item.label, query)));
  const conversations = useAgentPanelStore((state) => state.conversations);
  const conversationId = useAgentPanelStore((state) => state.conversationId);
  const setConversationId = useAgentPanelStore((state) => state.setConversationId);
  const sending = useAgentPanelStore((state) => state.sending);
  const open = useAgentPanelStore((state) => state.open);
  const toggle = useAgentPanelStore((state) => state.toggle);
  const onWorkspace = location.pathname === '/dashboard';
  const [themeMode, setThemeMode] = useState<ThemeMode>(getTheme);
  useEffect(() => subscribeTheme(() => setThemeMode(getTheme())), []);

  const recent = useMemo(
    () => conversations.filter((item) => matches(item.title || '未命名对话', query)).slice(0, 12),
    [conversations, query],
  );

  const openConversation = (id: number) => {
    setConversationId(id);
    navigate('/dashboard');
  };

  const handleNewChat = async () => {
    await startNewAgentConversation();
    navigate('/dashboard');
  };

  const renderItem = (item: NavItem) => {
    if (!matches(item.label, query)) return null;
    const isActive = location.pathname === item.key;
    const Icon = item.icon;
    return (
      <li key={item.key}>
        <button
          type="button"
          onClick={() => navigate(item.key)}
          className={`flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-[13px] transition-colors ${
            isActive
              ? 'bg-[var(--hover-strong)] text-[var(--text)]'
              : 'text-[var(--text-secondary)] hover:bg-[var(--hover)] hover:text-[var(--text)]'
          }`}
        >
          <Icon size={16} strokeWidth={1.6} className="shrink-0 opacity-80" />
          <span className="truncate">{item.label}</span>
        </button>
      </li>
    );
  };

  return (
    <aside
      className="fixed left-0 top-0 z-50 flex h-full w-sidebar flex-col border-r"
      style={{ background: 'var(--bg-sidebar)', borderColor: 'var(--border)' }}
    >
      <div className="flex items-center gap-2 px-4 pb-2 pt-5">
        <button type="button" onClick={() => navigate('/dashboard')} className="flex min-w-0 flex-1 items-center gap-2 text-left">
          <LiuGuangLogo size={28} />
          <div className="truncate text-[15px] font-medium text-[var(--text)]">流光</div>
        </button>
        <button
          type="button"
          aria-label="搜索"
          onClick={() => setSearching((value) => !value)}
          className="flex h-8 w-8 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--hover)] hover:text-[var(--text)]"
        >
          <Search size={16} />
        </button>
      </div>

      {searching && (
        <div className="px-3 pb-2">
          <input
            autoFocus
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索导航或对话"
            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--hover)] px-3 py-1.5 text-sm text-[var(--text)] outline-none placeholder:text-[var(--text-muted)]"
          />
        </div>
      )}

      <nav className="flex-1 overflow-y-auto px-2 pb-3">
        <ul className="space-y-0.5">
          <li>
            <button
              type="button"
              onClick={() => void handleNewChat()}
              className="flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-[13px] text-[var(--text-secondary)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--text)]"
            >
              <MessageSquarePlus size={16} strokeWidth={1.6} className="shrink-0 opacity-80" />
              <span>新对话</span>
            </button>
          </li>
          {primaryItems.map(renderItem)}
        </ul>

        <div className="px-3 pb-1 pt-5 text-[11px] text-[var(--text-muted)]">资源</div>
        <ul className="space-y-0.5">{resourceItems.map(renderItem)}</ul>

        <button
          type="button"
          onClick={() => setMoreOpen((value) => !value)}
          className="mt-1 flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-[13px] text-[var(--text-secondary)] hover:bg-[var(--hover)]"
        >
          <ChevronRight size={16} className={`shrink-0 transition-transform ${showMore ? 'rotate-90' : ''}`} />
          <span>更多</span>
        </button>
        {showMore && <ul className="space-y-0.5 pl-2">{moreItems.map(renderItem)}</ul>}

        <div className="px-3 pb-1 pt-5 text-[11px] text-[var(--text-muted)]">最近</div>
        <ul className="space-y-0.5">
          {recent.length === 0 && (
            <li className="px-3 py-1.5 text-xs text-[var(--text-muted)]">还没有对话</li>
          )}
          {recent.map((item) => {
            const active = onWorkspace && item.id === conversationId;
            const deletingBlocked = sending && item.id === conversationId;
            return (
              <li key={item.id}>
                <div
                  className={`flex items-center rounded-lg text-[13px] ${
                    active ? 'bg-[var(--hover-strong)] text-[var(--text)]' : 'text-[var(--text-secondary)] hover:bg-[var(--hover)] hover:text-[var(--text)]'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => openConversation(item.id)}
                    className="flex min-w-0 flex-1 items-center gap-2 px-3 py-2 text-left"
                  >
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[#5B8CFF]/80" />
                    <span className="truncate">{item.title || '未命名对话'}</span>
                  </button>
                  <Popconfirm
                    title="删除这条对话？"
                    description="消息和操作记录会一并删除。"
                    okText="删除"
                    cancelText="取消"
                    okButtonProps={{ danger: true }}
                    onConfirm={() => void deleteAgentConversationById(item.id)}
                    disabled={deletingBlocked}
                  >
                    <button
                      type="button"
                      aria-label="删除对话"
                      title="删除对话"
                      disabled={deletingBlocked}
                      className="mr-1 flex h-6 w-6 shrink-0 items-center justify-center rounded text-[var(--text-muted)] hover:bg-[var(--hover)] hover:text-[var(--text)] disabled:opacity-30"
                    >
                      <X size={12} />
                    </button>
                  </Popconfirm>
                </div>
              </li>
            );
          })}
        </ul>
      </nav>

      <div className="flex items-center gap-3 border-t px-3 py-3" style={{ borderColor: 'var(--border)' }}>
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[#3B82F6] text-xs font-medium text-white">
          流
        </div>
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm text-[var(--text)]">流光</div>
          <div className="truncate text-[11px] text-[var(--text-muted)]">算力 · 模型 · 服务</div>
        </div>
        <button
          type="button"
          aria-label={themeMode === 'dark' ? '切换浅色背景' : '切换深色背景'}
          title={themeMode === 'dark' ? '浅色背景' : '深色背景'}
          onClick={() => toggleTheme()}
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--hover)] hover:text-[var(--text)]"
        >
          {themeMode === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
        </button>
        {!onWorkspace && (
          <button
            type="button"
            onClick={toggle}
            className="shrink-0 rounded-full bg-primary px-2.5 py-1 text-[11px] font-medium text-white"
          >
            {open ? '收起' : '对话'}
          </button>
        )}
      </div>
    </aside>
  );
};

export default Sidebar;

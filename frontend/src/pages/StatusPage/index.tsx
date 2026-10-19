import React, { useEffect, useState } from 'react';
import { Cpu, ListChecks, Rocket, Server } from 'lucide-react';
import { getDeployments, getServers } from '../../api';
import Composer from '../../components/agent/Composer';
import { submitAgentMessage } from '../../components/agent/submitMessage';
import EventStream from '../../components/agent/EventStream';
import LiuGuangLogo from '../../components/LiuGuangLogo';
import { useAgentPanelStore } from '../../stores/agentPanelStore';

const suggestions = [
  { icon: Rocket, label: '部署', text: '帮我在空闲 GPU 上部署一个对话模型' },
  { icon: ListChecks, label: '巡检', text: '看一下当前哪些服务在运行、哪些不健康' },
  { icon: Cpu, label: '算力', text: '哪台服务器还有空闲显卡' },
  { icon: Server, label: '服务器', text: '汇总一下已接入的服务器和它们的状态' },
];

const StatusPage: React.FC = () => {
  const events = useAgentPanelStore((state) => state.events);
  const sending = useAgentPanelStore((state) => state.sending);
  const [summary, setSummary] = useState('');

  useEffect(() => {
    let cancelled = false;
    const fetchData = async () => {
      try {
        const [serverRes, deployRes] = await Promise.all([getServers(), getDeployments()]);
        if (cancelled) return;
        const running = (deployRes.data || []).filter((item) => item.status === 'running').length;
        setSummary(`${(serverRes.data || []).length} 台服务器 · ${running} 个服务运行中`);
      } catch {
        if (!cancelled) setSummary('');
      }
    };
    void fetchData();
    return () => {
      cancelled = true;
    };
  }, []);

  const showThread = events.length > 0 || sending;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto">
        {showThread ? (
          <div className="mx-auto w-full max-w-[760px] px-6 py-8">
            <EventStream events={events} />
            {sending && <div className="mt-3 text-xs text-[var(--text-muted)]">正在处理…</div>}
          </div>
        ) : (
          <div className="flex h-full flex-col items-center justify-center px-6 pb-10">
            <LiuGuangLogo size={64} />
            <h1 className="mt-6 text-[28px] font-medium tracking-tight text-[var(--text)]">
              今天有什么部署要处理？
            </h1>
            {summary && <p className="mt-2 text-sm text-[var(--text-secondary)]">{summary}</p>}
            <div className="mt-8 w-full max-w-[520px]">
              <div className="mb-2 text-xs text-[var(--text-muted)]">为你推荐</div>
              <div className="flex flex-col gap-2">
                {suggestions.map((item) => {
                  const Icon = item.icon;
                  return (
                    <button
                      key={item.label}
                      type="button"
                      onClick={() => void submitAgentMessage(item.text)}
                      className="flex items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--hover)] px-3 py-2.5 text-left text-sm text-[var(--text)] transition-colors hover:bg-[var(--hover-strong)]"
                    >
                      <Icon size={15} className="shrink-0 text-[#5B8CFF]" />
                      <span className="text-[#8AB4FF]">{item.label}</span>
                      <span className="truncate">{item.text}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          </div>
        )}
      </div>
      <Composer variant="dock" />
    </div>
  );
};

export default StatusPage;

import React, { useEffect, useMemo } from 'react';
import { Outlet, useLocation } from 'react-router-dom';
import Sidebar from './Sidebar';
import AgentPanel from './agent/AgentPanel';
import { useAgentPanelStore } from '../stores/agentPanelStore';
import { getAgentLayoutMode } from './agent/sanitize';

const SIDEBAR_WIDTH = 260;

const PAGE_TITLES: Record<string, string> = {
  '/dashboard': '流光',
  '/deploy': '标准部署 · 流光',
  '/deploy-advanced': '高级部署 · 流光',
  '/status': '部署列表 · 流光',
  '/plans': '标准方案 · 流光',
  '/servers': '服务器 · 流光',
  '/models': '模型 · 流光',
  '/images': '镜像版本 · 流光',
  '/twin': '算力孪生 · 流光',
  '/code-audit': '代码审计 · 流光',
};

const Layout: React.FC = () => {
  const location = useLocation();
  const isWorkspace = location.pathname === '/dashboard';

  useEffect(() => {
    document.title = PAGE_TITLES[location.pathname] ?? '流光';
  }, [location.pathname]);

  const bareCanvas = isWorkspace || location.pathname === '/twin';
  const open = useAgentPanelStore((state) => state.open);
  const viewportWidth = useAgentPanelStore((state) => state.viewportWidth);
  const panelWidth = useAgentPanelStore((state) => state.panelWidth);
  const panelResizing = useAgentPanelStore((state) => state.panelResizing);
  const mode = getAgentLayoutMode(open, viewportWidth);
  const mainMarginRight = useMemo(
    () => (isWorkspace || mode !== 'split' ? 0 : panelWidth),
    [isWorkspace, mode, panelWidth],
  );

  return (
    <div className="min-h-screen" style={{ background: 'var(--bg)', color: 'var(--text)' }}>
      <Sidebar />
      <AgentPanel />

      <main
        className="relative z-10"
        style={{
          marginLeft: SIDEBAR_WIDTH,
          marginRight: mainMarginRight,
          minHeight: '100vh',
          height: isWorkspace ? '100vh' : undefined,
          overflow: isWorkspace ? 'hidden' : undefined,
          transition: panelResizing ? 'none' : 'margin-right 200ms ease',
        }}
      >
        <div className={isWorkspace ? 'h-full' : bareCanvas ? '' : 'mx-auto max-w-[1400px] p-8'}>
          <Outlet />
        </div>
      </main>
    </div>
  );
};

export default Layout;

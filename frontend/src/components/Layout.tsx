import React, { useMemo } from 'react';
import { Outlet } from 'react-router-dom';
import Sidebar from './Sidebar';
import Header from './Header';
import AgentPanel from './agent/AgentPanel';
import { useAgentPanelStore } from '../stores/agentPanelStore';
import { getAgentLayoutMode } from './agent/sanitize';

const SIDEBAR_WIDTH = 280;
const HEADER_HEIGHT = 72;

const Layout: React.FC = () => {
  const open = useAgentPanelStore((state) => state.open);
  const viewportWidth = useAgentPanelStore((state) => state.viewportWidth);
  const panelWidth = useAgentPanelStore((state) => state.panelWidth);
  const panelResizing = useAgentPanelStore((state) => state.panelResizing);
  const mode = getAgentLayoutMode(open, viewportWidth);
  const mainMarginRight = useMemo(() => (mode === 'split' ? panelWidth : 0), [mode, panelWidth]);

  return (
    <div className="min-h-screen" style={{ background: '#F5F7FB' }}>
      <div className="fixed inset-0 pointer-events-none z-0">
        <svg className="absolute inset-0 w-full h-full opacity-[0.015]" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <pattern id="grid" width="60" height="60" patternUnits="userSpaceOnUse">
              <path d="M 60 0 L 0 0 0 60" fill="none" stroke="#5B8CFF" strokeWidth="0.5" />
            </pattern>
          </defs>
          <rect width="100%" height="100%" fill="url(#grid)" />
        </svg>
      </div>

      <Sidebar />
      <Header />
      <AgentPanel />

      <main
        className="relative z-10 pt-header page-fade-in"
        style={{
          marginLeft: SIDEBAR_WIDTH,
          marginRight: mainMarginRight,
          paddingTop: HEADER_HEIGHT,
          minHeight: '100vh',
          transition: panelResizing ? 'none' : 'margin-right 200ms ease',
        }}
      >
        <div className="p-8 max-w-[1400px]">
          <Outlet />
        </div>
      </main>
    </div>
  );
};

export default Layout;

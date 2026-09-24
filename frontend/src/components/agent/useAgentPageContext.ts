import { useEffect } from 'react';
import { useLocation } from 'react-router-dom';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { sanitizeFormDraft, sanitizePageContext } from './sanitize';

const ROUTE_TITLES: Record<string, string> = {
  '/dashboard': '总览',
  '/deploy': '创建部署',
  '/status': '部署列表',
  '/servers': '服务器管理',
  '/models': '模型管理',
  '/images': '镜像版本',
  '/recipes': '部署方案市场',
  '/twin': '算力数字孪生',
  '/code-audit': '代码审计监控',
};

// 选中状态只属于当前页面：切换路由必须清空，
// 否则上一页的 selected_ids 会冒充本页选中信息发给智能体（跨页污染）。
export function useAgentRouteContext() {
  const location = useLocation();
  const setPageContext = useAgentPanelStore((state) => state.setPageContext);

  useEffect(() => {
    const next = sanitizePageContext({
      route: location.pathname,
      title: ROUTE_TITLES[location.pathname] || location.pathname,
      selected_ids: {},
      selected_label: '',
      public_status: {},
    });
    setPageContext({
      route: next.route || location.pathname,
      title: next.title,
      selected_ids: next.selected_ids,
      selected_label: next.selected_label,
      public_status: next.public_status,
    });
  }, [location.pathname, setPageContext]);
}

export function setAgentSelection(
  ids: Record<string, number | string>,
  publicStatus?: Record<string, string>,
  label?: string,
) {
  const current = useAgentPanelStore.getState().pageContext;
  const next = sanitizePageContext({
    route: current.route,
    title: current.title,
    selected_ids: ids,
    selected_label: label || '',
    public_status: publicStatus || {},
  });
  useAgentPanelStore.getState().setPageContext({
    route: next.route || current.route,
    title: next.title || current.title,
    selected_ids: next.selected_ids,
    selected_label: next.selected_label,
    public_status: next.public_status,
  });
}

export function clearAgentSelection() {
  setAgentSelection({});
}

export function quoteAgentFormDraft(draft: Record<string, unknown>) {
  useAgentPanelStore.getState().setFormDraft(sanitizeFormDraft(draft));
}

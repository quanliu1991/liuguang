import { useMemo, useState, useEffect } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { ConfigProvider, theme } from 'antd';
import { getTheme, subscribeTheme, type ThemeMode } from './theme';
import Layout from './components/Layout';
import StandardDeployPage from './pages/StandardDeployPage';
import StandardProfilesPage from './pages/StandardProfilesPage';
import DeployFormPage from './pages/DeployFormPage';
import DeployListPage from './pages/DeployListPage';
import RecipesPage from './pages/RecipesPage';
import StatusPage from './pages/StatusPage';
import ServerPage from './pages/ServerPage';
import ModelPage from './pages/ModelPage';
import ImagePage from './pages/ImagePage';
import DigitalTwinPage from './pages/DigitalTwinPage';
import CodeAuditMonitorPage from './pages/CodeAuditMonitorPage';

// antd token 必须是可解析的具体色值（算法要基于它们派生 Tag/Badge 等容器色），
// 传 var(--xx) 会解析失败回退成黑色——白天模式下表现为黑色按钮/Tag。
// 值与 index.css 里 html[data-theme] 变量保持一一对应。
const THEME_COLORS: Record<ThemeMode, {
  bg: string; bgCard: string; bgElevated: string; border: string; borderStrong: string;
  text: string; textSecondary: string; hover: string; hoverStrong: string;
}> = {
  dark: {
    bg: '#141414',
    bgCard: '#1C1C1C',
    bgElevated: '#242424',
    border: 'rgba(255, 255, 255, 0.08)',
    borderStrong: 'rgba(255, 255, 255, 0.12)',
    text: '#F4F4F5',
    textSecondary: '#A1A1AA',
    hover: 'rgba(255, 255, 255, 0.06)',
    hoverStrong: 'rgba(255, 255, 255, 0.08)',
  },
  light: {
    bg: '#F5F7FB',
    bgCard: '#FFFFFF',
    bgElevated: '#FFFFFF',
    border: 'rgba(17, 24, 39, 0.08)',
    borderStrong: 'rgba(17, 24, 39, 0.12)',
    text: '#111827',
    textSecondary: '#6B7280',
    hover: 'rgba(17, 24, 39, 0.04)',
    hoverStrong: 'rgba(17, 24, 39, 0.07)',
  },
};

function antTheme(mode: ThemeMode) {
  const c = THEME_COLORS[mode];
  return {
    algorithm: mode === 'light' ? theme.defaultAlgorithm : theme.darkAlgorithm,
    token: {
      colorPrimary: '#5B8CFF',
      colorBgBase: c.bg,
      colorBgContainer: c.bgCard,
      colorBgElevated: c.bgElevated,
      colorBorder: c.borderStrong,
      colorText: c.text,
      colorTextSecondary: c.textSecondary,
      colorBorderSecondary: c.border,
      borderRadius: 10,
      fontSize: 14,
      fontFamily: '-apple-system, BlinkMacSystemFont, SF Pro Display, Segoe UI, Roboto, sans-serif',
    },
  components: {
    Button: {
      borderRadius: 10,
      controlHeight: 36,
      fontWeight: 500,
    },
    Input: {
      borderRadius: 10,
      controlHeight: 40,
    },
    InputNumber: {
      borderRadius: 10,
      controlHeight: 40,
    },
    Select: {
      borderRadius: 10,
      controlHeight: 40,
    },
    Table: {
      borderRadius: 16,
      headerBg: 'transparent',
      headerColor: c.textSecondary,
      headerFontSize: 13,
      borderColor: c.border,
      rowHoverBg: c.hover,
    },
    Modal: {
      borderRadiusLG: 16,
      borderRadiusSM: 12,
    },
    Card: {
      borderRadiusLG: 16,
    },
    Menu: {
      itemBorderRadius: 10,
      itemSelectedBg: c.hoverStrong,
      itemSelectedColor: c.text,
      itemHoverBg: c.hover,
      itemMarginInline: 0,
    },
    Form: {
      labelFontSize: 14,
      labelColor: 'var(--text)',
    },
  },
  };
}

function App() {
  const [mode, setMode] = useState<ThemeMode>(getTheme);
  useEffect(() => subscribeTheme(() => setMode(getTheme())), []);
  const themeConfig = useMemo(() => antTheme(mode), [mode]);
  return (
    <ConfigProvider theme={themeConfig}>
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<Layout />}>
            <Route index element={<Navigate to="/dashboard" replace />} />
            <Route path="dashboard" element={<StatusPage />} />
            <Route path="deploy" element={<StandardDeployPage />} />
            <Route path="deploy-advanced" element={<DeployFormPage />} />
            <Route path="status" element={<DeployListPage />} />
            <Route path="plans" element={<StandardProfilesPage />} />
            <Route path="recipes" element={<RecipesPage />} />
            <Route path="servers" element={<ServerPage />} />
            <Route path="models" element={<ModelPage />} />
            <Route path="images" element={<ImagePage />} />
            <Route path="twin" element={<DigitalTwinPage />} />
            <Route path="code-audit" element={<CodeAuditMonitorPage />} />
          </Route>
        </Routes>
      </BrowserRouter>
    </ConfigProvider>
  );
}

export default App;

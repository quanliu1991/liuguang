import { useMemo, useState, useEffect } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { ConfigProvider, theme } from 'antd';
import { getTheme, subscribeTheme, type ThemeMode } from './theme';
import Layout from './components/Layout';
import DeployFormPage from './pages/DeployFormPage';
import DeployListPage from './pages/DeployListPage';
import DeploymentPlansPage from './pages/DeploymentPlansPage';
import RecipesPage from './pages/RecipesPage';
import StatusPage from './pages/StatusPage';
import ServerPage from './pages/ServerPage';
import ModelPage from './pages/ModelPage';
import ImagePage from './pages/ImagePage';
import DigitalTwinPage from './pages/DigitalTwinPage';
import CodeAuditMonitorPage from './pages/CodeAuditMonitorPage';

function antTheme(mode: ThemeMode) {
  return {
  algorithm: mode === 'light' ? theme.defaultAlgorithm : theme.darkAlgorithm,
  token: {
    colorPrimary: '#5B8CFF',
    colorBgBase: 'var(--bg)',
    colorBgContainer: 'var(--bg-card)',
    colorBgElevated: 'var(--bg-elevated)',
    colorBorder: 'var(--border-strong)',
    colorText: 'var(--text)',
    colorTextSecondary: 'var(--text-secondary)',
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
      headerColor: 'var(--text-secondary)',
      headerFontSize: 13,
      borderColor: 'var(--border)',
      rowHoverBg: 'var(--hover)',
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
      itemSelectedBg: 'var(--hover-strong)',
      itemSelectedColor: 'var(--text)',
      itemHoverBg: 'var(--hover)',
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
            <Route path="deploy" element={<DeployFormPage />} />
            <Route path="status" element={<DeployListPage />} />
            <Route path="plans" element={<DeploymentPlansPage />} />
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

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import {
  Alert, Button, Card, Input, Select, Spin, Tag, message,
} from 'antd';
import {
  BadgeCheck, CheckCircle, Cpu, Loader2, Rocket, Search, Server as ServerIcon, Settings2,
} from 'lucide-react';
import {
  getModels, getServers,
  listStandardProfiles, previewStandardDeploy, standardDeploy,
  type StandardProfile, type StandardDeployPreview,
} from '../../api';
import CommandPreviewCard from '../../components/CommandPreviewCard';
import DeploymentProgressModal from '../../components/DeploymentProgressModal';
import type { Model, Server } from '../../types';

/**
 * 标准部署页：小白视角零参数部署。
 * 只选模型 → 推荐已验证标准方案 → 自动选服务器/挑卡/分配端口 → 一键部署。
 * 未验证方案不出现；高级选项（服务器/服务名）折叠。
 */
const StandardDeployPage: React.FC = () => {
  const [models, setModels] = useState<Model[]>([]);
  const [servers, setServers] = useState<Server[]>([]);
  const [profiles, setProfiles] = useState<StandardProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState('');

  const [selectedModelId, setSelectedModelId] = useState<number | null>(null);
  const [selectedProfileId, setSelectedProfileId] = useState<number | null>(null);

  // 高级选项（折叠）
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [targetServerId, setTargetServerId] = useState<number | undefined>();
  const [serviceName, setServiceName] = useState('');

  // 预览与部署
  const [preview, setPreview] = useState<StandardDeployPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [deploying, setDeploying] = useState(false);

  // 部署进度（共享 DeploymentProgressModal）
  const [progressOpen, setProgressOpen] = useState(false);
  const [progressDeployId, setProgressDeployId] = useState<number | undefined>();

  const fetchData = useCallback(async () => {
    setLoading(true);
    try {
      const [modelRes, serverRes, profileRes] = await Promise.all([
        getModels(),
        getServers(),
        listStandardProfiles(),
      ]);
      setModels(modelRes.data);
      setServers(serverRes.data);
      setProfiles(profileRes.data || []);
    } catch {
      message.error('获取数据失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  // 按模型分组档案：只有存在已验证档案的模型才可一键部署
  const modelProfiles = useMemo(() => {
    const map = new Map<number, StandardProfile[]>();
    profiles.forEach((p) => {
      const list = map.get(p.model_id) || [];
      list.push(p);
      map.set(p.model_id, list);
    });
    return map;
  }, [profiles]);

  const deployableModels = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return models
      .map((m) => {
        const list = (modelProfiles.get(m.id) || []).filter((p) => p.verified);
        return { model: m, profiles: list };
      })
      .filter(({ model, profiles: list }) => {
        if (needle && !model.name.toLowerCase().includes(needle)) return false;
        // 搜索时也展示无方案的模型（标灰引导）；不搜索时只展示可部署的
        return needle ? true : list.length > 0;
      });
  }, [models, modelProfiles, search]);

  const selectedModel = models.find((m) => m.id === selectedModelId) || null;
  const selectedProfiles = selectedModelId ? (modelProfiles.get(selectedModelId) || []).filter((p) => p.verified) : [];
  const activeProfile = selectedProfiles.find((p) => p.id === selectedProfileId) || selectedProfiles[0] || null;

  // 选择模型后默认选第一个已验证方案，自动清掉高级选项
  useEffect(() => {
    setSelectedProfileId(selectedProfiles[0]?.id ?? null);
    setTargetServerId(undefined);
    setServiceName('');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedModelId]);

  // 目标服务器候选：与方案机型匹配
  const serverCandidates = useMemo(() => {
    if (!activeProfile) return [];
    return servers.filter((s) => (s.gpu_name || '').toLowerCase().includes(activeProfile.gpu_type.toLowerCase()));
  }, [servers, activeProfile]);

  // 预览请求序号：快速切换模型 A→B 时丢弃 A 的慢响应，
  // 防止预览区短暂显示上一个模型的服务器/端口/GPU 参数
  const previewSeq = useRef(0);

  // 拉预览（选择变化后自动）
  const refreshPreview = useCallback(async () => {
    if (!selectedModelId || !activeProfile) { setPreview(null); return; }
    const seq = ++previewSeq.current;
    setPreviewLoading(true);
    try {
      const res = await previewStandardDeploy({
        model_id: selectedModelId,
        profile_id: activeProfile.id,
        target_server_id: targetServerId,
        service_name: serviceName || undefined,
      });
      if (seq !== previewSeq.current) return; // 已发起新预览，丢弃过期响应
      setPreview(res.data.preview);
    } catch (e: any) {
      if (seq !== previewSeq.current) return;
      setPreview(null);
      // 400 带具体原因（机型不匹配/无空闲卡等），展示但不算致命
      const detail = e?.response?.data?.detail;
      if (detail) message.warning(typeof detail === 'string' ? detail : '预览失败');
    } finally {
      if (seq === previewSeq.current) setPreviewLoading(false);
    }
  }, [selectedModelId, activeProfile, targetServerId, serviceName]);

  useEffect(() => {
    const t = setTimeout(refreshPreview, 200);
    return () => clearTimeout(t);
  }, [refreshPreview]);

  const startProgressPolling = (deployId: number) => {
    setProgressOpen(true);
    setProgressDeployId(deployId);
  };

  const handleDeploy = async () => {
    if (!selectedModelId || !activeProfile) return;
    setDeploying(true);
    try {
      const res = await standardDeploy({
        model_id: selectedModelId,
        profile_id: activeProfile.id,
        target_server_id: targetServerId,
        service_name: serviceName || undefined,
      });
      message.success('部署已启动');
      startProgressPolling(res.data.deployment.id);
    } catch (e: any) {
      const detail = e?.response?.data?.detail;
      message.error(typeof detail === 'string' ? detail : '部署失败');
    } finally {
      setDeploying(false);
    }
  };

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.35 }} className="page-fade-in">
      <div className="mb-8">
        <div className="flex items-center gap-3 mb-2">
          <div className="w-10 h-10 rounded-xl bg-primary/[0.10] flex items-center justify-center">
            <Rocket size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>标准部署</h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              选择模型即可部署——参数来自平台验证过的标准方案，无需任何配置
            </p>
          </div>
        </div>
      </div>

      {loading ? (
        <div className="flex justify-center py-24"><Spin size="large" /></div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-5 gap-6">
          {/* 左：模型选择 */}
          <div className="lg:col-span-3">
            <Card className="border border-border" style={{ borderRadius: 20, background: 'var(--bg-card)' }}>
              <div className="flex items-center gap-2 mb-4">
                <Search size={16} className="text-text-muted" />
                <Input
                  variant="borderless"
                  placeholder="搜索模型名..."
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  style={{ background: 'transparent' }}
                />
              </div>
              <div className="space-y-3 max-h-[520px] overflow-auto pr-1">
                {deployableModels.length === 0 && (
                  <Alert
                    type="info"
                    showIcon
                    message="暂无可一键部署的模型"
                    description="模型需要先有一次成功部署沉淀标准方案（可通过智能体、高级部署或方案市场验证）。"
                  />
                )}
                {deployableModels.map(({ model, profiles: list }) => {
                  const selected = model.id === selectedModelId;
                  const verified = list.filter((p) => p.verified);
                  return (
                    <button
                      key={model.id}
                      onClick={() => { setSelectedModelId(model.id); }}
                      className="w-full text-left px-4 py-3 rounded-2xl transition-colors"
                      style={{
                        background: selected ? 'rgba(91,140,255,0.08)' : 'var(--bg)',
                        border: selected ? '1px solid rgba(91,140,255,0.4)' : '1px solid var(--border)',
                        cursor: verified.length ? 'pointer' : 'not-allowed',
                        opacity: verified.length ? 1 : 0.55,
                      }}
                    >
                      <div className="flex items-center justify-between gap-3">
                        <div className="flex items-center gap-2 min-w-0">
                          <span className="font-medium truncate" style={{ color: 'var(--text)' }}>{model.name}</span>
                          {verified.length > 0 ? (
                            <Tag color="green" className="!m-0">
                              <BadgeCheck size={12} className="inline mr-0.5 -mt-0.5" />
                              已验证 · {verified.length} 个方案
                            </Tag>
                          ) : (
                            <Tag className="!m-0">未验证</Tag>
                          )}
                        </div>
                        {selected && <CheckCircle size={18} className="text-primary shrink-0" />}
                      </div>
                      {verified.length > 0 && (
                        <div className="mt-1.5 text-xs flex flex-wrap gap-1.5" style={{ color: 'var(--text-secondary)' }}>
                          {verified.slice(0, 4).map((p) => (
                            <span key={p.id} className="px-1.5 py-0.5 rounded-md" style={{ background: 'var(--bg-card)' }}>
                              {p.gpu_type} · {p.gpu_count}卡 · 成功{p.success_count}次
                            </span>
                          ))}
                        </div>
                      )}
                    </button>
                  );
                })}
              </div>
            </Card>
          </div>

          {/* 右：方案摘要 + 部署 */}
          <div className="lg:col-span-2">
            <Card className="border border-border" style={{ borderRadius: 20, background: 'var(--bg-card)' }}>
              {!selectedModel || !activeProfile ? (
                <div className="py-16 text-center text-sm" style={{ color: 'var(--text-secondary)' }}>
                  <Cpu size={28} className="mx-auto mb-3 opacity-40" />
                  选择左侧模型查看部署方案
                </div>
              ) : (
                <>
                  <div className="flex items-center justify-between mb-4">
                    <span className="font-medium" style={{ color: 'var(--text)' }}>部署方案</span>
                    {selectedProfiles.length > 1 && (
                      <Select
                        size="small"
                        value={activeProfile.id}
                        onChange={setSelectedProfileId}
                        style={{ minWidth: 160 }}
                        options={selectedProfiles.map((p) => ({
                          value: p.id,
                          label: `${p.gpu_type} · ${p.gpu_count}卡${p.is_locked ? ' · 已锁定' : ''}`,
                        }))}
                      />
                    )}
                  </div>

                  <div className="space-y-2.5 mb-4">
                    <Row label="模型" value={selectedModel.name} />
                    <Row label="机型" value={activeProfile.gpu_type} extra={activeProfile.is_locked ? <Tag color="gold" className="!m-0">已锁定</Tag> : null} />
                    <Row label="显卡数" value={`${activeProfile.gpu_count} 张`} />
                    <Row label="镜像" value={activeProfile.image_ref.split('/').pop() || activeProfile.image_ref} />
                    {preview && <Row label="端口" value={String(preview.port)} />}
                    {preview && <Row label="服务器" value={preview.target_server.name} extra={<ServerIcon size={13} className="text-text-muted" />} />}
                    {preview && <Row label="服务名" value={preview.service_name} />}
                    <div className="pt-1">
                      <Tag color={activeProfile.verified ? 'green' : 'default'}>
                        {activeProfile.verified ? `验证过 · 成功 ${activeProfile.success_count} 次` : '未验证'}
                      </Tag>
                      <Tag className="!m-0 ml-1.5">来源: {{ sediment: '自动沉淀', manual: '人工维护', recipe_adapted: '方案适配' }[activeProfile.source] || activeProfile.source}</Tag>
                    </div>
                  </div>

                  {previewLoading && (
                    <div className="py-2 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                      <Loader2 size={13} className="inline animate-spin mr-1" />正在分配服务器与显卡...
                    </div>
                  )}
                  {!previewLoading && !preview && (
                    <Alert type="warning" showIcon className="!mb-3" message="暂无法组装部署参数" description="可能没有匹配机型的服务器或空闲显卡不足，可展开高级选项手动指定服务器。" />
                  )}

                  {/* 启动命令 + 挂载文件检查（与实际执行完全一致） */}
                  {!previewLoading && preview && (
                    <div className="mb-4">
                      <CommandPreviewCard
                        preview={preview.docker_run !== undefined ? {
                          docker_run: preview.docker_run || '',
                          yaml_content: preview.yaml_content || '',
                          mounts: preview.mounts || [],
                          gpu_mode: preview.gpu_mode || '',
                          warnings: preview.mount_warnings || [],
                          service_name: preview.service_name,
                          port: preview.port,
                          gpus: preview.gpus,
                          error: preview.command_error,
                        } : null}
                      />
                    </div>
                  )}

                  {/* 高级选项（折叠） */}
                  <button
                    onClick={() => setAdvancedOpen((v) => !v)}
                    className="flex items-center gap-1.5 text-xs mb-3"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    <Settings2 size={13} />
                    高级选项{advancedOpen ? '（收起）' : '（选服务器 / 改服务名）'}
                  </button>
                  {advancedOpen && (
                    <div className="space-y-3 mb-4 p-3 rounded-xl" style={{ background: 'var(--bg)' }}>
                      <div>
                        <label className="text-xs block mb-1" style={{ color: 'var(--text-secondary)' }}>目标服务器（默认自动选择）</label>
                        <Select
                          allowClear
                          placeholder="自动选择"
                          value={targetServerId}
                          onChange={setTargetServerId}
                          style={{ width: '100%' }}
                          options={serverCandidates.map((s) => ({ value: s.id, label: `${s.name} (${s.ip})` }))}
                        />
                      </div>
                      <div>
                        <label className="text-xs block mb-1" style={{ color: 'var(--text-secondary)' }}>服务名（默认自动生成）</label>
                        <Input placeholder="如 qwen3-32b-a800" value={serviceName} onChange={(e) => setServiceName(e.target.value)} />
                      </div>
                    </div>
                  )}

                  <Button
                    type="primary"
                    size="large"
                    block
                    icon={<Rocket size={16} />}
                    loading={deploying}
                    disabled={!preview || previewLoading}
                    onClick={handleDeploy}
                  >
                    一键部署
                  </Button>
                  <p className="mt-2.5 text-xs text-center" style={{ color: 'var(--text-secondary)' }}>
                    平台自动选择空闲显卡并分配端口，部署完成后可直接调用
                  </p>
                </>
              )}
            </Card>
          </div>
        </div>
      )}

      {/* 部署进度弹窗（共享组件） */}
      <DeploymentProgressModal
        open={progressOpen}
        deployId={progressDeployId}
        onClose={() => setProgressOpen(false)}
        onDone={() => fetchData()}
      />
    </motion.div>
  );
};

const Row: React.FC<{ label: string; value: string; extra?: React.ReactNode }> = ({ label, value, extra }) => (
  <div className="flex items-center justify-between gap-3">
    <span className="text-xs shrink-0" style={{ color: 'var(--text-secondary)' }}>{label}</span>
    <span className="text-sm font-medium truncate flex items-center gap-1.5" style={{ color: 'var(--text)' }}>
      {value}
      {extra}
    </span>
  </div>
);

export default StandardDeployPage;

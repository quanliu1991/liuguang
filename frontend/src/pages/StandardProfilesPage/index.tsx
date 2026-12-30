import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import {
  Button, Descriptions, Drawer, Input, InputNumber, Modal, Select, Space, Table, Tag, Tooltip, message,
} from 'antd';
import {
  BadgeCheck, BookMarked, Eye, Loader2, Lock, LockOpen, Rocket, Trash2,
} from 'lucide-react';
import {
  deleteStandardProfile, getServers, listStandardProfiles,
  lockStandardProfile, previewStandardDeploy, profileCommandPreview, standardDeploy, unlockStandardProfile, updateStandardProfile,
  type CommandPreview, type StandardDeployPreview, type StandardProfile,
} from '../../api';
import CommandPreviewCard from '../../components/CommandPreviewCard';
import type { Server } from '../../types';

/**
 * 标准方案页（专家视角）：模型×机型×镜像矩阵。
 * 替代原 DeploymentPlansPage；展示验证状态/锁定/成功次数，支持锁定、编辑、删除、直接部署。
 */
const StandardProfilesPage: React.FC = () => {
  const [profiles, setProfiles] = useState<StandardProfile[]>([]);
  const [servers, setServers] = useState<Server[]>([]);
  const [loading, setLoading] = useState(false);
  const [filter, setFilter] = useState('');
  const [gpuFilter, setGpuFilter] = useState<string | undefined>();

  const [detailOpen, setDetailOpen] = useState(false);
  const [current, setCurrent] = useState<StandardProfile | null>(null);

  const [editOpen, setEditOpen] = useState(false);
  const [editForm, setEditForm] = useState<Partial<StandardProfile>>({});

  const [deployOpen, setDeployOpen] = useState(false);
  const [deployProfile, setDeployProfile] = useState<StandardProfile | null>(null);
  const [deployPreview, setDeployPreview] = useState<StandardDeployPreview | null>(null);
  const [deployServerId, setDeployServerId] = useState<number | undefined>();
  const [deploying, setDeploying] = useState(false);

  // 详情抽屉的启动命令预览（懒加载）
  const [cmdPreview, setCmdPreview] = useState<CommandPreview | null>(null);
  const [cmdLoading, setCmdLoading] = useState(false);

  const fetchData = useCallback(async () => {
    setLoading(true);
    try {
      const [profileRes, serverRes] = await Promise.all([listStandardProfiles(), getServers()]);
      setProfiles(profileRes.data || []);
      setServers(serverRes.data || []);
    } catch {
      message.error('加载标准方案失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  const gpuTypes = useMemo(
    () => Array.from(new Set(profiles.map((p) => p.gpu_type))).sort(),
    [profiles],
  );

  const filtered = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    return profiles.filter((p) => {
      if (gpuFilter && p.gpu_type !== gpuFilter) return false;
      if (!needle) return true;
      return (p.model_name || '').toLowerCase().includes(needle)
        || p.gpu_type.toLowerCase().includes(needle)
        || p.image_ref.toLowerCase().includes(needle);
    });
  }, [profiles, filter, gpuFilter]);

  const handleLock = async (profile: StandardProfile) => {
    try {
      const res = profile.is_locked
        ? await unlockStandardProfile(profile.id)
        : await lockStandardProfile(profile.id);
      message.success(res.data.is_locked ? '已锁定（后续部署成功不再覆盖参数）' : '已解锁');
      fetchData();
    } catch {
      message.error('操作失败');
    }
  };

  const handleDelete = (profile: StandardProfile) => {
    Modal.confirm({
      title: `删除标准方案？`,
      content: `${profile.model_name} · ${profile.gpu_type} · ${profile.image_ref.split('/').pop()}`,
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteStandardProfile(profile.id);
          message.success('已删除');
          fetchData();
        } catch {
          message.error('删除失败');
        }
      },
    });
  };

  const openEdit = (profile: StandardProfile) => {
    setEditForm({
      gpu_count: profile.gpu_count,
      base_port: profile.base_port,
      template_name: profile.template_name,
      service_type: profile.service_type,
      vllm_command: profile.vllm_command,
    });
    setCurrent(profile);
    setEditOpen(true);
  };

  const submitEdit = async () => {
    if (!current) return;
    try {
      await updateStandardProfile(current.id, {
        gpu_count: editForm.gpu_count,
        base_port: editForm.base_port,
        template_name: editForm.template_name,
        service_type: editForm.service_type,
        vllm_command: editForm.vllm_command,
      });
      message.success('方案已更新（转人工维护）');
      setEditOpen(false);
      fetchData();
    } catch {
      message.error('更新失败');
    }
  };

  // 打开详情抽屉时懒加载启动命令
  useEffect(() => {
    if (!detailOpen || !current) { setCmdPreview(null); return; }
    let cancelled = false;
    setCmdLoading(true);
    setCmdPreview(null);
    profileCommandPreview(current.id).then((res) => {
      if (!cancelled) setCmdPreview(res.data);
    }).catch((e: any) => {
      const detail = e?.response?.data?.detail;
      if (!cancelled) setCmdPreview({ error: typeof detail === 'string' ? detail : '启动命令生成失败' } as CommandPreview);
    }).finally(() => {
      if (!cancelled) setCmdLoading(false);
    });
    return () => { cancelled = true; };
  }, [detailOpen, current]);

  // 预览请求序号：快速对方案 A 点「直接部署」再切到 B 时丢弃 A 的慢响应，
  // 防止 B 的弹窗短暂显示 A 的预览参数
  const deployPreviewSeq = useRef(0);

  const openDeploy = async (profile: StandardProfile) => {
    const seq = ++deployPreviewSeq.current;
    setDeployProfile(profile);
    setDeployServerId(undefined);
    setDeployPreview(null);
    setDeployOpen(true);
    try {
      const res = await previewStandardDeploy({ model_id: profile.model_id, profile_id: profile.id });
      if (seq !== deployPreviewSeq.current) return; // 弹窗已切到别的方案
      setDeployPreview(res.data.preview);
    } catch (e: any) {
      if (seq !== deployPreviewSeq.current) return;
      const detail = e?.response?.data?.detail;
      if (detail) message.warning(typeof detail === 'string' ? detail : '预览失败');
    }
  };

  const refreshDeployPreview = useCallback(async () => {
    if (!deployProfile) return;
    const seq = ++deployPreviewSeq.current;
    try {
      const res = await previewStandardDeploy({
        model_id: deployProfile.model_id,
        profile_id: deployProfile.id,
        target_server_id: deployServerId,
      });
      if (seq !== deployPreviewSeq.current) return;
      setDeployPreview(res.data.preview);
    } catch {
      if (seq !== deployPreviewSeq.current) return;
      setDeployPreview(null);
    }
  }, [deployProfile, deployServerId]);

  useEffect(() => {
    if (deployOpen) {
      const t = setTimeout(refreshDeployPreview, 200);
      return () => clearTimeout(t);
    }
  }, [deployOpen, refreshDeployPreview]);

  const submitDeploy = async () => {
    if (!deployProfile) return;
    setDeploying(true);
    try {
      await standardDeploy({
        model_id: deployProfile.model_id,
        profile_id: deployProfile.id,
        target_server_id: deployServerId,
      });
      message.success('部署已启动，到部署列表查看进度');
      setDeployOpen(false);
    } catch (e: any) {
      const detail = e?.response?.data?.detail;
      message.error(typeof detail === 'string' ? detail : '部署失败');
    } finally {
      setDeploying(false);
    }
  };

  const sourceLabel: Record<string, string> = {
    sediment: '自动沉淀', manual: '人工维护', recipe_adapted: '方案适配',
  };

  const columns = [
    {
      title: '模型',
      dataIndex: 'model_name',
      key: 'model_name',
      render: (text: string, r: StandardProfile) => (
        <span className="flex items-center gap-1.5 font-medium" style={{ color: 'var(--text)' }}>
          {text || `#${r.model_id}`}
        </span>
      ),
    },
    { title: '机型', dataIndex: 'gpu_type', key: 'gpu_type', render: (t: string) => <Tag className="!m-0">{t}</Tag> },
    {
      title: '镜像',
      dataIndex: 'image_ref',
      key: 'image_ref',
      ellipsis: true,
      render: (t: string) => <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>{t.split('/').pop() || t}</span>,
    },
    { title: '卡数', dataIndex: 'gpu_count', key: 'gpu_count' },
    {
      title: '验证状态',
      key: 'verified',
      render: (_: unknown, r: StandardProfile) => r.verified ? (
        <Tag color="green" className="!m-0"><BadgeCheck size={12} className="inline mr-0.5 -mt-0.5" />成功 {r.success_count} 次</Tag>
      ) : (
        <Tag className="!m-0">未验证</Tag>
      ),
    },
    {
      title: '来源',
      dataIndex: 'source',
      key: 'source',
      render: (t: string, r: StandardProfile) => (
        <Space size={4}>
          <span className="text-xs">{sourceLabel[t] || t}</span>
          {r.is_locked && <Tag color="gold" className="!m-0">锁定</Tag>}
        </Space>
      ),
    },
    {
      title: '最后成功',
      dataIndex: 'last_success_at',
      key: 'last_success_at',
      render: (t: string | null) => (t ? new Date(t).toLocaleString('zh-CN', { hour12: false }) : '—'),
    },
    {
      title: '操作',
      key: 'action',
      render: (_: unknown, r: StandardProfile) => (
        <Space size={0}>
          <Tooltip title={r.is_locked ? '解锁' : '锁定（部署成功不覆盖参数）'}>
            <Button type="text" size="small" icon={r.is_locked ? <Lock size={14} /> : <LockOpen size={14} />} onClick={() => handleLock(r)} />
          </Tooltip>
          <Tooltip title="详情"><Button type="text" size="small" icon={<Eye size={14} />} onClick={() => { setCurrent(r); setDetailOpen(true); }} /></Tooltip>
          <Tooltip title="编辑参数"><Button type="text" size="small" icon={<BookMarked size={14} />} onClick={() => openEdit(r)} /></Tooltip>
          <Tooltip title="直接部署"><Button type="text" size="small" icon={<Rocket size={14} />} onClick={() => openDeploy(r)} /></Tooltip>
          <Tooltip title="删除"><Button type="text" size="small" danger icon={<Trash2 size={14} />} onClick={() => handleDelete(r)} /></Tooltip>
        </Space>
      ),
    },
  ];

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.35 }} className="page-fade-in">
      <div className="mb-6">
        <div className="flex items-center gap-3 mb-1">
          <div className="w-10 h-10 rounded-xl bg-primary/[0.10] flex items-center justify-center">
            <BookMarked size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>标准方案</h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              模型 × 机型 × 镜像 的验证过的部署参数；成功部署自动沉淀，锁定后不被覆盖
            </p>
          </div>
        </div>
      </div>

      <div className="flex items-center gap-3 mb-4" style={{ maxWidth: 560 }}>
        <Input.Search placeholder="搜索模型 / 机型 / 镜像" allowClear value={filter} onChange={(e) => setFilter(e.target.value)} />
        <Select
          allowClear
          placeholder="按机型"
          value={gpuFilter}
          onChange={setGpuFilter}
          style={{ minWidth: 140 }}
          options={gpuTypes.map((g) => ({ value: g, label: g }))}
        />
      </div>

      <div className="overflow-hidden" style={{ borderRadius: 20, background: 'var(--bg-card)', border: '1px solid var(--border)' }}>
        <Table
          columns={columns}
          dataSource={filtered}
          rowKey="id"
          loading={loading}
          pagination={{ pageSize: 10, showSizeChanger: false }}
        />
      </div>

      {/* 详情抽屉 */}
      <Drawer
        title={current ? `${current.model_name} · ${current.gpu_type}` : ''}
        open={detailOpen}
        onClose={() => setDetailOpen(false)}
        width={520}
      >
        {current && (
          <div className="space-y-4">
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label="模型">{current.model_name}</Descriptions.Item>
              <Descriptions.Item label="机型">{current.gpu_type}</Descriptions.Item>
              <Descriptions.Item label="镜像">{current.image_ref}</Descriptions.Item>
              <Descriptions.Item label="模板">{current.template_name || '自动'}</Descriptions.Item>
              <Descriptions.Item label="服务类型">{current.service_type}</Descriptions.Item>
              <Descriptions.Item label="卡数">{current.gpu_count}</Descriptions.Item>
              <Descriptions.Item label="端口基准">{current.base_port}</Descriptions.Item>
              <Descriptions.Item label="serve 风格">{current.is_vllm_serve_style ? 'vllm serve' : 'python3 -m'}</Descriptions.Item>
              <Descriptions.Item label="验证">{current.verified ? `成功 ${current.success_count} 次` : '未验证'}</Descriptions.Item>
              <Descriptions.Item label="锁定">{current.is_locked ? '是' : '否'}</Descriptions.Item>
              <Descriptions.Item label="来源">{sourceLabel[current.source] || current.source}</Descriptions.Item>
            </Descriptions>
            {current.vllm_command?.length > 0 && (
              <div>
                <div className="text-xs mb-1.5" style={{ color: 'var(--text-secondary)' }}>vLLM 启动参数</div>
                <pre className="p-3 rounded-xl text-xs overflow-auto" style={{ background: 'var(--bg)', maxHeight: 200 }}>
                  {current.vllm_command.join(' ')}
                </pre>
              </div>
            )}
            {/* 完整启动命令 + 挂载文件检查 */}
            <div>
              <div className="text-xs mb-1.5" style={{ color: 'var(--text-secondary)' }}>启动命令（按该机型第一台服务器渲染）</div>
              <CommandPreviewCard preview={cmdPreview} loading={cmdLoading} />
            </div>
          </div>
        )}
      </Drawer>

      {/* 编辑弹窗 */}
      <Modal
        title={`编辑方案参数 — ${current?.model_name || ''} · ${current?.gpu_type || ''}`}
        open={editOpen}
        onCancel={() => setEditOpen(false)}
        onOk={submitEdit}
        okText="保存"
        cancelText="取消"
      >
        <div className="space-y-3 pt-2">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="text-xs block mb-1">卡数</label>
              <InputNumber min={1} max={16} value={editForm.gpu_count} onChange={(v) => setEditForm((f) => ({ ...f, gpu_count: v || 1 }))} style={{ width: '100%' }} />
            </div>
            <div>
              <label className="text-xs block mb-1">端口基准</label>
              <InputNumber min={10000} max={65535} value={editForm.base_port} onChange={(v) => setEditForm((f) => ({ ...f, base_port: v || 34001 }))} style={{ width: '100%' }} />
            </div>
          </div>
          <div>
            <label className="text-xs block mb-1">模板</label>
            <Select
              value={editForm.template_name || undefined}
              onChange={(v) => setEditForm((f) => ({ ...f, template_name: v }))}
              allowClear
              placeholder="自动"
              style={{ width: '100%' }}
              options={[
                { value: 'vllm-chat', label: 'vllm-chat' },
                { value: 'vllm-embedding', label: 'vllm-embedding' },
                { value: 'hb-serve-chat', label: 'hb-serve-chat' },
              ]}
            />
          </div>
          <div>
            <label className="text-xs block mb-1">vLLM 启动参数（每行一个 token）</label>
            <Input.TextArea
              rows={5}
              value={(editForm.vllm_command || []).join('\n')}
              onChange={(e) => setEditForm((f) => ({ ...f, vllm_command: e.target.value.split('\n').filter(Boolean) }))}
              placeholder={'/workspace/model\n--tensor-parallel-size\n2\n--max-model-len\n32768'}
            />
          </div>
          <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>
            保存后方案转「人工维护」；若未锁定，下次部署成功会以实测参数再次覆盖。
          </div>
        </div>
      </Modal>

      {/* 部署弹窗 */}
      <Modal
        title={`部署 — ${deployProfile?.model_name || ''} · ${deployProfile?.gpu_type || ''}`}
        open={deployOpen}
        onCancel={() => setDeployOpen(false)}
        onOk={submitDeploy}
        okText="部署"
        cancelText="取消"
        okButtonProps={{ loading: deploying, disabled: !deployPreview }}
      >
        {deployPreview ? (
          <Descriptions column={1} size="small" bordered className="pt-2">
            <Descriptions.Item label="服务器">{deployPreview.target_server.name} ({deployPreview.target_server.ip})</Descriptions.Item>
            <Descriptions.Item label="显卡">{deployPreview.gpus}（{deployPreview.gpu_count} 张）</Descriptions.Item>
            <Descriptions.Item label="端口">{deployPreview.port}</Descriptions.Item>
            <Descriptions.Item label="服务名">{deployPreview.service_name}</Descriptions.Item>
            <Descriptions.Item label="镜像">{deployPreview.image}</Descriptions.Item>
          </Descriptions>
        ) : (
          <div className="py-6 text-center">
            <Loader2 size={20} className="inline animate-spin mr-2" />
            <span className="text-sm" style={{ color: 'var(--text-secondary)' }}>正在组装部署参数...</span>
          </div>
        )}
        {deployPreview?.docker_run !== undefined && (
          <div className="mt-3">
            <CommandPreviewCard
              preview={{
                docker_run: deployPreview.docker_run || '',
                yaml_content: deployPreview.yaml_content || '',
                mounts: deployPreview.mounts || [],
                gpu_mode: deployPreview.gpu_mode || '',
                warnings: deployPreview.mount_warnings || [],
                service_name: deployPreview.service_name,
                port: deployPreview.port,
                gpus: deployPreview.gpus,
                error: deployPreview.command_error,
              }}
            />
          </div>
        )}
        {deployProfile && (
          <div className="mt-3">
            <label className="text-xs block mb-1">目标服务器（默认自动选择）</label>
            <Select
              allowClear
              placeholder="自动选择"
              value={deployServerId}
              onChange={setDeployServerId}
              style={{ width: '100%' }}
              options={servers
                .filter((s) => (s.gpu_name || '').toLowerCase().includes((deployProfile.gpu_type || '').toLowerCase()))
                .map((s) => ({ value: s.id, label: `${s.name} (${s.ip})` }))}
            />
          </div>
        )}
      </Modal>
    </motion.div>
  );
};

export default StandardProfilesPage;

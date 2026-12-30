import React, { useState, useEffect, useRef } from 'react';
import { motion } from 'framer-motion';
import { Table, Button, Form, Input, InputNumber, message, Space, Popconfirm, Modal, Drawer, Select, Tag } from 'antd';
import { Plus, Pencil, Trash2, RefreshCw, Brain, MapPin, Search } from 'lucide-react';
import { getModels, createModel, updateModel, deleteModel, getServers, getModelLocations, createModelLocation, deleteModelLocation, discoverModelOnServer, patchModelVram, getModelGpuEstimates, type ModelLocationPayload, type GpuEstimatesResponse, type GpuEstimateEntry } from '../../api';
import type { Model as ModelType, Server as ServerType } from '../../types';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { setAgentSelection } from '../../components/agent/useAgentPageContext';
import { isInteractiveTarget } from '../../components/agent/rowClick';
import DownloadTaskPanel, { ModelDownloadButton } from '../../components/DownloadTaskPanel';

const ModelPage: React.FC = () => {
  const [models, setModels] = useState<ModelType[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingModel, setEditingModel] = useState<ModelType | null>(null);
  const [form] = Form.useForm();
  const [locationDrawerOpen, setLocationDrawerOpen] = useState(false);
  const [locationModel, setLocationModel] = useState<ModelType | null>(null);
  const [locations, setLocations] = useState<ModelLocationPayload[]>([]);
  const [servers, setServers] = useState<ServerType[]>([]);
  const [locationLoading, setLocationLoading] = useState(false);
  const [locForm] = Form.useForm();
  const [gpuEstimates, setGpuEstimates] = useState<GpuEstimatesResponse | null>(null);
  const [refreshingWeight, setRefreshingWeight] = useState(false);
  const [vramForm] = Form.useForm();
  // 请求序号：快速切换模型 A→B 时丢弃 A 的慢响应，
  // 否则 B 的抽屉里显示 A 的位置列表，且删除按钮会误删 A 的位置记录
  const locDrawerSeq = useRef(0);
  // 当前选中行（供智能体上下文回显/行高亮共用一份状态）
  const selectedModelId = useAgentPanelStore(
    (state) => (state.pageContext.selected_ids?.model_id as number | undefined) ?? null,
  );

  const fetchModels = async () => {
    setLoading(true);
    try {
      const res = await getModels();
      setModels(res.data);
    } catch (e: any) {
      message.error('获取模型列表失败');
    }
    setLoading(false);
  };

  useEffect(() => {
    fetchModels();
  }, []);

  const handleSubmit = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    try {
      if (editingModel) {
        await updateModel(editingModel.id, values);
        message.success('更新成功');
      } else {
        await createModel(values);
        message.success('添加成功');
      }
      setModalOpen(false);
      setEditingModel(null);
      form.resetFields();
      fetchModels();
    } catch (e: any) {
      message.error('操作失败');
    }
  };

  const handleEdit = (record: ModelType) => {
    setEditingModel(record);
    form.setFieldsValue(record);
    setModalOpen(true);
  };

  const handleDelete = async (id: number) => {
    try {
      await deleteModel(id);
      message.success('删除成功');
      fetchModels();
    } catch (e: any) {
      message.error('删除失败');
    }
  };

  const openLocationDrawer = async (record: ModelType) => {
    setLocationModel(record);
    setLocationDrawerOpen(true);
    setLocationLoading(true);
    // 跨模型状态隔离：上一个模型填的表单值不能带进新模型的抽屉
    locForm.resetFields();
    vramForm.resetFields();
    const seq = ++locDrawerSeq.current;
    try {
      const [locRes, srvRes, estRes] = await Promise.all([
        getModelLocations(record.id),
        getServers(),
        getModelGpuEstimates(record.id).catch(() => null),
      ]);
      if (seq !== locDrawerSeq.current) return;
      setLocations(locRes.data);
      setServers(srvRes.data);
      setGpuEstimates(estRes?.data ?? null);
    } catch (e) {
      if (seq !== locDrawerSeq.current) return;
      message.error('加载模型分布失败');
    }
    if (seq === locDrawerSeq.current) setLocationLoading(false);
  };

  const handleAddLocation = async () => {
    if (!locationModel) return;
    const values = await locForm.validateFields().catch(() => null);
    if (!values) return;
    try {
      await createModelLocation(locationModel.id, values);
      message.success('已登记');
      locForm.resetFields();
      openLocationDrawer(locationModel);
    } catch (e) {
      message.error('登记失败');
    }
  };

  const handleRemoveLocation = async (locationId: number) => {
    if (!locationModel) return;
    try {
      await deleteModelLocation(locationModel.id, locationId);
      message.success('已删除');
      openLocationDrawer(locationModel);
    } catch (e) {
      message.error('删除失败');
    }
  };

  const handleDiscover = async (serverId: number) => {
    if (!locationModel) return;
    try {
      const res = await discoverModelOnServer(locationModel.id, serverId);
      if (res.data?.found) {
        message.success(`发现模型: ${res.data.path}`);
        openLocationDrawer(locationModel);
      } else {
        message.info('未在常见目录中发现该模型');
      }
    } catch (e) {
      message.error('探测失败');
    }
  };

  const handlePatchVram = async () => {
    if (!locationModel) return;
    const values = await vramForm.validateFields().catch(() => null);
    if (!values) return;
    const payload: any = {};
    if (values.weight_bytes !== undefined && values.weight_bytes !== null) payload.weight_bytes = values.weight_bytes;
    if (values.vram_overhead_gb !== undefined && values.vram_overhead_gb !== null) payload.vram_overhead_gb = values.vram_overhead_gb;
    if (values.vram_override_gb !== undefined && values.vram_override_gb !== null) payload.vram_override_gb = values.vram_override_gb;
    if (Object.keys(payload).length === 0) {
      message.info('未修改任何字段');
      return;
    }
    try {
      await patchModelVram(locationModel.id, payload);
      message.success('已更新');
      vramForm.resetFields();
      openLocationDrawer(locationModel);
    } catch (e) {
      message.error('更新失败');
    }
  };

  const columns = [
    {
      title: '模型名',
      dataIndex: 'name',
      key: 'name',
      render: (text: string) => (
        <span className="flex items-center gap-2">
          <Brain size={16} className="text-text-muted" />
          <span className="font-medium" style={{ color: 'var(--text)' }}>{text}</span>
        </span>
      ),
    },
    {
      title: '模型目录',
      dataIndex: 'path',
      key: 'path',
      ellipsis: true,
      render: (v: string) => <span className="font-mono text-sm">{v}</span>,
    },
    {
      title: 'GPU 需求',
      dataIndex: 'gpu_required',
      key: 'gpu_required',
      render: (v: number) => <span className="text-sm font-medium">{v} 卡</span>,
    },
    { title: '模型大小', dataIndex: 'size', key: 'size' },
    {
      title: '操作',
      key: 'action',
      render: (_: any, record: ModelType) => (
        <Space size={4}>
          <Button type="text" size="small" icon={<MapPin size={14} />} onClick={() => openLocationDrawer(record)}>
            分布
          </Button>
          <Button type="text" size="small" icon={<Pencil size={14} />} onClick={() => handleEdit(record)}>
            编辑
          </Button>
          <Popconfirm title="确认删除?" onConfirm={() => handleDelete(record.id)}>
            <Button type="text" size="small" danger icon={<Trash2 size={14} />} />
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.35 }}
      className="page-fade-in"
    >
      {/* Page Header */}
      <div className="flex items-center justify-between mb-8">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-primary/[0.10] flex items-center justify-center">
            <Brain size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>
              模型管理
            </h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              管理 AI 模型库，配置模型参数与 GPU 需求
            </p>
          </div>
        </div>
        <Space size={8}>
          <Button
            type="text"
            icon={<RefreshCw size={16} />}
            onClick={fetchModels}
            loading={loading}
          >
            刷新
          </Button>
          <ModelDownloadButton onCreated={fetchModels} />
          <Button
            type="primary"
            icon={<Plus size={16} />}
            onClick={() => { setEditingModel(null); form.resetFields(); setModalOpen(true); }}
          >
            添加模型
          </Button>
        </Space>
      </div>

      {/* v0.0.4: 下载任务进度（有任务时显示） */}
      <DownloadTaskPanel kind="model" onTaskDone={fetchModels} />

      {/* Table Card */}
      <div
        className="overflow-hidden"
        style={{
          borderRadius: '20px',
          background: 'var(--bg-card)',
          border: '1px solid var(--border)',
          boxShadow: '0 2px 12px rgba(0,0,0,0.04), 0 1px 3px rgba(0,0,0,0.03)',
        }}
      >
        <Table
          columns={columns}
          dataSource={models}
          rowKey="id"
          loading={loading}
          pagination={false}
          rowClassName={(record) => (record.id === selectedModelId ? 'agent-selected-row' : '')}
          onRow={(record) => ({
            onClick: (e) => {
              if (isInteractiveTarget(e.target)) return;
              setAgentSelection(
                { model_id: record.id },
                { name: record.name },
                `模型 ${record.name}`,
              );
            },
          })}
        />
      </div>

      {/* Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <Brain size={18} className="text-primary" />
            <span>{editingModel ? '编辑模型' : '添加模型'}</span>
          </div>
        }
        open={modalOpen}
        onOk={handleSubmit}
        onCancel={() => { setModalOpen(false); setEditingModel(null); }}
      >
        <Form form={form} layout="vertical" className="mt-4">
          <Form.Item name="name" label="模型名" rules={[{ required: true, message: '请输入模型名' }]}>
            <Input />
          </Form.Item>
          <Form.Item name="path" label="模型目录" rules={[{ required: true, message: '请输入模型目录' }]}>
            <Input placeholder="/models/xxx" />
          </Form.Item>
          <Form.Item name="key_path" label="Key 文件路径">
            <Input placeholder="例: /Users/liuquan/keylist/key-5years" />
          </Form.Item>
          <Form.Item name="gpu_required" label="GPU 需求" rules={[{ required: true, message: '请输入GPU需求' }]}>
            <InputNumber min={1} style={{ width: '100%' }} placeholder="所需 GPU 卡数" />
          </Form.Item>
          <Form.Item name="size" label="模型大小">
            <Input placeholder="例: 35B" />
          </Form.Item>
        </Form>
      </Modal>

      {/* Location Drawer */}
      <Drawer
        title={
          <div className="flex items-center gap-2">
            <MapPin size={18} className="text-primary" />
            <span>模型分布 · {locationModel?.name}</span>
          </div>
        }
        width={720}
        open={locationDrawerOpen}
        onClose={() => setLocationDrawerOpen(false)}
      >
        <div className="space-y-6">
          <div>
            <div className="text-sm font-medium mb-2">已登记位置</div>
            <Table
              size="small"
              loading={locationLoading}
              dataSource={locations}
              rowKey="id"
              pagination={false}
              columns={[
                {
                  title: '服务器',
                  dataIndex: 'server_id',
                  render: (v: number) => {
                    const s = servers.find((s) => s.id === v);
                    return s ? `${s.name} (${s.ip})` : `#${v}`;
                  },
                },
                { title: '路径', dataIndex: 'path', render: (v: string) => <span className="font-mono text-xs">{v}</span> },
                {
                  title: '来源',
                  dataIndex: 'source',
                  render: (v: string) => <Tag color={v === 'discovered' ? 'blue' : 'green'}>{v}</Tag>,
                },
                {
                  title: '卡数估算',
                  key: 'estimate',
                  render: (_: any, record: ModelLocationPayload) => {
                    const entry = gpuEstimates?.estimates?.find((e) => e.server_ids.includes(record.server_id));
                    if (!entry) return <span className="text-xs text-text-muted">-</span>;
                    if (entry.cards === null) {
                      return (
                        <span className="text-xs text-amber-600" title={entry.gpu_name_raw || entry.gpu_name || ''}>
                          未知（{entry.gpu_name || '未探测机型'}，需 detect-gpu）
                        </span>
                      );
                    }
                    return (
                      <span className="text-xs" title={entry.gpu_name_raw || ''}>
                        {entry.gpu_name || '未知机型'} · {entry.cards} 卡 · 需 {entry.needed_vram_gb}GB
                      </span>
                    );
                  },
                },
                {
                  title: '操作',
                  key: 'op',
                  render: (_: any, record: ModelLocationPayload) => (
                    <Space size={4}>
                      <Button type="text" size="small" icon={<Search size={12} />} onClick={() => handleDiscover(record.server_id)}>
                        重探测
                      </Button>
                      <Popconfirm title="删除该位置?" onConfirm={() => handleRemoveLocation(record.id)}>
                        <Button type="text" size="small" danger icon={<Trash2 size={12} />} />
                      </Popconfirm>
                    </Space>
                  ),
                },
              ]}
            />
          </div>

          <div>
            <div className="text-sm font-medium mb-2">登记新位置</div>
            <Form form={locForm} layout="inline" className="mb-2">
              <Form.Item name="server_id" rules={[{ required: true, message: '选服务器' }]} style={{ minWidth: 200 }}>
                <Select placeholder="服务器" options={servers.map((s) => ({ value: s.id, label: `${s.name} (${s.ip})` }))} />
              </Form.Item>
              <Form.Item name="path" rules={[{ required: true, message: '输入路径' }]} style={{ minWidth: 260 }}>
                <Input placeholder="/data/models/xxx" />
              </Form.Item>
              <Button type="primary" onClick={handleAddLocation}>登记</Button>
            </Form>
          </div>

          <div>
            <div className="text-sm font-medium mb-2 flex items-center gap-2">
              <span>多机型卡数估算</span>
              {gpuEstimates?.weight_bytes ? (
                <span className="text-xs text-text-muted">
                  权重 {Math.round(gpuEstimates.weight_bytes / 1e9)}GB
                  {gpuEstimates.weight_source === 'measured' ? '（实测）' : ''}
                </span>
              ) : (
                <span className="text-xs text-amber-600">权重未实测，无法估算卡数</span>
              )}
              <Button
                size="small"
                icon={<RefreshCw size={12} />}
                loading={refreshingWeight}
                onClick={async () => {
                  if (!locationModel) return;
                  setRefreshingWeight(true);
                  try {
                    const res = await getModelGpuEstimates(locationModel.id, true);
                    setGpuEstimates(res.data);
                    const m = models.find((m) => m.id === locationModel.id);
                    if (m && res.data.weight_bytes) {
                      // 用新对象替换而非直接改引用属性（React 状态不可变约定）
                      setModels(models.map((x) => x.id === m.id ? { ...x, weight_bytes: res.data.weight_bytes } : x));
                    }
                    message.success(res.data.weight_bytes ? '已实测' : '所有服务器均未找到该模型');
                  } catch (e) {
                    message.error('实测失败');
                  }
                  setRefreshingWeight(false);
                }}
              >
                SSH 实测权重
              </Button>
            </div>
            {gpuEstimates?.estimates?.length ? (
              <Table
                size="small"
                pagination={false}
                dataSource={gpuEstimates.estimates}
                rowKey={(r) => `${r.gpu_name}-${r.gpu_memory_mi ?? 0}`}
                columns={[
                  {
                    title: '显卡',
                    dataIndex: 'gpu_name',
                    render: (v: string, r: GpuEstimateEntry) => (
                      <span className="font-mono text-xs" title={r.gpu_name_raw || v}>{v || '未知'}</span>
                    ),
                  },
                  { title: '单卡显存', dataIndex: 'gpu_memory_gb', render: (v: number | null) => v ? `${v} GB` : '-' },
                  { title: '涉及服务器', dataIndex: 'server_ids', render: (ids: number[]) => ids.length + ' 台' },
                  { title: '所需显存', dataIndex: 'needed_vram_gb', render: (v: number) => `${v} GB` },
                  {
                    title: '预估卡数',
                    dataIndex: 'cards',
                    render: (v: number | null) =>
                      v === null ? <span className="text-amber-600 text-xs">未知</span> : <span className="font-medium">{v} 卡</span>,
                  },
                ]}
              />
            ) : (
              <div className="text-xs text-text-muted">无可用估算（无服务器或权重未实测）</div>
            )}
          </div>

          <div>
            <div className="text-sm font-medium mb-2">显存参数（用于卡数估算）</div>
            <div className="text-xs text-text-muted mb-2">
              当前: weight_bytes={locationModel?.weight_bytes ?? '未填'} / overhead={locationModel?.vram_overhead_gb ?? 15}GB / override={locationModel?.vram_override_gb ?? '未填'}
            </div>
            <Form form={vramForm} layout="inline">
              <Form.Item name="weight_bytes" label="权重字节">
                <InputNumber placeholder="例如 80000000000" style={{ width: 180 }} />
              </Form.Item>
              <Form.Item name="vram_overhead_gb" label="Overhead (GB)">
                <InputNumber placeholder="默认 15" style={{ width: 120 }} />
              </Form.Item>
              <Form.Item name="vram_override_gb" label="Override (GB)">
                <InputNumber placeholder="人工更正" style={{ width: 140 }} />
              </Form.Item>
              <Button onClick={handlePatchVram}>更新</Button>
            </Form>
          </div>
        </div>
      </Drawer>
    </motion.div>
  );
};

export default ModelPage;

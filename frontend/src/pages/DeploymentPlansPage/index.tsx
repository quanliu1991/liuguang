import React, { useEffect, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import {
  Table, Button, Space, Modal, message, Tag, Tooltip, Drawer, Form,
  Input, InputNumber, Select, Alert, Descriptions,
} from 'antd';
import {
  BookMarked, Trash2, Rocket, Eye, Loader2, Plus, Search,
} from 'lucide-react';
import {
  listDeploymentPlans, saveDeploymentPlan, deleteDeploymentPlan,
  previewDeployFromPlan, deployFromPlan, getDeployments, getServers,
} from '../../api';
import type { DeploymentPlan, DeployPlanPreview } from '../../api';
import type { Deployment, Server } from '../../types';

const DeploymentPlansPage: React.FC = () => {
  const [plans, setPlans] = useState<DeploymentPlan[]>([]);
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [servers, setServers] = useState<Server[]>([]);
  const [loading, setLoading] = useState(false);
  const [filter, setFilter] = useState('');

  // 详情 Drawer
  const [detailOpen, setDetailOpen] = useState(false);
  const [currentPlan, setCurrentPlan] = useState<DeploymentPlan | null>(null);

  // 保存弹窗
  const [saveOpen, setSaveOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveForm] = Form.useForm();

  // 部署弹窗
  const [deployOpen, setDeployOpen] = useState(false);
  const [deployPlan, setDeployPlan] = useState<DeploymentPlan | null>(null);
  const [deployLoading, setDeployLoading] = useState(false);
  const [deploySubmitting, setDeploySubmitting] = useState(false);
  const [deployPreview, setDeployPreview] = useState<DeployPlanPreview | null>(null);
  const [deployForm] = Form.useForm();
  const deployPreviewSeq = useRef(0);
  const deployDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const unmountedRef = useRef(false);

  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
      if (deployDebounceRef.current) clearTimeout(deployDebounceRef.current);
    };
  }, []);

  const fetchData = async () => {
    setLoading(true);
    try {
      const [plansRes, depRes, srvRes] = await Promise.all([
        listDeploymentPlans(),
        getDeployments(),
        getServers(),
      ]);
      setPlans(plansRes.data || []);
      setDeployments(depRes.data || []);
      setServers(srvRes.data || []);
    } catch {
      message.error('加载方案库失败');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { fetchData(); }, []);

  const handleOpenSave = () => {
    saveForm.resetFields();
    setSaveOpen(true);
  };

  const handleSubmitSave = async () => {
    const values = await saveForm.validateFields();
    setSaving(true);
    try {
      await saveDeploymentPlan({
        deployment_id: values.deployment_id,
        name: values.name || undefined,
        description: values.description || undefined,
      });
      message.success('方案已保存');
      setSaveOpen(false);
      fetchData();
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '保存失败');
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: number, name: string) => {
    Modal.confirm({
      title: `删除方案 "${name}"？`,
      content: '只删除方案库中的记录，不影响任何运行中的部署实例。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteDeploymentPlan(id);
          message.success('已删除');
          fetchData();
        } catch {
          message.error('删除失败');
        }
      },
    });
  };

  const handleOpenDetail = (plan: DeploymentPlan) => {
    setCurrentPlan(plan);
    setDetailOpen(true);
  };

  // ====== 从方案部署 ======
  const handleOpenDeploy = (plan: DeploymentPlan) => {
    setDeployPlan(plan);
    setDeployPreview(null);
    deployForm.resetFields();
    // 默认选第一台在线服务器（离线机器部署必失败）
    const other = servers.find((s) => s.status === 'online') || servers[0];
    if (other) {
      deployForm.setFieldsValue({ target_server_id: other.id, service_name: '', gpus: '', port: undefined });
      handlePreviewDeploy(plan.id, other.id);
    }
    setDeployOpen(true);
  };

  const handlePreviewDeploy = async (planId: number, targetServerId: number) => {
    // 请求序号守卫：慢响应晚到不能覆盖新请求的结果
    const seq = ++deployPreviewSeq.current;
    setDeployLoading(true);
    try {
      const values = deployForm.getFieldsValue();
      const res = await previewDeployFromPlan(planId, {
        target_server_id: targetServerId,
        service_name: values.service_name || undefined,
        gpus: values.gpus || undefined,
        port: values.port ?? undefined,
      });
      if (seq !== deployPreviewSeq.current || unmountedRef.current) return;
      setDeployPreview(res.data);
    } catch (e: any) {
      if (seq !== deployPreviewSeq.current || unmountedRef.current) return;
      message.error(e?.response?.data?.detail || '组装部署参数失败');
      setDeployPreview(null);
    } finally {
      if (seq === deployPreviewSeq.current) setDeployLoading(false);
    }
  };

  const handleDeployFormChange = () => {
    // 300ms 防抖：每个键入字符都触发一次 preview 请求会打爆后端（组装含 DB 查询）
    if (deployDebounceRef.current) clearTimeout(deployDebounceRef.current);
    deployDebounceRef.current = setTimeout(() => {
      const values = deployForm.getFieldsValue();
      if (values.target_server_id && deployPlan) {
        handlePreviewDeploy(deployPlan.id, values.target_server_id);
      }
    }, 300);
  };

  const handleSubmitDeploy = async () => {
    if (!deployPlan || !deployPreview) return;
    setDeploySubmitting(true);
    try {
      await deployFromPlan(deployPlan.id, {
        target_server_id: deployPreview.server_id,
        service_name: deployPreview.service_name,
        gpus: deployPreview.gpus,
        port: deployPreview.port,
      });
      message.success(`部署已启动: ${deployPreview.service_name}，请到部署列表查看进度`);
      setDeployOpen(false);
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '部署失败');
    } finally {
      setDeploySubmitting(false);
    }
  };

  // 过滤
  const filteredPlans = plans.filter((p) => {
    if (!filter) return true;
    const kw = filter.toLowerCase();
    return (
      p.name.toLowerCase().includes(kw) ||
      p.image.toLowerCase().includes(kw) ||
      p.model_name.toLowerCase().includes(kw) ||
      p.source_service_name.toLowerCase().includes(kw) ||
      (p.description || '').toLowerCase().includes(kw)
    );
  });

  const columns = [
    { title: '方案名', dataIndex: 'name', key: 'name',
      render: (text: string, r: DeploymentPlan) => (
        <div className="flex flex-col">
          <span className="font-medium" style={{ color: 'var(--text)' }}>{text}</span>
          {r.description && (
            <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>{r.description}</span>
          )}
        </div>
      ),
    },
    { title: '模型', dataIndex: 'model_name', key: 'model_name',
      render: (text: string, r: DeploymentPlan) => (
        <Space size={4}>
          <span>{text || '-'}</span>
          {r.model_missing && <Tag color="warning">模型缺失</Tag>}
        </Space>
      ),
    },
    { title: '镜像', dataIndex: 'image', key: 'image',
      ellipsis: true,
      render: (text: string) => <code className="text-xs" style={{ color: 'var(--text-secondary)' }}>{text}</code>,
    },
    { title: '源服务', dataIndex: 'source_service_name', key: 'source_service_name',
      render: (text: string, r: DeploymentPlan) => (
        <div className="flex flex-col">
          <span>{text || '-'}</span>
          {r.source_server_name && (
            <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>{r.source_server_name}</span>
          )}
        </div>
      ),
    },
    { title: 'GPU 数', dataIndex: 'gpu_count', key: 'gpu_count', width: 80 },
    { title: '端口', dataIndex: 'port', key: 'port', width: 80 },
    { title: '模板', dataIndex: 'template_name', key: 'template_name',
      render: (text: string) => text ? <Tag>{text}</Tag> : '-',
    },
    { title: '创建时间', dataIndex: 'created_at', key: 'created_at', width: 160,
      render: (text: string | null) => text ? new Date(text).toLocaleString('zh-CN') : '-',
    },
    {
      title: '操作',
      key: 'actions',
      width: 160,
      render: (_: unknown, record: DeploymentPlan) => (
        <Space size={0}>
          <Tooltip title="部署此方案">
            <Button type="text" size="small" icon={<Rocket size={14} />} onClick={() => handleOpenDeploy(record)} />
          </Tooltip>
          <Tooltip title="查看详情">
            <Button type="text" size="small" icon={<Eye size={14} />} onClick={() => handleOpenDetail(record)} />
          </Tooltip>
          <Tooltip title="删除方案">
            <Button type="text" size="small" danger icon={<Trash2 size={14} />} onClick={() => handleDelete(record.id, record.name)} />
          </Tooltip>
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
      <div className="mb-8">
        <div className="flex items-center gap-3 mb-2">
          <div className="w-10 h-10 rounded-xl bg-primary/[0.10] flex items-center justify-center">
            <BookMarked size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>
              部署方案库
            </h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              持久保存已删部署的部署方式；可一键实例化到其他空闲资源
            </p>
          </div>
        </div>
      </div>

      {/* Toolbar */}
      <div className="flex items-center justify-between mb-5">
        <div className="flex items-center gap-2.5">
          <BookMarked size={18} className="text-text-muted" />
          <span className="text-xs px-2 py-0.5 rounded-full bg-primary/[0.08] text-primary font-medium">
            {filteredPlans.length} / {plans.length}
          </span>
          <span className="flex items-center gap-1.5 text-xs" style={{ color: 'var(--text-secondary)' }}>
            <Search size={12} className="ml-2" />
            <input
              className="px-2 py-1 rounded-lg text-sm border focus:outline-none focus:ring-1 focus:ring-primary"
              style={{ background: 'var(--bg-card)', color: 'var(--text)', borderColor: 'var(--border)', width: 200 }}
              placeholder="按名称/镜像/模型过滤"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
          </span>
        </div>
        <Button type="primary" icon={<Plus size={14} />} onClick={handleOpenSave}>
          从部署保存方案
        </Button>
      </div>

      <Table
        rowKey="id"
        columns={columns}
        dataSource={filteredPlans}
        loading={loading}
        pagination={{ pageSize: 20, showTotal: (t) => `共 ${t} 条` }}
      />

      {/* Save Modal */}
      <Modal
        title={<div className="flex items-center gap-2"><BookMarked size={16} className="text-primary" /><span>从部署保存方案</span></div>}
        open={saveOpen}
        onCancel={() => setSaveOpen(false)}
        onOk={handleSubmitSave}
        confirmLoading={saving}
        okText="保存"
        cancelText="取消"
        width={520}
      >
        <Form form={saveForm} layout="vertical" className="mt-4">
          <Form.Item
            name="deployment_id"
            label="源部署"
            rules={[{ required: true, message: '请选择要保存的部署' }]}
          >
            <Select
              placeholder="选择要保存为方案的部署"
              showSearch
              optionFilterProp="label"
              options={deployments.map((d) => ({
                value: d.id,
                label: `${d.service_name} (id=${d.id}${d.status ? `, ${d.status}` : ''})`,
              }))}
            />
          </Form.Item>
          <Form.Item name="name" label="方案名" tooltip="留空 = 使用源服务名">
            <Input placeholder="留空自动" allowClear />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} placeholder="可选" />
          </Form.Item>
        </Form>
      </Modal>

      {/* Deploy Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <Rocket size={16} className="text-blue-500" />
            <span>从方案部署{deployPlan ? `：${deployPlan.name}` : ''}</span>
          </div>
        }
        open={deployOpen}
        onCancel={() => setDeployOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setDeployOpen(false)}>取消</Button>,
          <Button
            key="submit"
            type="primary"
            loading={deploySubmitting}
            disabled={!deployPreview}
            onClick={handleSubmitDeploy}
          >
            开始部署
          </Button>,
        ]}
        width={560}
      >
        <Form form={deployForm} layout="vertical" onValuesChange={handleDeployFormChange} className="mt-4">
          <Form.Item
            name="target_server_id"
            label="目标服务器"
            rules={[{ required: true, message: '请选择目标服务器' }]}
          >
            <Select
              placeholder="选择目标服务器"
              options={servers.map((s) => ({
                value: s.id,
                label: `${s.name} (${s.ip})`,
              }))}
            />
          </Form.Item>
          <div className="grid grid-cols-3 gap-3">
            <Form.Item name="service_name" label="新服务名" tooltip="留空 = 自动 <源名>-from-plan">
              <Input placeholder="留空自动" allowClear />
            </Form.Item>
            <Form.Item name="gpus" label="GPU" tooltip="留空 = 自动选 N 张空闲（N = 方案 GPU 数）">
              <Input placeholder="如 0,1" allowClear />
            </Form.Item>
            <Form.Item name="port" label="端口" tooltip="留空 = 复用方案端口，占用则 +1">
              <InputNumber placeholder="自动" style={{ width: '100%' }} min={1} max={65535} />
            </Form.Item>
          </div>
        </Form>

        {deployLoading && (
          <div className="mt-2 text-gray-500 text-sm flex items-center gap-2">
            <Loader2 size={14} className="animate-spin" />
            正在组装部署参数（探测空闲 GPU / 端口）...
          </div>
        )}

        {deployPreview && (
          <div className="mt-4 p-3 rounded-xl bg-blue-50/60 text-sm space-y-1.5">
            <div className="font-medium text-blue-700 mb-2">部署参数预览</div>
            <div><span className="text-gray-500">服务名：</span>{deployPreview.service_name}</div>
            <div><span className="text-gray-500">镜像：</span><code className="text-xs">{deployPreview.image}</code></div>
            <div><span className="text-gray-500">GPU：</span>{deployPreview.gpus}</div>
            <div><span className="text-gray-500">端口：</span>{deployPreview.port}</div>
            {deployPreview._target_model_missing && (
              <Alert
                className="mt-2"
                type="warning"
                showIcon
                message="目标服务器未登记该模型"
                description="部署时若远端路径不存在，会自动从源模型路径 rsync 同步到 /opt/models/<模型名>（首次部署可能耗时较长）。"
              />
            )}
          </div>
        )}
      </Modal>

      {/* Detail Drawer */}
      <Drawer
        title={`方案详情：${currentPlan?.name || ''}`}
        open={detailOpen}
        onClose={() => setDetailOpen(false)}
        width={640}
      >
        {currentPlan && (
          <div className="space-y-4">
            <Descriptions bordered column={2} size="small">
              <Descriptions.Item label="方案名" span={2}>{currentPlan.name}</Descriptions.Item>
              <Descriptions.Item label="描述" span={2}>{currentPlan.description || '-'}</Descriptions.Item>
              <Descriptions.Item label="模型" span={2}>
                {currentPlan.model_name || '-'}{currentPlan.model_missing && <Tag color="warning" className="ml-2">模型缺失</Tag>}
              </Descriptions.Item>
              <Descriptions.Item label="源模型路径" span={2}>
                <code className="text-xs">{currentPlan.source_model_path || '-'}</code>
              </Descriptions.Item>
              <Descriptions.Item label="镜像" span={2}>
                <code className="text-xs">{currentPlan.image}</code>
              </Descriptions.Item>
              <Descriptions.Item label="GPU 数">{currentPlan.gpu_count}</Descriptions.Item>
              <Descriptions.Item label="端口">{currentPlan.port || '-'}</Descriptions.Item>
              <Descriptions.Item label="模板">{currentPlan.template_name || '-'}</Descriptions.Item>
              <Descriptions.Item label="服务类型">{currentPlan.service_type}</Descriptions.Item>
              <Descriptions.Item label="源服务名" span={2}>
                {currentPlan.source_service_name || '-'}
                {currentPlan.source_server_name && (
                  <span className="text-xs text-gray-500 ml-2">（来自 {currentPlan.source_server_name}）</span>
                )}
              </Descriptions.Item>
              <Descriptions.Item label="创建时间">
                {currentPlan.created_at ? new Date(currentPlan.created_at).toLocaleString('zh-CN') : '-'}
              </Descriptions.Item>
              <Descriptions.Item label="更新时间">
                {currentPlan.updated_at ? new Date(currentPlan.updated_at).toLocaleString('zh-CN') : '-'}
              </Descriptions.Item>
            </Descriptions>

            <div>
              <div className="text-sm font-medium mb-2">vLLM 参数</div>
              <pre className="p-3 rounded-xl overflow-auto bg-gray-50 text-xs" style={{ maxHeight: 200 }}>
                {JSON.stringify(currentPlan.vllm_flags, null, 2)}
              </pre>
            </div>

            <div>
              <div className="text-sm font-medium mb-2">容器环境变量（已过滤噪声）</div>
              <pre className="p-3 rounded-xl overflow-auto bg-gray-50 text-xs" style={{ maxHeight: 200 }}>
                {JSON.stringify(currentPlan.extra_env, null, 2)}
              </pre>
            </div>

            {currentPlan.yaml_content && (
              <div>
                <div className="text-sm font-medium mb-2">源部署容器信息（docker inspect JSON）</div>
                <pre className="p-3 rounded-xl overflow-auto bg-gray-50 text-xs" style={{ maxHeight: 240 }}>
                  {(() => {
                    try { return JSON.stringify(JSON.parse(currentPlan.yaml_content), null, 2); }
                    catch { return currentPlan.yaml_content; }
                  })()}
                </pre>
              </div>
            )}
          </div>
        )}
      </Drawer>
    </motion.div>
  );
};

export default DeploymentPlansPage;

import React, { useState, useEffect, useRef } from 'react';
import { motion } from 'framer-motion';
import { Table, Button, Form, Input, Switch, message, Space, Popconfirm, Modal, Drawer, Select, Tag } from 'antd';
import { Plus, Pencil, Trash2, RefreshCw, Package, MapPin, Search } from 'lucide-react';
import DownloadTaskPanel, { ImagePullButton } from '../../components/DownloadTaskPanel';
import {
  getImageVersions,
  createImageVersion,
  updateImageVersion,
  deleteImageVersion,
  getServers,
  getImageLocations,
  createImageLocation,
  deleteImageLocation,
  discoverImageLocations,
  type ImageLocationPayload,
} from '../../api';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { setAgentSelection } from '../../components/agent/useAgentPageContext';
import { isInteractiveTarget } from '../../components/agent/rowClick';

interface ImageVersion {
  id: number;
  name: string;
  version: string;
  image_url: string;
  is_latest: number;
  created_at: string;
}

interface ServerRow {
  id: number;
  name: string;
  ip: string;
}

const ImagePage: React.FC = () => {
  const [images, setImages] = useState<ImageVersion[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingImage, setEditingImage] = useState<ImageVersion | null>(null);
  const [form] = Form.useForm();
  const [locationDrawerOpen, setLocationDrawerOpen] = useState(false);
  const [locationImage, setLocationImage] = useState<ImageVersion | null>(null);
  const [locations, setLocations] = useState<ImageLocationPayload[]>([]);
  const [servers, setServers] = useState<ServerRow[]>([]);
  const [locationLoading, setLocationLoading] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [locForm] = Form.useForm();
  // 请求序号：快速切换镜像 A→B 时丢弃 A 的慢响应，
  // 防止 B 的抽屉显示 A 的位置列表、删除按钮误删 A 的记录
  const locDrawerSeq = useRef(0);
  const selectedImageId = useAgentPanelStore(
    (state) => (state.pageContext.selected_ids?.image_id as number | undefined) ?? null,
  );

  const fetchImages = async () => {
    setLoading(true);
    try {
      const res = await getImageVersions();
      setImages(res.data);
    } catch {
      message.error('获取镜像列表失败');
    }
    setLoading(false);
  };

  useEffect(() => {
    fetchImages();
  }, []);

  const openLocations = async (record: ImageVersion) => {
    setLocationImage(record);
    setLocationDrawerOpen(true);
    setLocationLoading(true);
    locForm.resetFields();
    locForm.setFieldsValue({ image_ref: record.image_url });
    const seq = ++locDrawerSeq.current;
    try {
      const [locRes, serverRes] = await Promise.all([
        getImageLocations(record.id),
        getServers(),
      ]);
      if (seq !== locDrawerSeq.current) return;
      setLocations(locRes.data || []);
      setServers(serverRes.data || []);
    } catch {
      if (seq !== locDrawerSeq.current) return;
      message.error('获取镜像分布失败');
    }
    if (seq === locDrawerSeq.current) setLocationLoading(false);
  };

  const handleSubmit = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    try {
      if (editingImage) {
        await updateImageVersion(editingImage.id, values);
        message.success('更新成功');
      } else {
        await createImageVersion(values);
        message.success('添加成功');
      }
      setModalOpen(false);
      setEditingImage(null);
      form.resetFields();
      fetchImages();
    } catch {
      message.error('操作失败');
    }
  };

  const handleEdit = (record: ImageVersion) => {
    setEditingImage(record);
    form.setFieldsValue(record);
    setModalOpen(true);
  };

  const handleDelete = async (id: number) => {
    try {
      await deleteImageVersion(id);
      message.success('删除成功');
      fetchImages();
    } catch {
      message.error('删除失败');
    }
  };

  const handleAddLocation = async () => {
    if (!locationImage) return;
    const values = await locForm.validateFields().catch(() => null);
    if (!values) return;
    try {
      await createImageLocation(locationImage.id, values);
      message.success('已登记');
      const locRes = await getImageLocations(locationImage.id);
      setLocations(locRes.data || []);
      locForm.setFieldsValue({ server_id: undefined });
    } catch {
      message.error('登记失败');
    }
  };

  const handleRemoveLocation = async (locationId: number) => {
    if (!locationImage) return;
    try {
      await deleteImageLocation(locationImage.id, locationId);
      message.success('已删除');
      const locRes = await getImageLocations(locationImage.id);
      setLocations(locRes.data || []);
    } catch {
      message.error('删除失败');
    }
  };

  const handleDiscover = async () => {
    if (!locationImage) return;
    setDiscovering(true);
    try {
      const res = await discoverImageLocations(locationImage.id);
      const hits = res.data?.servers?.length || 0;
      const misses = res.data?.not_found?.length || 0;
      const errs = res.data?.errors?.length || 0;
      message.success(`探测完成：命中 ${hits} 台，未找到 ${misses} 台${errs ? `，出错 ${errs} 台` : ''}`);
      const locRes = await getImageLocations(locationImage.id);
      setLocations(locRes.data || []);
    } catch (e: unknown) {
      const detail =
        e && typeof e === 'object' && 'code' in e && (e as { code?: string }).code === 'ECONNABORTED'
          ? '探测超时，请再试一次'
          : e && typeof e === 'object' && 'message' in e
            ? String((e as { message?: string }).message || '探测失败')
            : '探测失败';
      message.error(detail);
    }
    setDiscovering(false);
  };

  const columns = [
    {
      title: '镜像名称',
      dataIndex: 'name',
      key: 'name',
      render: (text: string) => (
        <span className="flex items-center gap-2">
          <Package size={16} className="text-text-muted" />
          <span className="font-medium" style={{ color: 'var(--text)' }}>{text}</span>
        </span>
      ),
    },
    {
      title: '版本',
      dataIndex: 'version',
      key: 'version',
      render: (v: string) => <span className="font-mono text-sm">{v}</span>,
    },
    {
      title: '镜像地址',
      dataIndex: 'image_url',
      key: 'image_url',
      ellipsis: true,
      render: (v: string) => <span className="font-mono text-xs">{v}</span>,
    },
    {
      title: '状态',
      dataIndex: 'is_latest',
      key: 'is_latest',
      render: (v: number) => (
        <span
          className="inline-flex items-center px-2.5 py-1 rounded-lg text-xs font-medium"
          style={{
            background: v ? 'rgba(16,185,129,0.1)' : 'rgba(107,114,128,0.08)',
            color: v ? '#059669' : '#6B7280',
          }}
        >
          {v ? '最新' : '旧版'}
        </span>
      ),
    },
    {
      title: '操作',
      key: 'action',
      render: (_: unknown, record: ImageVersion) => (
        <Space size={4}>
          <Button type="text" size="small" icon={<MapPin size={14} />} onClick={() => openLocations(record)}>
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
      <div className="flex items-center justify-between mb-8">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-primary/[0.10] flex items-center justify-center">
            <Package size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>
              镜像版本管理
            </h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              管理服务镜像，并登记各服务器上的分布
            </p>
          </div>
        </div>
        <Space size={8}>
          <Button
            type="text"
            icon={<RefreshCw size={16} />}
            onClick={fetchImages}
            loading={loading}
          >
            刷新
          </Button>
          <ImagePullButton onCreated={fetchImages} />
          <Button
            type="primary"
            icon={<Plus size={16} />}
            onClick={() => { setEditingImage(null); form.resetFields(); setModalOpen(true); }}
          >
            添加镜像
          </Button>
        </Space>
      </div>

      {/* v0.0.4: 镜像拉取任务进度（有任务时显示） */}
      <DownloadTaskPanel kind="image" onTaskDone={fetchImages} />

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
          dataSource={images}
          rowKey="id"
          loading={loading}
          pagination={false}
          rowClassName={(record) => (record.id === selectedImageId ? 'agent-selected-row' : '')}
          onRow={(record) => ({
            onClick: (e) => {
              if (isInteractiveTarget(e.target)) return;
              setAgentSelection(
                { image_id: record.id },
                { name: record.name },
                `镜像 ${record.name}:${record.version}`,
              );
            },
          })}
        />
      </div>

      <Modal
        title={
          <div className="flex items-center gap-2">
            <Package size={18} className="text-primary" />
            <span>{editingImage ? '编辑镜像' : '添加镜像'}</span>
          </div>
        }
        open={modalOpen}
        onOk={handleSubmit}
        onCancel={() => { setModalOpen(false); setEditingImage(null); }}
      >
        <Form form={form} layout="vertical" className="mt-4">
          <Form.Item name="name" label="镜像名称" rules={[{ required: true, message: '请输入名称' }]}>
            <Input placeholder="例: hb-serve-chat" />
          </Form.Item>
          <Form.Item name="version" label="版本" rules={[{ required: true, message: '请输入版本' }]}>
            <Input placeholder="例: R26C10" />
          </Form.Item>
          <Form.Item name="image_url" label="镜像地址" rules={[{ required: true, message: '请输入镜像地址' }]}>
            <Input placeholder="例: docker.das-security.cn/hb/hb-serve-chat-gpu:..." />
          </Form.Item>
          <Form.Item name="is_latest" label="设为最新" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>

      <Drawer
        title={
          <div className="flex items-center gap-2">
            <MapPin size={18} className="text-primary" />
            <span>镜像分布 · {locationImage?.name}:{locationImage?.version}</span>
          </div>
        }
        width={720}
        open={locationDrawerOpen}
        onClose={() => setLocationDrawerOpen(false)}
      >
        <div className="space-y-6">
          <div className="flex items-center justify-between">
            <div className="text-sm font-medium">已登记位置</div>
            <Button
              type="primary"
              ghost
              icon={<Search size={14} />}
              loading={discovering}
              onClick={handleDiscover}
            >
              全机探测
            </Button>
          </div>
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
                render: (v: number, record: ImageLocationPayload) => {
                  if (record.server_name) return `${record.server_name} (${record.server_ip || ''})`;
                  const s = servers.find((item) => item.id === v);
                  return s ? `${s.name} (${s.ip})` : `#${v}`;
                },
              },
              {
                title: '本机引用',
                dataIndex: 'image_ref',
                render: (v: string) => <span className="font-mono text-xs">{v}</span>,
              },
              {
                title: '来源',
                dataIndex: 'source',
                render: (v: string) => (
                  <Tag color={v === 'discovered' || v === 'scan' ? 'blue' : 'green'}>{v}</Tag>
                ),
              },
              {
                title: '操作',
                key: 'op',
                render: (_: unknown, record: ImageLocationPayload) => (
                  <Popconfirm title="删除该位置?" onConfirm={() => handleRemoveLocation(record.id)}>
                    <Button type="text" size="small" danger icon={<Trash2 size={12} />} />
                  </Popconfirm>
                ),
              },
            ]}
          />

          <div>
            <div className="text-sm font-medium mb-2">登记新位置</div>
            <Form form={locForm} layout="inline" className="mb-2">
              <Form.Item name="server_id" rules={[{ required: true, message: '选服务器' }]} style={{ minWidth: 200 }}>
                <Select
                  placeholder="服务器"
                  options={servers.map((s) => ({ value: s.id, label: `${s.name} (${s.ip})` }))}
                />
              </Form.Item>
              <Form.Item name="image_ref" rules={[{ required: true, message: '输入本机镜像引用' }]} style={{ minWidth: 280 }}>
                <Input placeholder="vllm/vllm-openai:v0.17.0" />
              </Form.Item>
              <Button type="primary" onClick={handleAddLocation}>登记</Button>
            </Form>
          </div>
        </div>
      </Drawer>
    </motion.div>
  );
};

export default ImagePage;

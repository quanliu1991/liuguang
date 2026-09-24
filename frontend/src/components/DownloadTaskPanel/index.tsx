import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Button, Card, message, Modal, Progress, Tag } from 'antd';
import { Download, Loader2, RefreshCw, XCircle, CheckCircle, AlertCircle, HardDrive, Package } from 'lucide-react';
import {
  cancelDownloadTask,
  createDownloadTask,
  listDownloadTasks,
  type DownloadTaskInfo,
} from '../../api';

const statusMeta: Record<string, { color: string; icon: React.ReactNode; text: string }> = {
  pending: { color: 'orange', icon: <Loader2 size={12} className="animate-spin" />, text: '等待' },
  running: { color: 'blue', icon: <Loader2 size={12} className="animate-spin" />, text: '进行中' },
  done: { color: 'green', icon: <CheckCircle size={12} />, text: '完成' },
  failed: { color: 'red', icon: <AlertCircle size={12} />, text: '失败' },
  canceled: { color: 'default', icon: <XCircle size={12} />, text: '已取消' },
};

interface DownloadTaskPanelProps {
  /** 限定服务器（模型页/镜像页触发时已知目标机） */
  serverId?: number;
  /** 限定类型：model | image；不传显示全部 */
  kind?: 'model' | 'image';
  /** 内嵌模式（无边框卡片壳） */
  bare?: boolean;
  /** 有任务完成时回调（外层刷新模型/镜像列表） */
  onTaskDone?: () => void;
}

/** 模型下载 / 镜像拉取任务面板：进度轮询 + 取消。 */
const DownloadTaskPanel: React.FC<DownloadTaskPanelProps> = ({ serverId, kind, bare = false, onTaskDone }) => {
  const [tasks, setTasks] = useState<DownloadTaskInfo[]>([]);
  const [loading, setLoading] = useState(false);
  const doneNotified = useRef<Set<number>>(new Set());

  const refresh = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const resp = await listDownloadTasks({
        server_id: serverId,
        kind,
      });
      setTasks(resp.data.tasks || []);
      // 通知外层：新出现的 done 任务
      const justDone = (resp.data.tasks || []).filter(
        (t) => t.status === 'done' && !doneNotified.current.has(t.id),
      );
      if (justDone.length) {
        justDone.forEach((t) => doneNotified.current.add(t.id));
        onTaskDone?.();
        message.success(
          justDone.length === 1
            ? `下载完成：${justDone[0].source_ref}`
            : `${justDone.length} 个下载任务完成`,
        );
      }
    } catch {
      // 静默失败：面板非核心路径
    } finally {
      if (!silent) setLoading(false);
    }
  }, [serverId, kind, onTaskDone]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // 有进行中任务时轮询
  const hasActive = tasks.some((t) => t.status === 'pending' || t.status === 'running');
  useEffect(() => {
    if (!hasActive) return;
    const timer = setInterval(() => refresh(true), 8000);
    return () => clearInterval(timer);
  }, [hasActive, refresh]);

  const handleCancel = async (task: DownloadTaskInfo) => {
    try {
      await cancelDownloadTask(task.id);
      message.success('已取消');
      refresh(true);
    } catch {
      message.error('取消失败');
    }
  };

  if (!tasks.length && !loading) {
    return bare ? null : (
      <div className="text-xs text-[var(--text-secondary)] py-2">暂无下载任务</div>
    );
  }

  const body = (
    <div className="flex flex-col gap-2">
      {tasks.map((task) => {
        const meta = statusMeta[task.status] || statusMeta.pending;
        return (
          <div
            key={task.id}
            className="rounded-lg border border-[var(--border)] px-3 py-2 flex flex-col gap-1.5"
          >
            <div className="flex items-center gap-2 text-xs">
              {task.kind === 'model' ? (
                <HardDrive size={13} className="text-[var(--text-secondary)]" />
              ) : (
                <Package size={13} className="text-[var(--text-secondary)]" />
              )}
              <span className="font-medium truncate flex-1" title={task.source_ref}>
                {task.source_ref}
              </span>
              {task.server_name && (
                <span className="text-[var(--text-secondary)]">{task.server_name}</span>
              )}
              <Tag color={meta.color} className="!m-0 !text-xs inline-flex items-center gap-1">
                {meta.icon}
                {meta.text}
              </Tag>
              {(task.status === 'pending' || task.status === 'running') && (
                <Button
                  type="text"
                  size="small"
                  danger
                  icon={<XCircle size={13} />}
                  onClick={() => handleCancel(task)}
                />
              )}
            </div>
            {(task.status === 'running' || task.status === 'pending') && (
              <Progress percent={task.progress} size="small" status="active" />
            )}
            {task.status === 'failed' && task.error && (
              <div className="text-xs text-red-500 break-all">{task.error}</div>
            )}
          </div>
        );
      })}
      <Button size="small" type="text" icon={<RefreshCw size={12} />} onClick={() => refresh()} loading={loading}>
        刷新
      </Button>
    </div>
  );

  if (bare) return body;
  return (
    <Card size="small" title="下载任务" styles={{ body: { paddingTop: 8, paddingBottom: 8 } }}>
      {body}
    </Card>
  );
};

/** 「从外部下载」按钮 + 弹窗（模型页与 RecipesPage 复用）。 */
export const ModelDownloadButton: React.FC<{
  serverId?: number;
  defaultRepo?: string;
  onCreated?: () => void;
}> = ({ serverId, defaultRepo, onCreated }) => {
  const [open, setOpen] = useState(false);
  const [repo, setRepo] = useState(defaultRepo || '');
  const [creating, setCreating] = useState(false);
  const [servers, setServers] = useState<{ id: number; name: string; ip: string }[]>([]);
  const [targetServer, setTargetServer] = useState<number | undefined>(serverId);

  useEffect(() => {
    if (open && !servers.length) {
      import('../../api').then(({ getServers }) =>
        getServers().then((resp) => setServers(resp.data || [])),
      );
    }
  }, [open, servers.length]);

  const handleCreate = async () => {
    const repoId = repo.trim();
    if (!repoId.includes('/')) {
      message.warning('请输入完整仓库 id，如 Qwen/Qwen3-32B');
      return;
    }
    if (!targetServer) {
      message.warning('请选择目标服务器');
      return;
    }
    setCreating(true);
    try {
      const resp = await createDownloadTask({ kind: 'model', server_id: targetServer, source_ref: repoId });
      if (resp.data.duplicated) {
        message.info('已有进行中的同源任务');
      } else {
        message.success('下载任务已创建');
      }
      setOpen(false);
      onCreated?.();
    } catch (err: any) {
      message.error(err?.response?.data?.detail || '创建失败');
    } finally {
      setCreating(false);
    }
  };

  return (
    <>
      <Button icon={<Download size={13} />} onClick={() => setOpen(true)}>
        从外部下载
      </Button>
      <Modal
        title="从 ModelScope 下载模型到服务器"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={handleCreate}
        okText="开始下载"
        confirmLoading={creating}
        okButtonProps={{ disabled: !repo.trim() || !targetServer }}
      >
        <div className="flex flex-col gap-3 py-2">
          <div>
            <label className="text-xs text-[var(--text-secondary)]">仓库 id（ModelScope）</label>
            <input
              className="w-full mt-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-card)] px-3 py-2 text-sm outline-none focus:border-[var(--primary)]"
              placeholder="Qwen/Qwen3-32B"
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
            />
          </div>
          <div>
            <label className="text-xs text-[var(--text-secondary)]">下载到服务器</label>
            <select
              className="w-full mt-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-card)] px-3 py-2 text-sm outline-none"
              value={targetServer ?? ''}
              onChange={(e) => setTargetServer(Number(e.target.value))}
            >
              <option value="">选择服务器…</option>
              {servers.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}（{s.ip}）
                </option>
              ))}
            </select>
          </div>
          <div className="text-xs text-[var(--text-secondary)]">
            下载到目标机 /opt/models/&lt;模型名&gt;，完成后自动登记模型与位置。
          </div>
        </div>
      </Modal>
    </>
  );
};

/** 「拉取镜像」按钮 + 弹窗（镜像页与 RecipesPage 复用）。 */
export const ImagePullButton: React.FC<{
  serverId?: number;
  defaultRef?: string;
  onCreated?: () => void;
}> = ({ serverId, defaultRef, onCreated }) => {
  const [open, setOpen] = useState(false);
  const [ref, setRef] = useState(defaultRef || '');
  const [creating, setCreating] = useState(false);
  const [servers, setServers] = useState<{ id: number; name: string; ip: string }[]>([]);
  const [targetServer, setTargetServer] = useState<number | undefined>(serverId);

  useEffect(() => {
    if (open && !servers.length) {
      import('../../api').then(({ getServers }) =>
        getServers().then((resp) => setServers(resp.data || [])),
      );
    }
  }, [open, servers.length]);

  const handleCreate = async () => {
    const imageRef = ref.trim();
    if (!imageRef) return;
    if (!targetServer) {
      message.warning('请选择目标服务器');
      return;
    }
    setCreating(true);
    try {
      const resp = await createDownloadTask({ kind: 'image', server_id: targetServer, source_ref: imageRef });
      if (resp.data.duplicated) {
        message.info('已有进行中的同源任务');
      } else {
        message.success('拉取任务已创建');
      }
      setOpen(false);
      onCreated?.();
    } catch (err: any) {
      message.error(err?.response?.data?.detail || '创建失败');
    } finally {
      setCreating(false);
    }
  };

  return (
    <>
      <Button icon={<Package size={13} />} onClick={() => setOpen(true)}>
        拉取镜像
      </Button>
      <Modal
        title="在服务器上预拉取镜像"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={handleCreate}
        okText="开始拉取"
        confirmLoading={creating}
        okButtonProps={{ disabled: !ref.trim() || !targetServer }}
      >
        <div className="flex flex-col gap-3 py-2">
          <div>
            <label className="text-xs text-[var(--text-secondary)]">镜像引用</label>
            <input
              className="w-full mt-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-card)] px-3 py-2 text-sm outline-none focus:border-[var(--primary)]"
              placeholder="vllm/vllm-openai:v0.12.0"
              value={ref}
              onChange={(e) => setRef(e.target.value)}
            />
          </div>
          <div>
            <label className="text-xs text-[var(--text-secondary)]">拉取到服务器</label>
            <select
              className="w-full mt-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-card)] px-3 py-2 text-sm outline-none"
              value={targetServer ?? ''}
              onChange={(e) => setTargetServer(Number(e.target.value))}
            >
              <option value="">选择服务器…</option>
              {servers.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}（{s.ip}）
                </option>
              ))}
            </select>
          </div>
          <div className="text-xs text-[var(--text-secondary)]">
            裸镜像名会自动加国内 mirror 前缀；完成后自动登记镜像与分布。
          </div>
        </div>
      </Modal>
    </>
  );
};

export default DownloadTaskPanel;

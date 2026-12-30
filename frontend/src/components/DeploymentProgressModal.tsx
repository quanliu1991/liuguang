import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Button, Modal, Progress, Tag, message } from 'antd';
import {
  AlertCircle,
  CheckCircle,
  Cpu,
  ExternalLink,
  FileText,
  Layers,
  Loader2,
  Rocket,
  Server as ServerIcon,
} from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { getDeployLogsUrl, getDeployProgress } from '../api';

// wait_ready 在后端步骤表里但不在可视列表（加载/探活阶段时长不定），
// 渲染时归到「启动服务」之后的等待段，由日志面板承担细节展示
const deploySteps: Record<string, { label: string; icon: React.ReactNode }> = {
  initializing: { label: '初始化', icon: <Loader2 size={14} /> },
  check_gpu: { label: '校验 GPU', icon: <Cpu size={14} /> },
  check_port: { label: '检查端口', icon: <ServerIcon size={14} /> },
  check_model: { label: '检查模型', icon: <Layers size={14} /> },
  sync_model: { label: '同步模型 (rsync)', icon: <Layers size={14} /> },
  sync_model_done: { label: '模型就绪', icon: <CheckCircle size={14} /> },
  check_model_done: { label: '模型就绪', icon: <CheckCircle size={14} /> },
  sync_key: { label: '同步 Key', icon: <FileText size={14} /> },
  render_yaml: { label: '生成配置', icon: <FileText size={14} /> },
  upload_yaml: { label: '上传配置', icon: <ServerIcon size={14} /> },
  start_service: { label: '启动服务', icon: <Rocket size={14} /> },
  wait_ready: { label: '等待模型就绪', icon: <Loader2 size={14} /> },
};

export interface DeployOutcomeHandlers {
  /** 部署成功时回调（刷新数据/跳转） */
  onDone?: (info: { deployId: number; message: string }) => void;
  /** 部署失败时回调 */
  onFailed?: (info: { deployId: number; message: string }) => void;
}

interface Props extends DeployOutcomeHandlers {
  /** 受控 open */
  open: boolean;
  /** 轮询的部署 id；open 时必填 */
  deployId?: number;
  /** 弹窗标题，默认「部署进度」 */
  title?: React.ReactNode;
  /** 完成语义描述（如「参数已沉淀为标准方案」），成功页脚展示 */
  doneHint?: React.ReactNode;
  /** 完成后跳转部署列表按钮；false 时不显示 */
  showListLink?: boolean;
  onClose: () => void;
}

/**
 * 通用部署进度弹窗：轮询 /deployments/{id}/progress，分步可视 +
 * 容器启动日志实时流（SSE）+ 完成提示/跳转。
 * 关闭仅停展示，重开继续轮询——部署本身在后端进行不受影响。
 */
const DeploymentProgressModal: React.FC<Props> = ({
  open,
  deployId,
  title,
  doneHint,
  showListLink = true,
  onClose,
  onDone,
  onFailed,
}) => {
  const navigate = useNavigate();
  const [progress, setProgress] = useState(0);
  const [status, setStatus] = useState<'pending' | 'running' | 'done' | 'failed'>('pending');
  const [step, setStep] = useState('');
  const [stepMessage, setStepMessage] = useState('');
  const [logsOpen, setLogsOpen] = useState(false);
  const [logLines, setLogLines] = useState<string[]>([]);
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 轮询代数：startPolling 每次递增，await 之后校验。
  // 只靠 settledRef 时：关闭弹窗（settled=true）→ 立即重开（settled 重置 false）
  // → 旧循环的下一轮“复活”，与新循环并行交叉写状态、误杀新部署的轮询
  const pollGenRef = useRef(0);
  const logEventSource = useRef<EventSource | null>(null);
  const logEndRef = useRef<HTMLDivElement | null>(null);
  // done/failed 只回调一次（轮询可能晚于 done 再跑一轮）
  const settledRef = useRef(false);
  // 组件挂过一次日志面板后记住用户选择（ref：不进轮询依赖）
  const logsAutoOpenedRef = useRef(false);
  // 回调经 ref 中转：父组件传内联箭头函数（每次渲染新引用）时，
  // 若直接进 startPolling 依赖，会导致轮询 effect 反复重启——
  // done 后每次重启又触发一次 toast + onDone，形成无限循环刷屏
  const onDoneRef = useRef(onDone);
  const onFailedRef = useRef(onFailed);
  useEffect(() => {
    onDoneRef.current = onDone;
    onFailedRef.current = onFailed;
  });

  const stopPolling = useCallback(() => {
    // settled 置位让「正在 await 的那一轮」返回后不再续链、不再触发回调；
    // 推进代数让在途请求醒来后自觉丢弃（不等下一轮开头）
    settledRef.current = true;
    pollGenRef.current += 1;
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const closeLogStream = useCallback(() => {
    logEventSource.current?.close();
    logEventSource.current = null;
  }, []);

  const startLogStream = useCallback((id: number) => {
    closeLogStream();
    setLogLines([]);
    const evtSource = new EventSource(getDeployLogsUrl(id));
    logEventSource.current = evtSource;
    evtSource.onmessage = (event) => {
      setLogLines((prev) => {
        const next = [...prev, event.data];
        return next.length > 500 ? next.slice(-500) : next;
      });
    };
    evtSource.onerror = () => {
      evtSource.close();
    };
  }, [closeLogStream]);

  const startPolling = useCallback((id: number) => {
    setProgress(0);
    setStatus('pending');
    setStep('initializing');
    setStepMessage('正在初始化部署...');
    settledRef.current = false;
    const gen = ++pollGenRef.current;
    let failures = 0;
    // 自动展开日志只触发一次：用 ref 判断，避免读 state 导致 startPolling
    // 依赖变化重建、轮询被重置（进度闪回 0% / onDone 双触发）
    const poll = async () => {
      if (settledRef.current) return;
      try {
        const res = await getDeployProgress(id);
        // await 之后代数过期：弹窗已关闭重开/换了部署，本循环作废
        if (gen !== pollGenRef.current) return;
        const p = res.data;
        failures = 0;
        setProgress(p.percent || 0);
        setStatus(p.status);
        setStepMessage(p.message || '');
        if (p.step) setStep(p.step);
        // 进入启动/等待阶段自动展开日志（只自动一次，用户手动收起后不再打扰）
        if ((p.step === 'start_service' || p.step === 'wait_ready') && !logsAutoOpenedRef.current) {
          logsAutoOpenedRef.current = true;
          setLogsOpen(true);
          startLogStream(id);
        }
        if (p.status === 'done') {
          settledRef.current = true;
          message.success('部署成功!');
          onDoneRef.current?.({ deployId: id, message: p.message || '' });
          return;
        }
        if (p.status === 'failed') {
          settledRef.current = true;
          message.error(`部署失败: ${p.message}`);
          onFailedRef.current?.({ deployId: id, message: p.message || '' });
          return;
        }
      } catch {
        if (gen !== pollGenRef.current) return;
        failures += 1;
        if (failures >= 10) {
          setStatus('failed');
          setStepMessage('进度查询连续失败，请到部署列表查看最终状态');
          settledRef.current = true;
          onFailedRef.current?.({ deployId: id, message: '进度查询连续失败' });
          return;
        }
      }
      if (gen !== pollGenRef.current) return;
      pollTimerRef.current = setTimeout(poll, 1500);
    };
    poll();
    // 依赖只保留 startLogStream（内部也是稳定引用）：
    // onDone/onFailed 走 ref，避免父组件内联回调引发轮询链重启
  }, [startLogStream]);

  useEffect(() => {
    if (open && deployId) {
      startPolling(deployId);
    }
    return stopPolling;
  }, [open, deployId, startPolling, stopPolling]);

  // 关闭弹窗时同时断开日志流（后端 SSE 是 SSH docker logs --follow）
  useEffect(() => {
    if (!open) {
      closeLogStream();
      setLogsOpen(false);
      logsAutoOpenedRef.current = false;
    }
  }, [open, closeLogStream]);

  useEffect(() => {
    return () => {
      closeLogStream();
    };
  }, [closeLogStream]);

  // 日志自动滚动到底部
  useEffect(() => {
    logEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [logLines]);

  const statusIcon = status === 'done' ? <CheckCircle size={18} className="text-green-500" />
    : status === 'failed' ? <AlertCircle size={18} className="text-red-500" />
      : <Loader2 size={18} className="text-primary animate-spin" />;

  const gotoList = () => {
    // 保留上下文：部署列表可看最终状态/日志/curl
    closeLogStream();
    onClose();
    navigate('/status');
  };

  return (
    <Modal
      title={(
        <div className="flex items-center gap-2">
          {statusIcon}
          <span>{title || '部署进度'}</span>
          {deployId && (
            <span className="text-xs font-normal" style={{ color: 'var(--text-secondary)' }}>#{deployId}</span>
          )}
        </div>
      )}
      open={open}
      onCancel={() => {
        stopPolling();
        onClose();
      }}
      footer={null}
      width={640}
      closable
      maskClosable={false}
    >
      <div className="py-4">
        <Progress
          percent={progress}
          strokeColor={status === 'failed' ? '#EF4444' : status === 'done' ? '#10B981' : '#5B8CFF'}
          status={status === 'done' ? 'success' : status === 'failed' ? 'exception' : 'active'}
          className="!mb-4"
        />

        {status === 'done' && doneHint && (
          <div className="mb-3 px-3 py-2 rounded-xl text-xs flex items-start gap-2" style={{ background: 'rgba(16,185,129,0.08)', color: '#059669' }}>
            <CheckCircle size={14} className="mt-0.5 shrink-0" />
            <span>{doneHint}</span>
          </div>
        )}
        {status === 'failed' && stepMessage && (
          <div className="mb-3 px-3 py-2 rounded-xl text-xs whitespace-pre-wrap max-h-48 overflow-auto" style={{ background: 'rgba(239,68,68,0.08)', color: '#DC2626' }}>
            {stepMessage}
          </div>
        )}

        <div className="space-y-2">
          {Object.entries(deploySteps).filter(([key]) => key !== 'done' && key !== 'failed').map(([key, info]) => {
            const stepKeys = Object.keys(deploySteps);
            // 未知步骤名（后端新增步骤）时 indexOf 返回 -1，回落到 0
            const rawIndex = stepKeys.indexOf(step);
            const isFailedState = status === 'failed';
            const failIndex = rawIndex >= 0 ? rawIndex : stepKeys.length;
            const currentIndex = isFailedState
              ? Math.max(failIndex, 0)
              : Math.max(rawIndex, 0);
            const thisIndex = stepKeys.indexOf(key);
            const isCompleted = !isFailedState && (currentIndex > thisIndex || (step === key && status === 'done'));
            const isCurrent = !isFailedState && step === key && (status === 'running' || status === 'pending');
            const isPending = isFailedState
              ? thisIndex > failIndex
              : currentIndex < thisIndex;

            let stepColor = '#9CA3AF';
            let stepIcon = <div className="w-3.5 h-3.5 rounded-full border-2 border-current" />;

            if (isCompleted || (step === 'done' && status === 'done')) {
              stepColor = '#10B981';
              stepIcon = <CheckCircle size={14} />;
            } else if (isCurrent) {
              stepColor = '#5B8CFF';
              stepIcon = <Loader2 size={14} className="animate-spin" />;
            } else if (isFailedState && thisIndex === failIndex) {
              stepColor = '#EF4444';
              stepIcon = <AlertCircle size={14} />;
            }

            if (isPending && status !== 'pending' && !isFailedState) return null;

            return (
              <div
                key={key}
                className="flex items-center gap-3 px-3 py-1.5 rounded-xl"
                style={{
                  background: isCurrent ? 'rgba(91,140,255,0.06)' : 'transparent',
                  color: stepColor,
                  fontWeight: isCurrent ? 500 : 400,
                }}
              >
                {stepIcon}
                <span className="text-sm">{info.label}</span>
                {isCurrent && stepMessage && (
                  <span className="text-xs" style={{ color: 'var(--text-secondary)', marginLeft: 'auto' }}>
                    {stepMessage}
                  </span>
                )}
                {isCompleted && (
                  <Tag color="green" className="ml-auto !m-0">完成</Tag>
                )}
              </div>
            );
          })}
        </div>

        {/* 容器启动日志（SSE 实时流） */}
        <div className="mt-4">
          <div className="flex items-center justify-between mb-1">
            <button
              type="button"
              className="inline-flex items-center gap-1 text-xs"
              style={{ color: 'var(--text-secondary)' }}
              onClick={() => {
                if (!logsOpen && deployId) startLogStream(deployId);
                else closeLogStream();
                setLogsOpen(!logsOpen);
              }}
            >
              <FileText size={13} />
              {logsOpen ? '收起服务启动日志' : '查看服务启动日志'}
            </button>
            {status !== 'done' && status !== 'failed' && (
              <span className="text-[10px]" style={{ color: 'var(--text-secondary)' }}>
                部署在后台进行，可关闭本窗口稍后在部署列表继续查看
              </span>
            )}
          </div>
          {logsOpen && (
            <div
              className="rounded-xl p-3 overflow-auto text-xs"
              style={{
                background: 'var(--code-bg, #0d1117)',
                color: 'var(--code-text, #c9d1d9)',
                fontFamily: 'SF Mono, JetBrains Mono, Consolas, monospace',
                maxHeight: 260,
                minHeight: 120,
              }}
            >
              {logLines.length === 0 && <div style={{ opacity: 0.5 }}>等待日志…</div>}
              {logLines.map((line, i) => (
                <div key={i} className="whitespace-pre-wrap break-all leading-5">{line}</div>
              ))}
              <div ref={logEndRef} />
            </div>
          )}
        </div>

        {(status === 'done' || status === 'failed') && showListLink && (
          <div className="mt-4 flex justify-end">
            <Button size="small" icon={<ExternalLink size={13} />} onClick={gotoList}>
              前往部署列表
            </Button>
          </div>
        )}
      </div>
    </Modal>
  );
};

export default DeploymentProgressModal;

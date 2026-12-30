import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Button, Input, Modal, Tooltip, message } from 'antd';
import { Download, Loader2, Search, Terminal, X } from 'lucide-react';
import { getDeployLogsExportUrl, getDeployLogsUrl } from '../api';

/**
 * 增强版部署日志弹窗：
 * - SSE 实时流（docker logs --follow），断流自动重连（最多 5 次，tail 递增补上下文）；
 * - 关键词过滤（前端过滤已加载行，输入即时生效）；
 * - 只看错误开关（Error/error/Exception/Traceback/ALERT）；
 * - 下载完整日志（后端 /logs/export，最多 10 万行）；
 * - 行数上限保护（5000 行，超出丢最旧，DOM 不至于卡死）。
 */
interface Props {
  open: boolean;
  onClose: () => void;
  deployId: number | null;
  serviceName?: string;
}

const MAX_LINES = 5000;
const isErrLine = (l: string) =>
  l.includes('[ERROR]') || l.includes('[ALERT]') ||
  /error|exception|traceback|failed/i.test(l);

const DeploymentLogModal: React.FC<Props> = ({ open, onClose, deployId, serviceName }) => {
  const [lines, setLines] = useState<string[]>([]);
  const [keyword, setKeyword] = useState('');
  const [onlyErrors, setOnlyErrors] = useState(false);
  const [connected, setConnected] = useState(false);
  const [streamEnded, setStreamEnded] = useState(false);
  const sourceRef = useRef<EventSource | null>(null);
  const endRef = useRef<HTMLDivElement | null>(null);
  const retryRef = useRef(0);
  const deployIdRef = useRef<number | null>(deployId);
  const openRef = useRef(open);
  // 当前行数镜像：重连计算 tail 用（避免在 setState updater 里做副作用）
  const lineCountRef = useRef(0);

  useEffect(() => {
    deployIdRef.current = deployId;
    openRef.current = open;
  });

  const stopStream = () => {
    sourceRef.current?.close();
    sourceRef.current = null;
    setConnected(false);
  };

  // 打开/换部署时重连流；关闭时断开
  useEffect(() => {
    if (!open || !deployId) {
      stopStream();
      return;
    }
    setLines([]);
    lineCountRef.current = 0;
    setStreamEnded(false);
    retryRef.current = 0;

    let cancelled = false;
    const connect = (tail: number) => {
      if (cancelled || !openRef.current) return;
      const id = deployIdRef.current;
      if (!id) return;
      sourceRef.current?.close();
      const es = new EventSource(getDeployLogsUrl(id, tail));
      sourceRef.current = es;
      es.onopen = () => {
        setConnected(true);
        retryRef.current = 0;
      };
      es.onmessage = (ev) => {
        setLines((prev) => {
          const next = [...prev, ev.data];
          if (next.length > MAX_LINES) {
            lineCountRef.current = MAX_LINES;
            return next.slice(-MAX_LINES);
          }
          lineCountRef.current = next.length;
          return next;
        });
      };
      es.onerror = () => {
        es.close();
        setConnected(false);
        if (cancelled || !openRef.current) return;
        // 后端 600s 超时主动断开 / 网络抖动：重连续传（tail 带上已收行数补上下文）
        retryRef.current += 1;
        if (retryRef.current > 5) {
          setStreamEnded(true);
          return;
        }
        setTimeout(() => {
          if (cancelled || !openRef.current) return;
          // 直接用 ref 维护的行数计算 tail：不能在 setState updater 里调
          // connect()（updater 必须纯函数，StrictMode 双调用会建两个连接）
          connect(Math.min(lineCountRef.current + 20, 500));
        }, 1500 * retryRef.current);
      };
    };
    connect(50);

    return () => {
      cancelled = true;
      stopStream();
    };
  }, [open, deployId]);

  // 自动滚到底（无过滤词时；过滤浏览历史时别抢滚动）
  useEffect(() => {
    if (!keyword && endRef.current) {
      endRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [lines, keyword]);

  const filtered = useMemo(() => {
    let out = lines;
    if (onlyErrors) out = out.filter(isErrLine);
    if (keyword.trim()) {
      const kw = keyword.trim().toLowerCase();
      out = out.filter((l) => l.toLowerCase().includes(kw));
    }
    return out;
  }, [lines, keyword, onlyErrors]);

  const handleDownload = () => {
    if (!deployId) return;
    // 浏览器原生下载：a 标签带 cookie SameSite 直下
    const url = getDeployLogsExportUrl(deployId);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${serviceName || `deploy-${deployId}`}-logs.txt`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    message.info('正在导出完整日志（最多 10 万行）…');
  };

  return (
    <Modal
      title={
        <div className="flex items-center gap-2 flex-wrap">
          <Terminal size={18} className="text-primary" />
          <span>部署日志{serviceName ? `：${serviceName}` : ''}</span>
          <span className="flex items-center gap-1.5 text-xs font-normal" style={{ color: 'var(--text-secondary)' }}>
            <span
              className="inline-block w-2 h-2 rounded-full"
              style={{
                background: connected ? '#10B981' : streamEnded ? '#9CA3AF' : '#F59E0B',
                boxShadow: connected ? '0 0 4px rgba(16,185,129,0.6)' : undefined,
              }}
            />
            {connected ? '实时' : streamEnded ? '已断开（重试次数用尽）' : '连接中/重连'}
          </span>
        </div>
      }
      open={open}
      onCancel={() => {
        stopStream();
        onClose();
      }}
      width={860}
      footer={null}
    >
      {/* 工具栏：过滤 + 错误开关 + 下载 */}
      <div className="flex items-center gap-2 mt-3 mb-2 flex-wrap">
        <Input
          size="small"
          prefix={<Search size={12} />}
          placeholder="过滤日志（输入即时生效）"
          value={keyword}
          onChange={(e) => setKeyword(e.target.value)}
          style={{ width: 240 }}
          allowClear
          suffix={
            keyword ? (
              <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                {filtered.length}/{lines.length}
              </span>
            ) : undefined
          }
        />
        <Button
          size="small"
          type={onlyErrors ? 'primary' : 'text'}
          danger={onlyErrors}
          onClick={() => setOnlyErrors((v) => !v)}
        >
          只看错误
        </Button>
        <div className="flex-1" />
        {keyword && (
          <Button size="small" type="text" icon={<X size={12} />} onClick={() => setKeyword('')}>
            清除过滤
          </Button>
        )}
        <Tooltip title="下载完整日志（含历史，最多 10 万行）">
          <Button size="small" icon={<Download size={12} />} onClick={handleDownload}>
            导出
          </Button>
        </Tooltip>
      </div>

      <div
        className="p-4 rounded-xl overflow-auto"
        style={{
          background: 'var(--code-bg, #0d1117)',
          fontFamily: 'SF Mono, JetBrains Mono, Consolas, monospace',
          fontSize: '13px',
          lineHeight: '1.7',
          maxHeight: 520,
          minHeight: 200,
        }}
      >
        {filtered.length === 0 && (
          <div style={{ opacity: 0.5 }}>
            {lines.length === 0 ? (
              <span className="inline-flex items-center gap-2">
                <Loader2 size={12} className="animate-spin" /> 等待日志…
              </span>
            ) : '无匹配行'}
          </div>
        )}
        {filtered.map((line, i) => (
          <div
            key={i}
            className="whitespace-pre-wrap break-all"
            style={{ color: isErrLine(line) ? '#F87171' : '#C9D1D9' }}
          >
            {line}
          </div>
        ))}
        <div ref={endRef} />
      </div>

      <div className="mt-2 text-xs" style={{ color: 'var(--text-secondary)' }}>
        已加载 {lines.length} 行{lines.length >= MAX_LINES ? '（达到上限，更早行已滚动丢弃，完整日志请导出）' : ''}
        ，显示 {filtered.length} 行
      </div>
    </Modal>
  );
};

export default DeploymentLogModal;

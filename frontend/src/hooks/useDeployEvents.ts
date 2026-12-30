import { useEffect, useRef } from 'react';

export interface DeployEvent {
  id: number;
  type: string; // deployment.status | deployment.deleted | deployment.discovered
  deploy_id: number | null;
  data: Record<string, unknown>;
  ts: number;
}

/**
 * 订阅后端实时事件流（/api/events SSE）。
 *
 * - 断线自动重连（指数退避 3s→30s），重连成功自动全量兜底刷新一次
 *   （onEvent 里拿不到断线期间漏掉的事件，靠 onReconnect 补拉）；
 * - 组件卸载自动关闭连接；
 * - handler 用 ref 中转：调用方传内联函数不会导致重连。
 */
export function useDeployEvents(
  onEvent: (e: DeployEvent) => void,
  onReconnect?: () => void,
) {
  // ref 中转回调，保持 EventSource 生命周期稳定
  const handlerRef = useRef(onEvent);
  const reconnectRef = useRef(onReconnect);
  useEffect(() => {
    handlerRef.current = onEvent;
    reconnectRef.current = onReconnect;
  });

  useEffect(() => {
    let source: EventSource | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let retryDelay = 3000;
    let closed = false;

    const connect = () => {
      source = new EventSource('/api/events');
      source.onopen = () => {
        retryDelay = 3000; // 连接成功重置退避
        // 重连成功：断线期间的事件只能靠拉取补齐，此时做一次全量兜底
        // （放在 onopen 而非 onerror：后端宕机期间每个重试周期都触发兜底
        //  刷新只会与注定失败的 SSE 重连请求叠加，请求数翻倍）
        try {
          reconnectRef.current?.();
        } catch {
          // 兜底刷新失败不影响事件流
        }
      };
      source.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(ev.data) as DeployEvent;
          handlerRef.current(parsed);
        } catch {
          // 非 JSON 心跳等消息忽略
        }
      };
      source.onerror = () => {
        source?.close();
        source = null;
        if (closed) return;
        // 只负责退避重连；兜底刷新移到重连成功（onopen）后执行
        retryTimer = setTimeout(connect, retryDelay);
        retryDelay = Math.min(retryDelay * 1.8, 30000);
      };
    };

    connect();
    return () => {
      closed = true;
      source?.close();
      if (retryTimer) clearTimeout(retryTimer);
    };
  }, []);
}

import { Alert, Button } from 'antd';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { cancelAgentAction, confirmAgentAction } from '../../api';
import { shouldBlockRepeatConfirm } from './sanitize';
import type { AgentAction, AgentActionStatus, AgentActionType } from '../../types';
import { splitStartupFailure } from './startupFailure';

function StartupFailure({ error }: { error: string }) {
  const failure = splitStartupFailure(error);
  if (!failure) {
    return (
      <Alert
        type="error"
        showIcon
        className="mb-3 whitespace-pre-wrap"
        message="启动失败"
        description={error}
      />
    );
  }
  return (
    <Alert
      type="error"
      showIcon
      className="mb-3 whitespace-pre-wrap"
      message="修改建议"
      description={
        <div>
          <div>{failure.advice}</div>
          {failure.log && (
            <pre
              className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded-xl p-3 text-xs"
              style={{ background: 'var(--bg)', color: 'var(--text-secondary)' }}
            >
              {failure.log}
            </pre>
          )}
        </div>
      }
    />
  );
}

const UNDEPLOY_FALLBACK =
  '下线将执行 docker rm -f 并删除数据库记录。结果仅表示删除请求已执行，不代表实例已确认释放资源。';

function statusLabel(status: AgentActionStatus): string {
  switch (status) {
    case 'proposed':
      return '待确认';
    case 'confirmed':
      return '已确认';
    case 'running':
      return '执行中';
    case 'succeeded':
      return '已执行';
    case 'failed':
      return '失败';
    case 'cancelled':
      return '已取消';
    case 'expired':
      return '已过期';
    default: {
      const exhaustive: never = status;
      return exhaustive;
    }
  }
}

function actionTitle(actionType: AgentActionType): string {
  switch (actionType) {
    case 'deploy':
      return '模型部署';
    case 'undeploy':
      return '模型下线';
    case 'clone_deployment':
      return '克隆部署';
    case 'save_snapshot':
      return '保存部署方案';
    case 'delete_snapshot':
      return '删除部署方案';
    case 'deploy_from_snapshot':
      return '从方案实例化';
    case 'create_server':
      return '新增服务器';
    case 'update_server':
      return '更新服务器';
    case 'delete_server':
      return '删除服务器';
    case 'create_model':
      return '新增模型';
    case 'update_model':
      return '更新模型';
    case 'delete_model':
      return '删除模型';
    case 'create_image':
      return '新增镜像版本';
    case 'update_image':
      return '更新镜像版本';
    case 'delete_image':
      return '删除镜像版本';
    default: {
      const exhaustive: never = actionType;
      return exhaustive;
    }
  }
}

function isDeleteAction(actionType: AgentActionType): boolean {
  return (
    actionType === 'undeploy'
    || actionType === 'delete_server'
    || actionType === 'delete_model'
    || actionType === 'delete_image'
    || actionType === 'delete_snapshot'
  );
}

export default function ActionCard({ action }: { action: AgentAction }) {
  const confirmingKey = useAgentPanelStore((state) => state.confirmingKey);
  const setConfirmingKey = useAgentPanelStore((state) => state.setConfirmingKey);
  const setError = useAgentPanelStore((state) => state.setError);
  const idempotencyKey = `action-${action.id}`;
  const pending = confirmingKey === `${action.id}:${idempotencyKey}`;

  const handleConfirm = async () => {
    if (!action.confirm_token) return;
    const nextKey = `${action.id}:${idempotencyKey}`;
    if (shouldBlockRepeatConfirm(confirmingKey, nextKey)) return;
    setConfirmingKey(nextKey);
    try {
      await confirmAgentAction(action.id, action.confirm_token, idempotencyKey);
    } catch (error) {
      setError(error instanceof Error ? error.message : '确认失败');
    } finally {
      setConfirmingKey(null);
    }
  };

  const handleCancel = async () => {
    try {
      await cancelAgentAction(action.id);
    } catch (error) {
      setError(error instanceof Error ? error.message : '取消失败');
    }
  };

  const warningMessage = action.warnings[0]
    || (action.action_type === 'undeploy' ? UNDEPLOY_FALLBACK : null);

  return (
    <div
      className="rounded-2xl border p-4"
      style={{ background: 'var(--bg-card)', borderColor: 'var(--border)', color: 'var(--text)' }}
    >
      <div className="mb-2 flex items-center justify-between gap-3">
        <div className="font-medium" style={{ color: 'var(--text)' }}>{actionTitle(action.action_type)}</div>
        <span
          className="shrink-0 rounded-full px-2 py-0.5 text-xs"
          style={{
            background: 'var(--hover-strong)',
            color: 'var(--text-secondary)',
            border: '1px solid var(--border)',
          }}
        >
          {statusLabel(action.status)}
        </span>
      </div>
      {isDeleteAction(action.action_type) && warningMessage && (
        <Alert type="warning" showIcon className="mb-3" message={warningMessage} />
      )}
      {!isDeleteAction(action.action_type) && action.warnings.length > 0 && (
        <Alert
          type="info"
          showIcon
          className="mb-3 whitespace-pre-wrap"
          message="部署提示"
          description={action.warnings.join('\n\n')}
        />
      )}
      <pre
        className="mb-3 overflow-auto rounded-xl p-3 text-xs"
        style={{ background: 'var(--bg)', color: 'var(--text-secondary)' }}
      >
        {JSON.stringify(action.params, null, 2)}
      </pre>
      {action.status === 'proposed' && (
        <div className="flex gap-2">
          <Button type="primary" loading={pending} onClick={handleConfirm}>
            确认执行
          </Button>
          <Button onClick={handleCancel}>取消</Button>
        </div>
      )}
      {action.status === 'failed' && action.error && (
        <StartupFailure error={action.error} />
      )}
      {action.status === 'succeeded' && action.action_type === 'undeploy' && (
        <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>删除请求已执行，不代表实例已确认释放资源。</div>
      )}
    </div>
  );
}

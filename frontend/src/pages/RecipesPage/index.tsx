import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { motion } from 'framer-motion';
import { Alert, Button, Card, Drawer, Input, message, Modal, Select, Space, Tag } from 'antd';
import {
  BookOpen,
  CheckCircle,
  Cpu,
  Download,
  RefreshCw,
  Rocket,
  Search,
  Sparkles,
  AlertCircle,
  ExternalLink,
} from 'lucide-react';
import {
  createDeployment,
  getRecipe,
  getRecipeSuggestion,
  getRecipes,
  getModels,
  getServers,
  type RecipeBrief,
  type RecipeSuggestion,
} from '../../api';
import type { Model, Server as ServerType } from '../../types';
import DownloadTaskPanel, { ModelDownloadButton } from '../../components/DownloadTaskPanel';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { quoteAgentFormDraft } from '../../components/agent/useAgentPageContext';

const { Option } = Select;

const RecipesPage: React.FC = () => {
  const [recipes, setRecipes] = useState<RecipeBrief[]>([]);
  const [providers, setProviders] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [providerFilter, setProviderFilter] = useState<string | undefined>();

  // 详情抽屉
  const [detailSlug, setDetailSlug] = useState<string | null>(null);
  const [detail, setDetail] = useState<any>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  // 部署向导
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardSlug, setWizardSlug] = useState<string>('');
  const [servers, setServers] = useState<ServerType[]>([]);
  const [wizardServerId, setWizardServerId] = useState<number | undefined>();
  const [suggestion, setSuggestion] = useState<RecipeSuggestion | null>(null);
  const [suggestLoading, setSuggestLoading] = useState(false);
  const [wizardVariant, setWizardVariant] = useState<string>('default');
  const [wizardFeatures, setWizardFeatures] = useState<string[]>([]);
  const [models, setModels] = useState<Model[]>([]);
  const [deploying, setDeploying] = useState(false);

  const openAgentPanel = useAgentPanelStore((s) => s.setOpen);

  const fetchList = useCallback(async (refresh = false) => {
    if (refresh) setRefreshing(true);
    else setLoading(true);
    try {
      const resp = await getRecipes({ provider: providerFilter, search: search || undefined, refresh });
      setRecipes(resp.data.recipes || []);
      setProviders(resp.data.providers || []);
      setError(resp.data.error || null);
    } catch (err: any) {
      setError(err?.response?.data?.detail || '目录加载失败');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, [providerFilter, search]);

  useEffect(() => {
    fetchList();
  }, [fetchList]);

  useEffect(() => {
    getServers().then((r) => setServers(r.data || [])).catch(() => {});
    getModels().then((r) => setModels(r.data || [])).catch(() => {});
  }, []);

  const openDetail = async (slug: string) => {
    setDetailSlug(slug);
    setDetail(null);
    setDetailLoading(true);
    try {
      const resp = await getRecipe(slug);
      setDetail(resp.data);
    } catch {
      message.error('recipe 详情加载失败');
    } finally {
      setDetailLoading(false);
    }
  };

  const openWizard = async (slug: string) => {
    setWizardSlug(slug);
    setWizardOpen(true);
    setSuggestion(null);
    setWizardVariant('default');
    setWizardFeatures([]);
    setWizardServerId(undefined);
  };

  const loadSuggestion = useCallback(
    async (slug: string, serverId: number, variant: string, features: string[]) => {
      setSuggestLoading(true);
      try {
        const resp = await getRecipeSuggestion(slug, serverId, {
          variant,
          features: features.join(',') || undefined,
        });
        setSuggestion(resp.data);
      } catch (err: any) {
        message.error(err?.response?.data?.detail || '建议计算失败');
      } finally {
        setSuggestLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    if (wizardOpen && wizardServerId) {
      loadSuggestion(wizardSlug, wizardServerId, wizardVariant, wizardFeatures);
    } else if (wizardOpen) {
      setSuggestion(null);
    }
  }, [wizardOpen, wizardServerId, wizardVariant, wizardFeatures, wizardSlug, loadSuggestion]);

  // 前置检查：模型是否已在平台登记（按 recipe model_name 匹配）
  const modelRegistered = useMemo(() => {
    if (!suggestion) return false;
    return models.some((m) => m.name === suggestion.model_name);
  }, [models, suggestion]);

  const handleDirectDeploy = async () => {
    if (!suggestion || !wizardServerId) return;
    const model = models.find((m) => m.name === suggestion.model_name);
    if (!model) {
      message.warning(`请先登记/下载模型 ${suggestion.model_name}`);
      return;
    }
    const server = servers.find((s) => s.id === wizardServerId);
    if (!server) return;
    const cards = suggestion.cards || 1;
    const gpus = Array.from({ length: cards }, (_, i) => i).join(',');
    const port = 34000 + Math.floor(Math.random() * 500);
    setDeploying(true);
    try {
      await createDeployment({
        service_name: `${suggestion.model_name.toLowerCase().replace(/[^a-z0-9]/g, '')}-recipe`,
        server_id: wizardServerId,
        model_id: model.id,
        image: suggestion.image,
        port,
        gpus,
        template_name: 'vllm-chat',
        service_type: 'chat',
        extra_env: {
          vllm_command: [
            `/workspace/${suggestion.model_name}`,
            '--served-model-name',
            suggestion.model_name,
            ...suggestion.vllm_args.filter((a) => !a.startsWith('--tensor-parallel-size')),
            `--tensor-parallel-size=${cards}`,
          ],
          is_vllm_serve_style: true,
        },
      });
      message.success('部署已创建，正在执行；请到部署列表查看进度');
    } catch (err: any) {
      message.error(err?.response?.data?.detail || '部署失败');
    } finally {
      setDeploying(false);
    }
  };

  const handleAgentAdapt = () => {
    if (!suggestion) return;
    openAgentPanel(true);
    // 复用「引用表单」机制：把 recipe 适配上下文放进 formDraft，
    // 智能体面板会以「引用的表单草稿」形式呈现给模型
    quoteAgentFormDraft({
      intent: 'recipe_adapt_deploy',
      recipe_slug: suggestion.slug,
      server_id: suggestion.server_id,
      server_name: suggestion.server_name,
      variant: suggestion.variant,
      features: suggestion.selected_features,
      suggested_cards: suggestion.cards,
      suggested_image: suggestion.image,
      model_name: suggestion.model_name,
      model_source_repo: suggestion.model_source.repo_id,
      hardware_gaps: suggestion.hardware_gaps,
    });
    message.info('已把方案上下文引用到智能体面板，发送消息即可让 AI 生成适配部署提案');
  };

  const filtered = recipes;

  return (
    <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className="p-6 flex flex-col gap-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div
            className="w-10 h-10 rounded-xl flex items-center justify-center"
            style={{ background: 'var(--hover)' }}
          >
            <BookOpen size={20} className="text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-semibold" style={{ color: 'var(--text)' }}>
              部署方案市场
            </h1>
            <p className="text-sm" style={{ color: 'var(--text-secondary)' }}>
              来自 recipes.vllm.ai 的官方部署方案，一键适配到自有服务器
            </p>
          </div>
        </div>
        <Space size={8}>
          <Button type="text" icon={<RefreshCw size={16} />} onClick={() => fetchList(true)} loading={refreshing}>
            刷新目录
          </Button>
          <ModelDownloadButton />
        </Space>
      </div>

      {error && (
        <Alert
          type="warning"
          showIcon
          message="目录拉取失败"
          description={error}
          action={<Button size="small" onClick={() => fetchList(true)}>重试</Button>}
        />
      )}

      <div className="flex gap-3 items-center">
        <Input
          prefix={<Search size={14} />}
          placeholder="搜索方案（标题 / slug / 提供方）"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          style={{ width: 280 }}
          allowClear
        />
        <Select
          style={{ width: 180 }}
          placeholder="提供方"
          allowClear
          value={providerFilter}
          onChange={setProviderFilter}
        >
          {providers.map((p) => (
            <Option key={p} value={p}>
              {p}
            </Option>
          ))}
        </Select>
        <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
          {filtered.length} 个方案
        </span>
      </div>

      {loading ? (
        <div className="py-16 text-center" style={{ color: 'var(--text-secondary)' }}>
          加载目录中…
        </div>
      ) : (
        <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))' }}>
          {filtered.map((r) => (
            <Card
              key={r.slug}
              size="small"
              hoverable
              onClick={() => openDetail(r.slug)}
              styles={{ body: { padding: '14px 16px' } }}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="font-medium truncate" style={{ color: 'var(--text)' }} title={r.title}>
                      {r.title || r.slug}
                    </span>
                    {r.provider && <Tag className="!m-0">{r.provider}</Tag>}
                  </div>
                  <div className="text-xs mt-1 line-clamp-2" style={{ color: 'var(--text-secondary)' }}>
                    {r.description}
                  </div>
                  <div className="flex gap-2 mt-2 text-xs flex-wrap" style={{ color: 'var(--text-secondary)' }}>
                    {r.parameter_count && <span>{r.parameter_count}</span>}
                    {r.min_vram_gb && (
                      <span className="inline-flex items-center gap-0.5">
                        <Cpu size={11} /> ≥{r.min_vram_gb}GB
                      </span>
                    )}
                    {r.min_vllm_version && <span>vLLM ≥ {r.min_vllm_version}</span>}
                    {(r.tasks || []).map((t) => (
                      <Tag key={t} className="!m-0 !text-xs">
                        {t}
                      </Tag>
                    ))}
                  </div>
                </div>
                <Button
                  type="primary"
                  size="small"
                  icon={<Rocket size={13} />}
                  onClick={(e) => {
                    e.stopPropagation();
                    openWizard(r.slug);
                  }}
                >
                  部署
                </Button>
              </div>
            </Card>
          ))}
          {!filtered.length && !error && (
            <div className="col-span-full py-12 text-center" style={{ color: 'var(--text-secondary)' }}>
              没有匹配的方案
            </div>
          )}
        </div>
      )}

      {/* 下载任务（有任务时显示） */}
      <DownloadTaskPanel />

      {/* 详情抽屉 */}
      <Drawer
        title={detail?.meta?.title || detailSlug}
        open={!!detailSlug}
        onClose={() => setDetailSlug(null)}
        width={560}
      >
        {detailLoading ? (
          <div className="py-10 text-center" style={{ color: 'var(--text-secondary)' }}>
            加载中…
          </div>
        ) : detail ? (
          <div className="flex flex-col gap-4 text-sm">
            <p style={{ color: 'var(--text-secondary)' }}>{detail.meta?.description}</p>
            <div className="grid grid-cols-2 gap-2 text-xs">
              <div>参数量: {detail.model?.parameter_count || '-'}</div>
              <div>上下文: {detail.model?.context_length || '-'}</div>
              <div>最低 vLLM: {detail.model?.min_vllm_version || '-'}</div>
              <div>架构: {detail.model?.architecture || '-'}</div>
            </div>
            <div>
              <div className="font-medium mb-1">硬件验证</div>
              <div className="flex gap-1 flex-wrap">
                {Object.entries(detail.meta?.hardware || {}).map(([hw, status]) => (
                  <Tag key={hw} color={status === 'verified' ? 'green' : 'default'}>
                    {hw}
                  </Tag>
                ))}
              </div>
            </div>
            <div>
              <div className="font-medium mb-1">变体</div>
              <div className="flex flex-col gap-1">
                {Object.entries(detail.variants || {}).map(([key, v]: [string, any]) => (
                  <div key={key} className="flex gap-2 text-xs items-center">
                    <Tag className="!m-0">{key}</Tag>
                    <span>{v?.precision}</span>
                    {v?.vram_minimum_gb && <span>≥{v.vram_minimum_gb}GB</span>}
                    <span style={{ color: 'var(--text-secondary)' }}>{v?.description}</span>
                  </div>
                ))}
              </div>
            </div>
            <div>
              <div className="font-medium mb-1">启动参数（基础）</div>
              <code className="text-xs block p-2 rounded bg-[var(--hover)] break-all">
                {(detail.model?.base_args || []).join(' ')}
              </code>
            </div>
            <Button
              type="primary"
              icon={<Rocket size={14} />}
              onClick={() => {
                setDetailSlug(null);
                openWizard(detailSlug!);
              }}
            >
              部署此方案
            </Button>
          </div>
        ) : null}
      </Drawer>

      {/* 部署向导 */}
      <Modal
        title={`部署方案向导 — ${wizardSlug.split('/').pop() || wizardSlug}`}
        open={wizardOpen}
        onCancel={() => setWizardOpen(false)}
        width={680}
        footer={null}
      >
        <div className="flex flex-col gap-4 py-2">
          <div>
            <label className="text-xs" style={{ color: 'var(--text-secondary)' }}>
              1. 选择目标服务器
            </label>
            <Select
              className="w-full mt-1"
              placeholder="选择服务器…"
              value={wizardServerId}
              onChange={setWizardServerId}
            >
              {servers.map((s) => (
                <Option key={s.id} value={s.id}>
                  {s.name}（{s.ip}）{s.gpu_name ? ` · ${s.gpu_name}` : ''}
                </Option>
              ))}
            </Select>
          </div>

          {wizardServerId && (
            <>
              <div className="flex gap-3">
                <div className="flex-1">
                  <label className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                    变体
                  </label>
                  <Select className="w-full mt-1" value={wizardVariant} onChange={setWizardVariant}>
                    {Object.keys(detail?.variants || {}).length ? (
                      Object.keys(detail.variants).map((k) => (
                        <Option key={k} value={k}>
                          {k}
                        </Option>
                      ))
                    ) : (
                      <Option value="default">default</Option>
                    )}
                  </Select>
                </div>
                <div className="flex-1">
                  <label className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                    特性
                  </label>
                  <Select
                    className="w-full mt-1"
                    mode="multiple"
                    placeholder="可选"
                    value={wizardFeatures}
                    onChange={setWizardFeatures}
                  >
                    {(suggestion?.available_features || []).map((f) => (
                      <Option key={f} value={f}>
                        {f}
                      </Option>
                    ))}
                  </Select>
                </div>
              </div>

              {suggestLoading ? (
                <div className="py-4 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                  计算建议中…
                </div>
              ) : suggestion ? (
                <div className="flex flex-col gap-3">
                  {suggestion.hardware_gaps.length > 0 && (
                    <Alert
                      type="warning"
                      showIcon
                      icon={<AlertCircle size={14} />}
                      message="硬件适配提示"
                      description={suggestion.hardware_gaps.join('；')}
                    />
                  )}
                  <div className="rounded-lg border border-[var(--border)] p-3 flex flex-col gap-2 text-xs">
                    <div className="flex justify-between">
                      <span style={{ color: 'var(--text-secondary)' }}>推荐卡数</span>
                      <span>
                        {suggestion.cards ?? '未知'} <span style={{ color: 'var(--text-secondary)' }}>({suggestion.cards_basis})</span>
                      </span>
                    </div>
                    <div className="flex justify-between gap-4">
                      <span style={{ color: 'var(--text-secondary)' }}>镜像</span>
                      <span className="truncate" title={suggestion.image}>
                        {suggestion.image}
                      </span>
                    </div>
                    <div className="flex justify-between gap-4">
                      <span style={{ color: 'var(--text-secondary)' }}>模型</span>
                      <span>
                        {suggestion.model_name}
                        <a
                          href={suggestion.model_source.url}
                          target="_blank"
                          rel="noreferrer"
                          className="ml-1 inline-flex items-center"
                        >
                          <ExternalLink size={11} />
                        </a>
                      </span>
                    </div>
                    <div>
                      <span style={{ color: 'var(--text-secondary)' }}>vLLM 参数</span>
                      <code className="block mt-1 p-2 rounded bg-[var(--hover)] break-all">
                        vllm serve /workspace/{suggestion.model_name} {suggestion.vllm_args.join(' ')}
                      </code>
                    </div>
                  </div>

                  <div className="flex items-center gap-2 text-xs">
                    {modelRegistered ? (
                      <span className="inline-flex items-center gap-1 text-green-600">
                        <CheckCircle size={13} /> 模型已登记
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 text-orange-500">
                        <Download size={13} /> 模型 {suggestion.model_name} 未登记，请先从外部下载
                      </span>
                    )}
                  </div>

                  <div className="flex gap-2 justify-end">
                    <Button icon={<Sparkles size={14} />} onClick={handleAgentAdapt} disabled={!modelRegistered}>
                      AI 适配部署
                    </Button>
                    <Button
                      type="primary"
                      icon={<Rocket size={14} />}
                      loading={deploying}
                      disabled={!modelRegistered || !suggestion.cards}
                      onClick={handleDirectDeploy}
                    >
                      直接部署
                    </Button>
                  </div>
                  {!modelRegistered && (
                    <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                      提示：点击顶部「从外部下载」或模型页同名按钮，仓库 id：
                      <code className="mx-1">{suggestion.model_source.repo_id}</code>
                      下载完成后模型自动登记。
                    </div>
                  )}
                </div>
              ) : null}
            </>
          )}
        </div>
      </Modal>
    </motion.div>
  );
};

export default RecipesPage;

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import { Alert, Button, Card, Drawer, Input, InputNumber, message, Modal, Select, Space, Tag, Tooltip } from 'antd';
import {
  BookOpen,
  CheckCircle,
  Cpu,
  Download,
  RefreshCw,
  Rocket,
  Search,
  Settings2,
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
  getServerGpuStatus,
  type RecipeBrief,
  type RecipeSuggestion,
} from '../../api';
import type { GpuInfo, Model, Server as ServerType } from '../../types';
import { pickFreeGpuIds } from '../../utils/pickFreeGpuIds';
import DownloadTaskPanel, { ModelDownloadButton } from '../../components/DownloadTaskPanel';
import DeploymentProgressModal from '../../components/DeploymentProgressModal';
import { useNavigate } from 'react-router-dom';
import { useAgentPanelStore } from '../../stores/agentPanelStore';
import { quoteAgentFormDraft } from '../../components/agent/useAgentPageContext';

const { Option } = Select;
const { TextArea } = Input;

// 特性下拉的内联提示（勾选前就能看到代价）
const FEATURE_HINTS: Record<string, string> = {
  spec_decoding: '投机解码：主机内存每卡 +10GB 级',
};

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
  // 向导变体选项缓存：slug → variants 键列表（与详情抽屉的 detail 解耦）
  const [recipeVariants, setRecipeVariants] = useState<Record<string, string[]>>({});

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
  const [wizardImage, setWizardImage] = useState<string>('');
  // 高级配置（手动模式）：空值 = 跟随建议
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [wizardCards, setWizardCards] = useState<number | null>(null);
  const [wizardGpus, setWizardGpus] = useState<string>('');      // 空 = 自动 0..N-1
  const [wizardPort, setWizardPort] = useState<number | null>(null); // 空 = 随机分配
  const [wizardArgs, setWizardArgs] = useState<string>('');       // 空 = 建议 vllm_args
  const [wizardServiceName, setWizardServiceName] = useState<string>('');
  // 部署进度弹窗（验证部署 → 标准方案沉淀）
  const [progressDeployId, setProgressDeployId] = useState<number | undefined>();
  const [progressOpen, setProgressOpen] = useState(false);

  const navigate = useNavigate();

  const openAgentPanel = useAgentPanelStore((s) => s.setOpen);

  // 请求序号：搜索词/提供方快速变化时丢弃慢的旧响应，防止显示过期列表
  const fetchSeqRef = useRef(0);
  // 搜索防抖值：输入每个字符都打一次目录接口会打爆后端
  const [debouncedSearch, setDebouncedSearch] = useState('');
  useEffect(() => {
    const t = setTimeout(() => setDebouncedSearch(search), 300);
    return () => clearTimeout(t);
  }, [search]);

  const fetchList = useCallback(async (refresh = false) => {
    if (refresh) setRefreshing(true);
    else setLoading(true);
    const seq = ++fetchSeqRef.current;
    try {
      const resp = await getRecipes({ provider: providerFilter, search: debouncedSearch || undefined, refresh });
      if (seq !== fetchSeqRef.current) return;
      setRecipes(resp.data.recipes || []);
      setProviders(resp.data.providers || []);
      setError(resp.data.error || null);
    } catch (err: any) {
      if (seq !== fetchSeqRef.current) return;
      setError(err?.response?.data?.detail || '目录加载失败');
    } finally {
      if (seq === fetchSeqRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [providerFilter, debouncedSearch]);

  useEffect(() => {
    fetchList();
  }, [fetchList]);

  const refreshModels = useCallback(() => {
    getModels().then((r) => setModels(r.data || [])).catch(() => {});
  }, []);

  useEffect(() => {
    getServers().then((r) => setServers(r.data || [])).catch(() => {});
    refreshModels();
  }, [refreshModels]);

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
    setAdvancedOpen(false);
    // 上一次向导手动切换过的镜像不能残留：建议加载失败时
    // 兜底 wizardImage || suggestion.image 会用到旧值
    setWizardImage('');
    // 向导的变体选项必须来自当前 recipe：detail 是详情抽屉懒加载的状态，
    // 从未打开详情时只有 default；打开过 A 的详情再对 B 点部署会显示 A 的变体
    if (!recipeVariants[slug]) {
      try {
        const resp = await getRecipe(slug);
        setRecipeVariants((prev) => ({ ...prev, [slug]: Object.keys(resp.data?.variants || {}) }));
      } catch {
        setRecipeVariants((prev) => ({ ...prev, [slug]: [] }));
      }
    }
  };

  // 请求序号：切换服务器/变体时丢弃慢的旧响应——建议（卡数/镜像/vllm_args）
  // 是按目标服务器硬件计算的，旧响应晚到会用 A 服务器的参数部署到 B
  const suggestSeqRef = useRef(0);
  const loadSuggestion = useCallback(
    async (slug: string, serverId: number, variant: string, features: string[]) => {
      const seq = ++suggestSeqRef.current;
      setSuggestLoading(true);
      try {
        const resp = await getRecipeSuggestion(slug, serverId, {
          variant,
          features: features.join(',') || undefined,
        });
        if (seq !== suggestSeqRef.current) return;
        setSuggestion(resp.data);
        // 默认镜像不在目标机且本机有更高版本备选时，自动切到最新可用备选
        const alts = resp.data.local_image_alternatives || [];
        if (!resp.data.image_on_server && alts.length > 0) {
          setWizardImage(alts[0].image);
        } else {
          setWizardImage(resp.data.image);
        }
        // 手动值跟随建议重置（服务器/变体变了，旧覆盖无意义）
        setWizardCards(resp.data.cards || null);
        setWizardGpus('');
        setWizardPort(null);
        setWizardArgs((resp.data.vllm_args || []).join(' '));
        setWizardServiceName(`${(resp.data.model_name || 'model').toLowerCase().replace(/[^a-z0-9]/g, '')}-recipe`);
      } catch (err: any) {
        if (seq !== suggestSeqRef.current) return;
        message.error(err?.response?.data?.detail || '建议计算失败');
      } finally {
        if (seq === suggestSeqRef.current) setSuggestLoading(false);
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
    const cards = wizardCards ?? suggestion.cards ?? 1;
    // GPU 序号：手动填写优先；否则按实时空闲卡挑选，避免默认占 0 号卡
    let gpus = (wizardGpus || '').trim();
    if (!gpus) {
      try {
        const gpuRes = await getServerGpuStatus(wizardServerId);
        const gpuList = (gpuRes.data.gpus || []) as GpuInfo[];
        const picked = pickFreeGpuIds(gpuList, cards);
        if (picked.length !== cards) {
          message.warning(`服务器空闲 GPU 不足 ${cards} 张，请手动指定序号或换一台机器`);
          return;
        }
        gpus = picked.join(',');
      } catch {
        message.error('获取 GPU 状态失败，无法自动挑卡');
        return;
      }
    }
    const gpuCount = gpus.split(',').filter(Boolean).length;
    if (gpuCount !== cards) {
      message.warning(`卡数(${cards})与 GPU 序号数量(${gpuCount})不一致，请检查高级配置`);
      return;
    }
    const port = wizardPort || 34000 + Math.floor(Math.random() * 500);
    // vLLM 参数：手动编辑优先
    const args = (wizardArgs || '').trim()
      ? wizardArgs.trim().split(/\s+/).filter(Boolean)
      : suggestion.vllm_args;
    setDeploying(true);
    try {
      const res = await createDeployment({
        service_name: (wizardServiceName || '').trim()
          || `${suggestion.model_name.toLowerCase().replace(/[^a-z0-9]/g, '')}-recipe`,
        server_id: wizardServerId,
        model_id: model.id,
        image: wizardImage || suggestion.image,
        port,
        gpus,
        template_name: 'vllm-chat',
        service_type: 'chat',
        extra_env: {
          vllm_command: [
            `/workspace/${suggestion.model_name}`,
            '--served-model-name',
            suggestion.model_name,
            ...args.filter((a) => !a.startsWith('--tensor-parallel-size')),
            `--tensor-parallel-size=${cards}`,
          ],
          is_vllm_serve_style: true,
        },
      });
      // 关闭向导，弹出部署进度；成功后提示沉淀结果并引导去标准部署
      setWizardOpen(false);
      setProgressDeployId(res.data?.id);
      setProgressOpen(true);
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
      suggested_cards: wizardCards ?? suggestion.cards,
      suggested_image: wizardImage || suggestion.image,
      image_switched: (wizardImage || suggestion.image) !== suggestion.image,
      vllm_args: (wizardArgs || '').trim() ? wizardArgs.trim() : suggestion.vllm_args.join(' '),
      custom_gpus: (wizardGpus || '').trim() || undefined,
      custom_port: wizardPort || undefined,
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
              新模型引入入口：官方 recipe 适配验证，部署成功后自动沉淀为标准方案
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
      <DownloadTaskPanel onTaskDone={refreshModels} />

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
                    {(recipeVariants[wizardSlug]?.length
                      ? recipeVariants[wizardSlug]
                      : Object.keys(detail?.variants || {}).length && detailSlug === wizardSlug
                        ? Object.keys(detail.variants)
                        : ['default']
                    ).map((k) => (
                      <Option key={k} value={k}>
                        {k}
                      </Option>
                    ))}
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
                      <Option key={f} value={f} title={FEATURE_HINTS[f] || undefined}>
                        {f}
                        {FEATURE_HINTS[f] ? <span className="ml-1 text-[10px]" style={{ color: 'var(--text-secondary)' }}>（{FEATURE_HINTS[f]}）</span> : null}
                      </Option>
                    ))}
                  </Select>
                  {wizardFeatures.includes('spec_decoding') && (
                    <Alert
                      type="warning"
                      showIcon
                      icon={<AlertCircle size={14} />}
                      className="mt-1"
                      message="投机解码内存提示"
                      description="投机解码的主机侧缓存（Engram 表）每张卡可达 10GB+，多卡张量并行时合计可打爆宿主机内存（容器会被 OOM Killer 杀掉，日志只显示 EngineCore 初始化失败）。宿主机内存不足时请勿勾选。"
                    />
                  )}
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
                    <div className="flex justify-between items-center gap-2">
                      <span style={{ color: 'var(--text-secondary)' }}>张数（含换算依据）</span>
                      <span className="flex items-center gap-2">
                        <InputNumber
                          size="small"
                          min={1}
                          max={16}
                          value={wizardCards ?? suggestion.cards ?? 1}
                          onChange={(v) => setWizardCards(v ?? null)}
                          className="!w-16"
                        />
                        <span className="text-[10px] truncate" style={{ color: 'var(--text-secondary)' }} title={suggestion.cards_basis}>
                          {suggestion.cards_basis}
                        </span>
                      </span>
                    </div>
                    <div className="flex flex-col gap-1">
                      <div className="flex justify-between">
                        <span style={{ color: 'var(--text-secondary)' }}>镜像</span>
                        <span className="text-[10px]" style={{ color: 'var(--text-secondary)' }}>
                          需 vLLM ≥ {suggestion.min_vllm_version || '?'}，可切换到本机已有镜像
                        </span>
                      </div>
                      <Select
                        className="w-full"
                        value={wizardImage || suggestion.image}
                        onChange={setWizardImage}
                        showSearch
                        optionFilterProp="children"
                      >
                        <Option value={suggestion.image}>
                          {suggestion.image}
                          {suggestion.image_on_server ? ' （本机已有）' : ' （默认，本机未检出）'}
                        </Option>
                        {(suggestion.local_image_alternatives || [])
                          .filter((a) => a.image !== suggestion.image)
                          .map((a) => (
                            <Option key={a.image} value={a.image} title={a.image}>
                              {a.image} （本机已有，满足版本）
                            </Option>
                          ))}
                      </Select>
                    </div>
                    {(suggestion.image_warnings || []).length > 0 && (
                      <Alert
                        type={suggestion.image_on_server || (suggestion.local_image_alternatives || []).length > 0 ? 'info' : 'warning'}
                        showIcon
                        icon={<AlertCircle size={14} />}
                        message="镜像提示"
                        description={suggestion.image_warnings!.join('；')}
                      />
                    )}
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
                      <div className="flex items-center justify-between">
                        <span style={{ color: 'var(--text-secondary)' }}>vLLM 参数（可编辑）</span>
                        <span className="text-[10px]" style={{ color: 'var(--text-secondary)' }}>来自 recipe 建议，可直接修改</span>
                      </div>
                      <TextArea
                        className="mt-1"
                        rows={4}
                        value={wizardArgs}
                        onChange={(e) => setWizardArgs(e.target.value)}
                        style={{ fontFamily: 'SF Mono, JetBrains Mono, Consolas, monospace', fontSize: 11 }}
                      />
                      <div className="mt-1 text-[10px]" style={{ color: 'var(--text-secondary)' }}>
                        完整命令：<code>vllm serve /workspace/{suggestion.model_name} {wizardArgs} --tensor-parallel-size={wizardCards ?? suggestion.cards ?? 1}</code>
                      </div>
                    </div>
                  </div>

                  {/* 高级配置：GPU 序号 / 端口 / 服务名 */}
                  <div className="rounded-lg border border-[var(--border)]">
                    <button
                      type="button"
                      className="w-full flex items-center justify-between px-3 py-2 text-xs"
                      style={{ color: 'var(--text-secondary)' }}
                      onClick={() => setAdvancedOpen(!advancedOpen)}
                    >
                      <span className="inline-flex items-center gap-1">
                        <Settings2 size={13} /> 高级配置（GPU 序号 / 端口 / 服务名）
                      </span>
                      <span>{advancedOpen ? '收起' : '展开'}</span>
                    </button>
                    {advancedOpen && (
                      <div className="px-3 pb-3 flex flex-col gap-3 text-xs">
                        <div className="grid grid-cols-3 gap-2">
                          <div>
                            <label className="block mb-1" style={{ color: 'var(--text-secondary)' }}>GPU 序号</label>
                            <Input
                              size="small"
                              placeholder={Array.from({ length: wizardCards ?? suggestion.cards ?? 1 }, (_, i) => i).join(',')}
                              value={wizardGpus}
                              onChange={(e) => setWizardGpus(e.target.value)}
                            />
                            <div className="mt-1 text-[10px]" style={{ color: 'var(--text-secondary)' }}>如 0,1,2,3；空=自动</div>
                          </div>
                          <div>
                            <label className="block mb-1" style={{ color: 'var(--text-secondary)' }}>端口</label>
                            <InputNumber
                              size="small"
                              className="w-full"
                              min={1024}
                              max={65535}
                              placeholder="自动随机"
                              value={wizardPort}
                              onChange={(v) => setWizardPort(v ?? null)}
                            />
                            <div className="mt-1 text-[10px]" style={{ color: 'var(--text-secondary)' }}>空=34000-34499 随机</div>
                          </div>
                          <div>
                            <label className="block mb-1" style={{ color: 'var(--text-secondary)' }}>服务名</label>
                            <Input
                              size="small"
                              value={wizardServiceName}
                              onChange={(e) => setWizardServiceName(e.target.value)}
                            />
                            <div className="mt-1 text-[10px]" style={{ color: 'var(--text-secondary)' }}>容器名，全局唯一</div>
                          </div>
                        </div>
                      </div>
                    )}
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
                    <Tooltip title="部署验证成功后，参数自动沉淀为标准方案；之后在「标准部署」页可一键部署">
                      <Button
                        type="primary"
                        icon={<Rocket size={14} />}
                        loading={deploying}
                        disabled={!modelRegistered || !(wizardCards ?? suggestion.cards)}
                        onClick={handleDirectDeploy}
                      >
                        验证部署（转标准方案）
                      </Button>
                    </Tooltip>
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

      {/* 部署进度弹窗：验证部署全程可视，成功后引导去标准部署 */}
      <DeploymentProgressModal
        open={progressOpen}
        deployId={progressDeployId}
        title="验证部署进度"
        doneHint={(
          <span>
            部署参数已自动沉淀为标准方案（模型 × 显卡 × 镜像），后续可在
            <a className="mx-1 underline" onClick={() => navigate('/deploy')} style={{ cursor: 'pointer' }}>标准部署</a>
            页一键部署。
          </span>
        )}
        onClose={() => setProgressOpen(false)}
      />
    </motion.div>
  );
};

export default RecipesPage;

你现在是一名 AI Infra 平台架构师 + 推理平台后端工程师。

请为「流光 LIUGUANG」AI 模型部署平台进行第二阶段架构升级。

当前平台已经具备：

- 多服务器部署
- GPU 选择
- deploy_chat.yaml 模板渲染
- das-start 自动部署
- Consul 注册(不支持)
- 数字孪生
- GPU 实时监控

现在需要继续增强平台能力。

目标：

让平台真正具备：

- 企业级 AI 模型部署能力
- 多镜像版本兼容能力
- 多模板部署能力
- 自动 Consul 治理
- 自动健康检查
- 自动 API 测试能力
- 更高效的模型传输能力

━━━━━━━━━━━━━━━━━━━

# 一、模型传输优化（重点）

━━━━━━━━━━━━━━━━━━━

当前问题：

模型使用：

```bash
tar + scp进行整体压缩传输。
```

问题：

- 超大模型压缩极慢
- 解压极慢
- CPU 占用高
- 传输等待时间长
- 不适合几十 GB ~ TB 模型

━━━━━━━━━━━━━━━━━━━

# 新方案（必须实现）

━━━━━━━━━━━━━━━━━━━

改为：

# 直接 SCP / RSYNC 文件传输

不要再：

- tar
- gzip
- 整体压缩

━━━━━━━━━━━━━━━━━━━

# 推荐方案

━━━━━━━━━━━━━━━━━━━

优先使用：

# rsync 如果没有尝试自动安装

例如：

```

rsync -av --info=progress2   
/models/Qwen3.5-35B   
root@target:/opt/models/

```

原因：

- 增量同步
- 支持断点续传
- 超大模型稳定
- 不需要压缩
- 更适合模型目录

━━━━━━━━━━━━━━━━━━━

# 平台需要支持

━━━━━━━━━━━━━━━━━━━

# 模型同步状态

前端实时显示：

━━━━━━━━━━━━━━  

模型同步中

Qwen3.5-35B

34.2GB / 82GB

42%

12 MB/s  

━━━━━━━━━━━━━━

━━━━━━━━━━━━━━━━━━━

# 后端实现要求

━━━━━━━━━━━━━━━━━━━

新增：

# model_transfer_[service.py](http://service.py)

支持：

- rsync 同步
- scp fallback
- 进度解析
- WebSocket 推送
- 失败重试
- 断点续传

━━━━━━━━━━━━━━━━━━━

# 二、多 Template 系统（重点）

━━━━━━━━━━━━━━━━━━━

当前问题：

平台只有：

```

deploy_chat.yaml

```

但：

不同镜像：

- 启动参数不同
- 环境变量不同
- embedding 不同
- rerank 不同
- vLLM 不同
- SGLang 不同
- MindIE 不同
- Ascend 不同

━━━━━━━━━━━━━━━━━━━

# 新架构（必须实现）

━━━━━━━━━━━━━━━━━━━

# Template Registry 模板中心

支持：

━━━━━━━━━━━━━━  

template/  

├── hb-serve/  

│   ├── chat.yaml.j2  

│   ├── embedding.yaml.j2  

├── ascend/  

├── vllm/ 

└── custom/  

━━━━━━━━━━━━━━

━━━━━━━━━━━━━━━━━━━

# 前端需要支持

━━━━━━━━━━━━━━━━━━━

部署页面新增：

# Template 类型选择

例如：

- vLLM Chat
- hb-serve+版本
- vLLM Embedding
- Ascend Chat
- Custom Template

━━━━━━━━━━━━━━━━━━━

# 模板元信息（必须）

━━━━━━━━━━━━━━━━━━━

每个模板：

需要 metadata。

例如：

```

{
  "name": "hb-serve-R26C10",
  "docker": "xxxo3",
  "type": "chat",
  "support_models": ["Qwen", "Llama"],
  "default_port": 34001,
  "required_env": [
    "MODEL",
    "PORT"
  ]
}

```

━━━━━━━━━━━━━━━━━━━

# 模板渲染要求

━━━━━━━━━━━━━━━━━━━

必须：

# Template Engine Service

新增：

```

template_service.py

```

支持：

- 模板加载
- metadata 解析
- 参数校验
- Jinja2 渲染
- 动态环境变量

━━━━━━━━━━━━━━━━━━━

# 三、Consul 自动治理（重点）

━━━━━━━━━━━━━━━━━━━

当前问题：

用户需要手动输入：

- CONSUL_TOKEN
- ACL Key

体验差。

━━━━━━━━━━━━━━━━━━━

# 新需求

━━━━━━━━━━━━━━━━━━━

平台支持：

# 自动获取 Consul ACL

逻辑：

用户仅输入：

- Consul 地址 

系统自动：

- 获取 ACL Token
- 自动填充
- 自动注册

━━━━━━━━━━━━━━━━━━━

# 获取方法（必须实现）

━━━━━━━━━━━━━━━━━━━

执行：

```

kubectl -n kube-public get cm midware-env -o yaml

```

然后：

解析：

```

ACL key

```

━━━━━━━━━━━━━━━━━━━

# 逻辑要求

━━━━━━━━━━━━━━━━━━━

流程：

```

用户填写 Consul 地址
        ↓
平台自动 kubectl 获取 ConfigMap
        ↓
解析 ACL Token
        ↓
如果获取成功：
    使用自动获取 Token
否则：
    使用默认 Token

```

━━━━━━━━━━━━━━━━━━━

# 平台需要新增

━━━━━━━━━━━━━━━━━━━

# Consul Service

新增：

```

consul_service.py

```

支持：

- ACL 自动获取
- ACL 缓存
- fallback token
- 服务注册
- 健康检查
- Token 状态验证

━━━━━━━━━━━━━━━━━━━

# 前端要求

━━━━━━━━━━━━━━━━━━━

Consul 配置：

只显示：

- Enable Consul
- Consul Host
- Consul Port
- Auto Detect ACL（开关）

不要默认暴露 token。

━━━━━━━━━━━━━━━━━━━

# 四、模型服务自动健康检查（重点）

━━━━━━━━━━━━━━━━━━━

当前问题：

部署成功：

≠ 服务可用。

很多情况：

- vLLM 已启动
- 但模型没 ready
- 或 HTTPS 错误
- 或 API Key 问题
- 或模型名错误

━━━━━━━━━━━━━━━━━━━

# 新需求

━━━━━━━━━━━━━━━━━━━

每个服务：

自动生成：

# 最简单 API 检测请求

例如：

━━━━━━━━━━━━━━  

Chat 模型：

POST /v1/chat/completions  

━━━━━━━━━━━━━━

━━━━━━━━━━━━━━  

Embedding 模型：

POST /v1/embeddings  

━━━━━━━━━━━━━━

━━━━━━━━━━━━━━━━━━━

# 自动检测逻辑（必须）

━━━━━━━━━━━━━━━━━━━

平台需要：

# 自动识别

- HTTP / HTTPS
- API KEY
- 模型名
- Endpoint 类型
- Chat / Embedding / Rerank

━━━━━━━━━━━━━━━━━━━

# 数据来源

━━━━━━━━━━━━━━━━━━━

从：

- deploy_chat.yaml
- 启动 command
- environment
- image type
- template metadata

自动解析。

━━━━━━━━━━━━━━━━━━━

# 示例

━━━━━━━━━━━━━━━━━━━

自动生成：

```

curl [https://10.10.10.1:34001/v1/chat/completions](https://10.10.10.1:34001/v1/chat/completions)   
-H "Authorization: Bearer xxx"   
-H "Content-Type: application/json"   
-d '{
  "model":"Qwen3.5-35B",
  "messages":[
    {
      "role":"user",
      "content":"hello"
    }
  ]
}'

```

━━━━━━━━━━━━━━━━━━━

# Embedding 示例

━━━━━━━━━━━━━━━━━━━

```

```

```

curl [http://10.10.10.1:8000/v1/embeddings](http://10.10.10.1:8000/v1/embeddings)   
-H "Content-Type: application/json"   
-d '{
  "model":"bge-large-zh",
  "input":"hello"
}'

```

━━━━━━━━━━━━━━━━━━━

# 健康检查要求

━━━━━━━━━━━━━━━━━━━

平台自动：

- 定时探测
- 判断服务状态
- 更新 UI

状态：

- starting
- healthy
- unhealthy
- timeout
- auth_failed

━━━━━━━━━━━━━━━━━━━

# 五、服务探测系统（必须新增）

━━━━━━━━━━━━━━━━━━━

新增：

```

service_probe_service.py

```

支持：

- chat/completions 探测
- embeddings 探测
- rerank 探测
- API Key
- HTTPS
- 自定义 header
- timeout
- retry

━━━━━━━━━━━━━━━━━━━

# 六、操作栏增强（前端）

━━━━━━━━━━━━━━━━━━━

服务列表：

操作栏新增：

━━━━━━━━━━━━━━  

[YAML]  

[日志]  

[健康检查]  

[CURL]  

[重启]  

[删除]  

━━━━━━━━━━━━━━

━━━━━━━━━━━━━━━━━━━

# CURL 按钮

━━━━━━━━━━━━━━━━━━━

点击：

弹出：

# 自动生成的 CURL

支持：

- 一键复制
- curl 美化
- endpoint 信息
- 模型名
- API KEY

━━━━━━━━━━━━━━━━━━━

# 七、服务详情页（新增）

━━━━━━━━━━━━━━━━━━━

新增：

# 服务详情抽屉 / Modal

展示：

- 服务状态
- GPU 使用
- 模型信息
- 模板信息
- curl 示例
- 健康检查状态
- 启动命令
- 环境变量
- Consul 注册信息

━━━━━━━━━━━━━━━━━━━

# 八、数据库新增字段

━━━━━━━━━━━━━━━━━━━

deployment 表新增：

```

template_name
service_type
health_status
health_url
api_key
model_name
protocol
probe_endpoint
consul_token_source

```

━━━━━━━━━━━━━━━━━━━

# 九、后端架构要求（必须）

━━━━━━━━━━━━━━━━━━━

新增 services：

```

services/
├── template_service.py
├── consul_service.py
├── service_probe_service.py
├── model_transfer_service.py
└── curl_generate_service.py

```

━━━━━━━━━━━━━━━━━━━

# 十、技术要求

━━━━━━━━━━━━━━━━━━━

后端：

- FastAPI
- AsyncIO
- WebSocket
- Paramiko
- rsync subprocess
- Jinja2
- aiohttp

前端：

- React
- TypeScript
- Ant Design
- Zustand
- Framer Motion

━━━━━━━━━━━━━━━━━━━

# 十一、最终输出要求

━━━━━━━━━━━━━━━━━━━

请直接生成：

1. Template Registry 架构
2. Template Metadata 结构
3. rsync 模型同步服务
4. WebSocket 进度推送
5. Consul ACL 自动获取服务
6. kubectl ConfigMap 解析逻辑
7. 服务健康检查系统
8. curl 自动生成系统
9. deployment 表结构升级
10. 前端操作栏增强
11. 服务详情页
12. FastAPI API 设计
13. 完整目录结构
14. 可运行示例代码

要求：

- 可直接运行
- 企业级 AI Infra 架构
- 适合 GPU/NPU 模型部署平台
- 可扩展
- 高级感强
- 真正适合 AI 推理服务治理

```

```


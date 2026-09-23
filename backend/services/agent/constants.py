UNDEPLOY_RISK_WARNING = (
    "下线将执行 docker rm -f 并删除数据库记录。"
    "远端删除失败时仍可能删除记录，且不会注销 Consul 或处理 K8s/containerd。"
    "结果仅表示删除请求已执行，不代表实例已确认释放资源。"
)

DELETE_SERVER_WARNING = "删除服务器记录不可恢复；若仍有部署引用该服务器，可能导致数据不一致。"
DELETE_MODEL_WARNING = "删除模型记录不可恢复；若仍有部署引用该模型，可能导致数据不一致。"
DELETE_IMAGE_WARNING = "删除镜像版本记录不可恢复。"

AGENT_ACTION_TYPES = {
    "deploy",
    "undeploy",
    "clone_deployment",
    "save_snapshot",
    "delete_snapshot",
    "deploy_from_snapshot",
    "create_server",
    "update_server",
    "delete_server",
    "create_model",
    "update_model",
    "delete_model",
    "create_image",
    "update_image",
    "delete_image",
}

CONFIRM_TOKEN_TTL_SECONDS = 10 * 60
MAX_TOOL_OUTPUT_CHARS = 8000
MAX_LOG_CHARS = 4000
DEFAULT_CONVERSATION_TITLE = "新对话"
PLACEHOLDER_CONVERSATION_TITLES = frozenset({DEFAULT_CONVERSATION_TITLE, "智能体会话", "未命名对话"})
CONVERSATION_TITLE_MAX_CHARS = 28

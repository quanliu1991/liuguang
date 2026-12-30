import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from jinja2 import Environment, FileSystemLoader

logger = logging.getLogger(__name__)

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "template_registry")


@dataclass
class TemplateMetadata:
    name: str
    docker: str = ""
    type: str = "chat"  # chat | embedding | rerank | custom
    description: str = ""
    support_models: list[str] = field(default_factory=list)
    default_port: int = 34001
    required_env: list[str] = field(default_factory=list)
    optional_env: list[str] = field(default_factory=list)
    default_env: dict[str, Any] = field(default_factory=dict)
    gpu_min: int = 1
    tags: list[str] = field(default_factory=list)
    # 未显式标记的模板不能用于新建部署，避免占位模板把容器拉起来后立刻退出
    deployable: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "docker": self.docker,
            "type": self.type,
            "description": self.description,
            "support_models": self.support_models,
            "default_port": self.default_port,
            "required_env": self.required_env,
            "optional_env": self.optional_env,
            "default_env": self.default_env,
            "gpu_min": self.gpu_min,
            "tags": self.tags,
            "deployable": self.deployable,
        }


@dataclass
class TemplateInfo:
    category: str  # hb-serve, vllm, ascend, custom
    name: str  # full name like hb-serve-R26C10
    yaml_path: str
    metadata: TemplateMetadata
    yaml_content: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "name": self.name,
            "yaml_path": self.yaml_path,
            "metadata": self.metadata.to_dict(),
        }


class TemplateService:
    """Template Registry + Rendering Engine."""

    def __init__(self, templates_dir: str = TEMPLATES_DIR):
        self.templates_dir = templates_dir
        self._templates: list[TemplateInfo] = []
        self._load_templates()

    def _load_templates(self):
        """Scan template_registry/ for all .yaml.j2 templates and metadata."""
        self._templates = []
        if not os.path.exists(self.templates_dir):
            logger.warning(f"模板目录不存在: {self.templates_dir}")
            return

        for category in os.listdir(self.templates_dir):
            cat_path = os.path.join(self.templates_dir, category)
            if not os.path.isdir(cat_path):
                continue

            # Check for metadata.json at category level
            cat_meta_file = os.path.join(cat_path, "metadata.json")
            cat_meta = None
            if os.path.exists(cat_meta_file):
                try:
                    with open(cat_meta_file, "r") as f:
                        cat_meta = json.load(f)
                except (json.JSONDecodeError, OSError) as exc:
                    # 坏 metadata 不能炸启动——跳过该分类的类级元数据，模板级 .meta.json 仍可用
                    logger.warning(f"分类元数据解析失败，忽略 {cat_meta_file}: {exc}")

            for fname in os.listdir(cat_path):
                if fname.endswith(".yaml.j2") or fname.endswith(".yml.j2"):
                    yaml_path = os.path.join(cat_path, fname)
                    template_name = fname.replace(".yaml.j2", "").replace(".yml.j2", "")

                    # Load template-level metadata
                    meta_file = os.path.join(cat_path, f"{template_name}.meta.json")
                    metadata = None
                    if os.path.exists(meta_file):
                        try:
                            with open(meta_file, "r") as f:
                                raw = json.load(f)
                        except (json.JSONDecodeError, OSError) as exc:
                            logger.warning(f"模板元数据解析失败，跳过 {meta_file}: {exc}")
                            raw = None
                        if isinstance(raw, dict):
                            metadata = TemplateMetadata(
                                name=raw.get("name", template_name),
                                docker=raw.get("docker", ""),
                                type=raw.get("type", "chat"),
                                description=raw.get("description", ""),
                                support_models=raw.get("support_models", []),
                                default_port=raw.get("default_port", 34001),
                                required_env=raw.get("required_env", []),
                                optional_env=raw.get("optional_env", []),
                                default_env=raw.get("default_env", {}),
                                gpu_min=raw.get("gpu_min", 1),
                                tags=raw.get("tags", []),
                                deployable=bool(raw.get("deployable", False)),
                            )
                        else:
                            # 坏 meta.json（解析失败 / 非 dict）不能炸启动——
                            # 与分类级 meta 的容错口径一致，降级为类级或自动生成
                            logger.warning(f"模板元数据不可用，降级处理: {meta_file}")
                            if cat_meta:
                                metadata = TemplateMetadata(
                                    name=cat_meta.get("name", f"{category}-{template_name}"),
                                    docker=cat_meta.get("docker", ""),
                                    type=cat_meta.get("type", "chat"),
                                    description=cat_meta.get("description", ""),
                                    support_models=cat_meta.get("support_models", []),
                                    default_port=cat_meta.get("default_port", 34001),
                                    required_env=cat_meta.get("required_env", ["MODEL", "PORT"]),
                                    optional_env=cat_meta.get("optional_env", []),
                                    default_env=cat_meta.get("default_env", {}),
                                    gpu_min=cat_meta.get("gpu_min", 1),
                                    tags=cat_meta.get("tags", []),
                                )
                            else:
                                metadata = TemplateMetadata(
                                    name=template_name,
                                    type="chat",
                                    required_env=["MODEL", "PORT"],
                                    default_port=34001,
                                )
                    elif cat_meta:
                        metadata = TemplateMetadata(
                            name=cat_meta.get("name", f"{category}-{template_name}"),
                            docker=cat_meta.get("docker", ""),
                            type=cat_meta.get("type", "chat"),
                            description=cat_meta.get("description", ""),
                            support_models=cat_meta.get("support_models", []),
                            default_port=cat_meta.get("default_port", 34001),
                            required_env=cat_meta.get("required_env", ["MODEL", "PORT"]),
                            optional_env=cat_meta.get("optional_env", []),
                            default_env=cat_meta.get("default_env", {}),
                            gpu_min=cat_meta.get("gpu_min", 1),
                            tags=cat_meta.get("tags", []),
                        )
                    else:
                        # Auto-generate metadata from template name
                        metadata = TemplateMetadata(
                            name=template_name,
                            type="chat",
                            required_env=["MODEL", "PORT"],
                            default_port=34001,
                        )

                    public_name = metadata.name or template_name
                    if any(item.name == public_name for item in self._templates):
                        logger.warning("模板名重复，跳过 %s", yaml_path)
                        continue
                    self._templates.append(TemplateInfo(
                        category=category,
                        name=public_name,
                        yaml_path=yaml_path,
                        metadata=metadata,
                    ))

        logger.info(f"加载了 {len(self._templates)} 个部署模板")

    def list_templates(self) -> list[TemplateInfo]:
        """List all available templates."""
        return self._templates

    def get_template(self, name: str) -> Optional[TemplateInfo]:
        """按公开名查找。文件名 chat 有三份，不能再用文件名，否则会套错模板。"""
        for t in self._templates:
            if t.name == name or t.metadata.name == name:
                return t
        return None

    def list_deployable(self) -> list[TemplateInfo]:
        return [item for item in self._templates if item.metadata.deployable]

    def infer_template_name(self, image: str, service_type: str = "") -> str:
        """未指定模板时，按镜像名选择一套能启动的模板。"""
        text = (image or "").lower()
        kind = (service_type or "").lower()
        if "vllm" in text and (kind == "embedding" or "embedding" in text):
            return "vllm-embedding"
        if "hb-serve" in text or "hb-embedding" in text or "embeddding" in text:
            return "hb-serve-chat"
        if "vllm" in text:
            return "vllm-chat"
        raise ValueError(
            "未选择部署模板，且无法从镜像判断。"
            "请选择 vllm-chat、vllm-embedding 或 hb-serve-chat"
        )

    def resolve_deploy_template(self, template_name: str, image: str, service_type: str = "") -> TemplateInfo:
        """解析本次部署要用的模板。不可部署的模板直接拒绝。"""
        name = (template_name or "").strip() or self.infer_template_name(image, service_type)
        template = self.get_template(name)
        if not template:
            raise ValueError(f"模板不存在: {name}")
        if not template.metadata.deployable:
            raise ValueError(f"模板 {template.name} 不能用于部署")
        return template

    def validate_params(self, template_name: str, params: dict) -> list[str]:
        """Validate deployment parameters against template requirements."""
        template = self.get_template(template_name)
        if not template:
            return [f"模板不存在: {template_name}"]

        errors = []
        for req in template.metadata.required_env:
            if req not in params and req.lower() not in {k.lower() for k in params}:
                errors.append(f"缺少必需参数: {req}")

        return errors

    def render_template(
        self,
        template_name: str,
        params: dict,
    ) -> str:
        """Render a Jinja2 template with given parameters.

        Args:
            template_name: Name of the template (e.g., 'chat', 'embedding')
            params: Variables to pass to the template

        Returns:
            Rendered YAML content
        """
        template = self.get_template(template_name)
        if not template:
            raise ValueError(f"模板不存在: {template_name}")

        errors = self.validate_params(template_name, params)
        if errors:
            raise ValueError(f"参数校验失败: {'; '.join(errors)}")

        # Merge default env vars
        merged = {**template.metadata.default_env, **params}

        env = Environment(loader=FileSystemLoader(os.path.dirname(template.yaml_path)))
        tmpl = env.get_template(os.path.basename(template.yaml_path))
        yaml_content = tmpl.render(**merged)

        logger.info(f"模板渲染成功: {template_name}")
        return yaml_content

    def get_yaml_content(self, template_name: str) -> Optional[str]:
        """Get raw YAML template content for preview."""
        template = self.get_template(template_name)
        if not template:
            return None
        try:
            with open(template.yaml_path, "r") as f:
                return f.read()
        except Exception:
            return None

    def reload(self):
        """Reload all templates from disk."""
        self._load_templates()


# Singleton instance
_template_service: Optional[TemplateService] = None


def get_template_service() -> TemplateService:
    global _template_service
    if _template_service is None:
        _template_service = TemplateService()
    return _template_service

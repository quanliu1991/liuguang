"""容器扫描时新镜像自动登记到 image_versions 的单测。"""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, ImageVersion
from services.container_scan_service import _register_image_version


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class RegisterImageVersionTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()

    def test_registry_with_tag(self):
        _register_image_version(
            self.db,
            "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/vllm/vllm-openai:v0.20.2",
        )
        row = self.db.query(ImageVersion).one()
        self.assertEqual(row.name, "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/vllm/vllm-openai")
        self.assertEqual(row.version, "v0.20.2")

    def test_registry_with_port_in_host(self):
        # registry:5000/repo/name:tag — 必须切最后一个 : 不能切 registry 端口
        _register_image_version(self.db, "registry:5000/repo/name:v1")
        row = self.db.query(ImageVersion).one()
        self.assertEqual(row.name, "registry:5000/repo/name")
        self.assertEqual(row.version, "v1")

    def test_registry_with_digest(self):
        _register_image_version(self.db, "docker.io/library/nginx@sha256:abcd1234ef")
        row = self.db.query(ImageVersion).one()
        self.assertEqual(row.name, "docker.io/library/nginx")
        self.assertEqual(row.version, "sha256:abcd1234ef")

    def test_registry_without_tag_gets_latest(self):
        _register_image_version(self.db, "leo-agent")
        row = self.db.query(ImageVersion).one()
        self.assertEqual(row.name, "leo-agent")
        self.assertEqual(row.version, "latest")

    def test_idempotent(self):
        ref = "vllm/vllm-openai:v1"
        _register_image_version(self.db, ref)
        _register_image_version(self.db, ref)
        _register_image_version(self.db, ref)
        self.assertEqual(self.db.query(ImageVersion).count(), 1)

    def test_skips_unknown_and_empty(self):
        _register_image_version(self.db, "")
        _register_image_version(self.db, "unknown")
        self.assertEqual(self.db.query(ImageVersion).count(), 0)

    def test_skips_pure_container_id(self):
        # docker ps 偶尔会显示 12 位 hash 作为镜像名，登记无意义
        _register_image_version(self.db, "7dcd01cc7b4e")
        self.assertEqual(self.db.query(ImageVersion).count(), 0)


if __name__ == "__main__":
    unittest.main()

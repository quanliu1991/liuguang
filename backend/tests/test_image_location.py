import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, ImageLocation, ImageVersion, Server
from services.image_location_service import (
    find_image_for_ref,
    list_locations_with_servers,
    server_has_image,
    upsert_location,
)


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class ImageLocationTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="gpu-a", ip="10.0.0.1", ssh_user="root", status="online")
        self.image = ImageVersion(
            name="vllm/vllm-openai",
            version="v0.17.0",
            image_url="swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/vllm/vllm-openai:v0.17.0",
            is_latest=1,
        )
        self.db.add_all([self.server, self.image])
        self.db.commit()
        self.db.refresh(self.server)
        self.db.refresh(self.image)

    def tearDown(self):
        self.db.close()

    def test_find_image_matches_registry_prefix_difference(self):
        found = find_image_for_ref(self.db, "vllm/vllm-openai:v0.17.0")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, self.image.id)

    def test_upsert_and_list_locations(self):
        upsert_location(
            self.db,
            image_id=self.image.id,
            server_id=self.server.id,
            image_ref="vllm/vllm-openai:v0.17.0",
            source="discovered",
            verified=True,
        )
        locs = list_locations_with_servers(self.db, self.image.id)
        self.assertEqual(len(locs), 1)
        self.assertEqual(locs[0]["server_name"], "gpu-a")
        self.assertTrue(server_has_image(self.db, self.server.id, self.image.image_url))
        self.assertEqual(self.db.query(ImageLocation).count(), 1)


if __name__ == "__main__":
    unittest.main()

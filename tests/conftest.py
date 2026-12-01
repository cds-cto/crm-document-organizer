import io
import os
import sys
import threading
import uuid

import mongomock
import pymongo
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from services.doc_org_store import DocOrgStore  # noqa: E402

LOCAL_HOSTS = ("localhost", "127.0.0.1")


def _allow_new_bulk_kwargs():
    """pymongo 4.14 passes `sort=` to bulk updates; mongomock 4.3 does not accept it yet."""
    builder = mongomock.collection.BulkOperationBuilder
    original = builder.add_update

    def add_update(self, *args, sort=None, **kwargs):
        return original(self, *args, **kwargs)

    builder.add_update = add_update


_allow_new_bulk_kwargs()


@pytest.fixture
def db():
    """mongomock by default. Set TEST_MONGO_URI to a throwaway LOCAL server to run against real Mongo;
    each test gets its own database, dropped afterwards."""
    uri = os.getenv("TEST_MONGO_URI")
    if not uri:
        yield mongomock.MongoClient(tz_aware=True)["doc_org_test"]
        return
    if not any(host in uri for host in LOCAL_HOSTS):
        pytest.exit("TEST_MONGO_URI must point to a local throwaway server", returncode=2)
    client = pymongo.MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    name = f"doc_org_test_{uuid.uuid4().hex[:10]}"
    try:
        yield client[name]
    finally:
        client.drop_database(name)
        client.close()


@pytest.fixture
def store(db):
    return DocOrgStore(db)


@pytest.fixture
def real_mongo():
    return bool(os.getenv("TEST_MONGO_URI"))


def make_server_atomic(collection):
    """mongomock runs find_one_and_update as find + update, which a real server does as one atomic step.
    Wrap it in a lock so thread tests check our filter, not mongomock's missing atomicity."""
    lock = threading.Lock()
    original = collection.find_one_and_update

    def locked(*args, **kwargs):
        with lock:
            return original(*args, **kwargs)

    collection.find_one_and_update = locked


def image_bytes(fmt: str, size=(1, 1)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, (255, 255, 255)).save(buf, format=fmt)
    return buf.getvalue()


def pdf_bytes() -> bytes:
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()

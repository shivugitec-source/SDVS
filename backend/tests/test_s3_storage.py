import hashlib
import os
import time
import unittest
import uuid

from botocore.exceptions import ClientError

from app import storage
from app.config import settings


@unittest.skipUnless(
    os.environ.get("R2_ENDPOINT_URL"),
    "S3-compatible integration test requires R2_ENDPOINT_URL.",
)
class S3StorageAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not settings.require_r2:
            raise AssertionError("REQUIRE_R2 must be true for the S3 adapter integration test.")
        cls.client = storage._client()
        cls.bucket = settings.r2_bucket_name
        if not cls.bucket:
            raise AssertionError("R2_BUCKET_NAME must be configured for the S3 adapter integration test.")

        last_error = None
        for _ in range(60):
            try:
                cls.client.list_buckets()
                break
            except Exception as exc:
                last_error = exc
                time.sleep(0.5)
        else:
            raise RuntimeError("S3-compatible service did not become ready.") from last_error

        try:
            cls.client.head_bucket(Bucket=cls.bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code not in {"404", "NoSuchBucket", "NotFound"}:
                raise
            cls.client.create_bucket(Bucket=cls.bucket)

        if storage.check_storage() != "r2":
            raise AssertionError("Configured S3-compatible storage was not selected.")

    @classmethod
    def tearDownClass(cls):
        if not hasattr(cls, "client") or not getattr(cls, "bucket", None):
            return
        try:
            paginator = cls.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=cls.bucket):
                for item in page.get("Contents", []):
                    cls.client.delete_object(Bucket=cls.bucket, Key=item["Key"])
            cls.client.delete_bucket(Bucket=cls.bucket)
        except ClientError:
            pass

    def test_s3_write_read_digest_and_corruption_detection(self):
        key = f"ci/{uuid.uuid4().hex}.pdf"
        original = b"%PDF-1.4\\n% SDVS MinIO storage integration fixture\\n%%EOF\\n"
        expected_digest = hashlib.sha256(original).hexdigest()
        try:
            storage.put_object(key, original)
            retrieved = storage.get_object(key)
            self.assertEqual(hashlib.sha256(retrieved).hexdigest(), expected_digest)

            corrupted = original + b"tampered"
            storage.put_object(key, corrupted)
            retrieved_corrupted = storage.get_object(key)
            self.assertNotEqual(hashlib.sha256(retrieved_corrupted).hexdigest(), expected_digest)
        finally:
            self.client.delete_object(Bucket=self.bucket, Key=key)

    def test_missing_s3_object_maps_to_file_not_found(self):
        key = f"ci/missing-{uuid.uuid4().hex}.pdf"
        with self.assertRaises(FileNotFoundError):
            storage.get_object(key)

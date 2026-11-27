import os
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from imagefield.fields import ImageFieldFile

from prune_uploads.management.commands.prune_uploads import Command
from testapp.models import Document, Image


OLD = datetime(2020, 1, 1, tzinfo=timezone.utc)


def run(*args):
    out = StringIO()
    call_command("prune_uploads", *args, stdout=out)
    return out.getvalue()


class FakePaginator:
    def __init__(self, client):
        self.client = client

    def paginate(self, *, Bucket, Prefix):  # noqa: N803 - boto3's names
        self.client.calls.append((Bucket, Prefix))
        contents = [obj for obj in self.client.objects if obj["Key"].startswith(Prefix)]
        # Two pages and one without "Contents"
        return [{"Contents": contents[:1]}, {"Contents": contents[1:]}, {}]


class FakeClient:
    def __init__(self, objects):
        self.objects = objects
        self.calls = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return FakePaginator(self)


class FakeS3Mixin:
    def __init__(self, objects):
        self.client = FakeClient(objects)
        self.deleted = []

    def delete(self, name):
        self.deleted.append(name)


class DjangoStoragesS3(FakeS3Mixin):
    """The shape of django-storages' S3Storage"""

    def __init__(self, objects, location=""):
        super().__init__(objects)
        self.bucket_name = "bucket"
        self.location = location
        # A boto3 resource, not a client
        self.connection = SimpleNamespace(meta=SimpleNamespace(client=self.client))


class DjangoS3Storage(FakeS3Mixin):
    """The shape of django-s3-storage's S3Storage"""

    def __init__(self, objects, key_prefix=""):
        super().__init__(objects)
        self.settings = SimpleNamespace(
            AWS_S3_BUCKET_NAME="bucket", AWS_S3_KEY_PREFIX=key_prefix
        )
        self.s3_connection = self.client


def s3_object(key, modified=OLD):
    return {"Key": key, "LastModified": modified, "Size": 1}


class FilesystemTestCase(TestCase):
    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root)
        settings_override = override_settings(MEDIA_ROOT=self.media_root)
        settings_override.enable()
        self.addCleanup(settings_override.disable)

    def create(self, name, *, age=timedelta(days=10)):
        path = os.path.join(self.media_root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("x")
        modified = time.time() - age.total_seconds()
        os.utime(path, (modified, modified))

    def exists(self, name):
        return os.path.exists(os.path.join(self.media_root, name))

    def test_orphans(self):
        self.create("documents/referenced.txt")
        self.create("documents/orphan.txt")
        self.create("other/orphan.txt")
        self.create("__cache__/ignored.txt")
        Document.objects.create(file="documents/referenced.txt")

        output = run("-v2")
        self.assertIn("Known media files: 1", output)
        self.assertIn("Found media files: 3", output)
        self.assertIn("Media files not in DB: 2", output)
        self.assertTrue(self.exists("documents/orphan.txt"))

        output = run("--delete-orphans")
        self.assertIn("Deleted: 2, failed: 0, not attempted: 0", output)
        self.assertTrue(self.exists("documents/referenced.txt"))
        self.assertFalse(self.exists("documents/orphan.txt"))
        self.assertFalse(self.exists("other/orphan.txt"))
        self.assertTrue(self.exists("__cache__/ignored.txt"))

    def test_min_age(self):
        self.create("documents/referenced.txt")
        self.create("documents/new.txt", age=timedelta(hours=1))
        self.create("documents/old.txt", age=timedelta(hours=25))
        Document.objects.create(file="documents/referenced.txt")

        output = run("--delete-orphans", "-v2")
        self.assertIn("Media files not in DB: 1", output)
        self.assertIn("too new, kept (modified within the last 24 hours", output)
        self.assertTrue(self.exists("documents/new.txt"))
        self.assertFalse(self.exists("documents/old.txt"))

        run("--delete-orphans", "--min-age-hours=0.5")
        self.assertFalse(self.exists("documents/new.txt"))

        with self.assertRaisesRegex(CommandError, "must not be negative"):
            run("--min-age-hours=-1")

    def test_prefix(self):
        self.create("documents/referenced.txt")
        self.create("documents/orphan.txt")
        self.create("documents-old/orphan.txt")
        self.create("other/orphan.txt")
        self.create("root.txt")
        Document.objects.create(file="documents/referenced.txt")
        # Outside the prefix: neither checked nor blanked
        outside = Document.objects.create(file="other/missing.txt")

        output = run(
            "--delete-orphans",
            "--prefix=documents/",
            "--blank-missing=testapp.document.file",
        )
        self.assertIn("Only files below: documents/", output)
        self.assertIn("Found media files: 2", output)
        self.assertIn("Media files outside of the checked prefixes: 1", output)
        self.assertFalse(self.exists("documents/orphan.txt"))
        self.assertTrue(self.exists("documents-old/orphan.txt"))
        self.assertTrue(self.exists("other/orphan.txt"))
        self.assertTrue(self.exists("root.txt"))
        outside.refresh_from_db()
        self.assertEqual(outside.file.name, "other/missing.txt")

        # Several prefixes, also partial names
        run("--delete-orphans", "--prefix=documents", "--prefix=root")
        self.assertFalse(self.exists("documents-old/orphan.txt"))
        self.assertFalse(self.exists("root.txt"))
        self.assertTrue(self.exists("other/orphan.txt"))

    def test_base_manager(self):
        self.create("documents/hidden.txt")
        Document.objects.create(file="documents/hidden.txt", hidden=True)
        self.assertEqual(Document.objects.count(), 0)

        output = run("--delete-orphans")
        # Only counted once, not again for the proxy model
        self.assertIn("Known media files: 1", output)
        self.assertTrue(self.exists("documents/hidden.txt"))

    def test_blank_missing_and_delete_invalid(self):
        blank = Document.objects.create(file="documents/missing.txt", hidden=True)
        output = run("--blank-missing=testapp.document.file")
        self.assertIn("Emptying testapp.Document.file of", output)
        blank.refresh_from_db()
        self.assertEqual(blank.file.name, "")

        Document.objects.create(file="documents/missing.txt", hidden=True)
        run("--delete-invalid=testapp.documentproxy.file")
        self.assertEqual(Document._base_manager.count(), 1)

        with self.assertRaisesRegex(CommandError, "Invalid fields"):
            run("--blank-missing=testapp.document.nothing")

    def test_refuse_without_references(self):
        self.create("documents/orphan.txt")
        with self.assertRaisesRegex(CommandError, "references no file at all"):
            run("--delete-orphans")
        self.assertTrue(self.exists("documents/orphan.txt"))
        # The dry run still works
        self.assertIn("Media files not in DB: 1", run())

    def test_failing_delete(self):
        for name in ["a.txt", "b.txt", "c.txt"]:
            self.create(f"documents/{name}")
        Document.objects.create(file="documents/referenced.txt")

        original = Command._delete_file

        def delete(self, storage, name):
            if name == "documents/b.txt":
                raise OSError("permission denied")
            original(self, storage, name)

        with mock.patch.object(Command, "_delete_file", delete):
            output = run("--delete-orphans")
        self.assertIn("Deleted: 2, failed: 1, not attempted: 0", output)
        self.assertIn("documents/b.txt: permission denied", output)
        self.assertFalse(self.exists("documents/c.txt"))

    def test_interrupted_delete(self):
        for name in ["a.txt", "b.txt", "c.txt"]:
            self.create(f"documents/{name}")
        Document.objects.create(file="documents/referenced.txt")

        original = Command._delete_file

        def delete(self, storage, name):
            if name == "documents/b.txt":
                raise KeyboardInterrupt
            original(self, storage, name)

        out = StringIO()
        with (
            mock.patch.object(Command, "_delete_file", delete),
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("prune_uploads", "--delete-orphans", stdout=out)
        self.assertIn("Deleted: 1, failed: 0, not attempted: 2", out.getvalue())
        self.assertTrue(self.exists("documents/c.txt"))

    def test_imagefield_processed(self):
        def processed(name, suffix):
            base = ImageFieldFile(None, Image._meta.get_field("image"), name)
            base = base._process_base(name)
            return f"{base.path}/{base.basename}{suffix}"

        kept = processed("images/kept.jpg", "abc.jpg")
        orphan = processed("images/gone.jpg", "abc.jpg")
        self.create("images/kept.jpg")
        self.create(kept)
        self.create(orphan)
        # Same directory, different basename
        lookalike = os.path.dirname(kept) + "/kept2-abc.jpg"
        self.create(lookalike)
        self.create("__other__/ignored.jpg")
        Image.objects.create(image="images/kept.jpg")

        # Not checked by default
        output = run("--delete-orphans")
        self.assertIn("Found media files: 1", output)
        self.assertTrue(self.exists(orphan))

        output = run("--delete-orphans", "--imagefield-processed")
        self.assertIn("Deleted: 2, failed: 0, not attempted: 0", output)
        self.assertTrue(self.exists(kept))
        self.assertFalse(self.exists(orphan))
        self.assertFalse(self.exists(lookalike))
        self.assertTrue(self.exists("images/kept.jpg"))
        self.assertTrue(self.exists("__other__/ignored.jpg"))

        # Processed files of documents (no imagefield) are orphans
        self.create(processed("documents/doc.jpg", "abc.jpg"))
        Document.objects.create(file="documents/doc.jpg")
        self.create("documents/doc.jpg")
        output = run("--delete-orphans", "--imagefield-processed")
        self.assertIn("Deleted: 1, failed: 0, not attempted: 0", output)


class S3TestCase(TestCase):
    def patch_storage(self, storage):
        patcher = mock.patch.object(
            Document._meta.get_field("file"), "storage", storage
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_django_storages(self):
        storage = DjangoStoragesS3(
            [
                s3_object("media/documents/referenced.txt"),
                s3_object("media/documents/orphan.txt"),
                s3_object("media/documents/new.txt", datetime.now(timezone.utc)),
                s3_object("media/documents/"),
                s3_object("media/other/orphan.txt"),
                s3_object("media/__processed__/abc/x.jpg"),
                s3_object("other-media/documents/orphan.txt"),
            ],
            location="media",
        )
        self.patch_storage(storage)
        command = Command()
        self.assertTrue(command._is_s3_storage(storage))
        self.assertIs(command._get_s3_client(storage), storage.client)

        Document.objects.create(file="documents/referenced.txt")
        output = run("--delete-orphans", "--prefix=documents/")
        self.assertIn("S3 (DjangoStoragesS3) bucket=bucket prefix=media/", output)
        self.assertEqual(storage.client.calls, [("bucket", "media/documents/")])
        self.assertEqual(storage.deleted, ["documents/orphan.txt"])

        storage.client.calls.clear()
        storage.deleted.clear()
        run("--delete-orphans")
        self.assertEqual(storage.client.calls, [("bucket", "media/")])
        self.assertEqual(storage.deleted, ["documents/orphan.txt", "other/orphan.txt"])

    def test_django_s3_storage(self):
        storage = DjangoS3Storage(
            [
                s3_object("documents/referenced.txt"),
                s3_object("documents/orphan.txt"),
                # Naive datetimes are UTC
                s3_object(
                    "documents/new.txt", datetime.now(timezone.utc).replace(tzinfo=None)
                ),
                s3_object("documents/unknown-age.txt", None),
            ]
        )
        self.patch_storage(storage)
        self.assertIs(Command()._get_s3_client(storage), storage.client)

        Document.objects.create(file="documents/referenced.txt")
        output = run("--delete-orphans")
        self.assertIn("S3 (DjangoS3Storage) bucket=bucket prefix=(none)", output)
        self.assertIn("too new, kept", output)
        self.assertEqual(storage.client.calls, [("bucket", "")])
        self.assertEqual(storage.deleted, ["documents/orphan.txt"])

    def test_django_s3_storage_key_prefix(self):
        storage = DjangoS3Storage(
            [s3_object("prefix/a.txt"), s3_object("prefix/b.txt")],
            key_prefix="prefix",
        )
        self.patch_storage(storage)
        Document.objects.create(file="a.txt")
        run("--delete-orphans")
        self.assertEqual(storage.client.calls, [("bucket", "prefix/")])
        self.assertEqual(storage.deleted, ["b.txt"])

    def test_unusual_names(self):
        storage = DjangoStoragesS3(
            [
                s3_object("documents//referenced.txt"),
                s3_object("documents//orphan.txt"),
                s3_object("documents/orphan.txt"),
                s3_object("/documents/orphan2.txt"),
            ]
        )
        self.patch_storage(storage)
        # The storage resolves this to "documents/referenced.txt"
        Document.objects.create(file="documents//referenced.txt")
        output = run("--delete-orphans")
        self.assertIn("unusual names, never deleted: 2", output)
        self.assertIn("documents//orphan.txt", output)
        self.assertEqual(storage.deleted, ["documents/orphan.txt"])

    def test_not_s3(self):
        command = Command()
        self.assertFalse(command._is_s3_storage(SimpleNamespace(location="x")))
        # Some other storage with a bucket_name, but no boto3 connection
        self.assertFalse(
            command._is_s3_storage(
                SimpleNamespace(bucket_name="b", connection=SimpleNamespace())
            )
        )


class GenericStorageTestCase(TestCase):
    def test_storage_api(self):
        files = {
            "documents/referenced.txt": OLD,
            "documents/orphan.txt": OLD,
            "documents/naive-new.txt": datetime.now(),
            "documents/unknown.txt": None,
            "__cache__/x.txt": OLD,
            "other/orphan.txt": OLD,
        }

        class MemoryStorage:
            def __init__(self):
                self.deleted = []

            def listdir(self, path):
                prefix = f"{path}/" if path else ""
                below = [n[len(prefix) :] for n in files if n.startswith(prefix)]
                if not below:
                    raise FileNotFoundError(path)
                return (
                    sorted({n.split("/")[0] for n in below if "/" in n}),
                    sorted(n for n in below if "/" not in n),
                )

            def get_modified_time(self, name):
                if files[name] is None:
                    raise NotImplementedError
                return files[name]

            def delete(self, name):
                self.deleted.append(name)

        storage = MemoryStorage()
        with mock.patch.object(Document._meta.get_field("file"), "storage", storage):
            Document.objects.create(file="documents/referenced.txt")
            output = run("--delete-orphans", "--prefix=documents/", "--prefix=nothing/")
        self.assertIn("Found media files: 4", output)
        self.assertEqual(storage.deleted, ["documents/orphan.txt"])

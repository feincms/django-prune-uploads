import os
import posixpath
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from django.apps import apps
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db.models import FileField


EXCLUDE_DIRS = [
    r"^__.+__$",
]

#: Directory in which django-imagefield stores its processed images
PROCESSED_DIR = "__processed__"

DEFAULT_MIN_AGE_HOURS = 24


def normalize_name(name):
    """The name as a storage resolves it (e.g. ``a//b`` -> ``a/b``)"""
    return posixpath.normpath(name.replace("\\", "/").lstrip("/"))


def _aware(modified, *, assume_utc):
    if modified is not None and modified.tzinfo is None:
        # Naive datetimes: UTC for S3, local time for Django's storage API
        if assume_utc:
            return modified.replace(tzinfo=timezone.utc)
        return modified.astimezone()
    return modified


class Command(BaseCommand):
    help = "Manage uploads"

    include_processed = False
    prefixes = ("",)

    def _should_exclude_path(self, path):
        """Check if a path should be excluded based on EXCLUDE_DIRS patterns."""
        # Only check directories, not the file name itself
        parts = path.split("/")[:-1]
        for idx, part in enumerate(parts):
            if idx == 0 and part == PROCESSED_DIR and self.include_processed:
                continue
            for pattern in EXCLUDE_DIRS:
                if re.match(pattern, part):
                    return True
        return False

    def _is_listed(self, name):
        """Whether the listing of the storage would contain this name"""
        return name.startswith(self.prefixes) and not self._should_exclude_path(name)

    def _progress(self, count):
        if count % 1000 == 0:
            self.stdout.write(f"  Found {count} files so far...")

    def _get_s3_client(self, storage):
        """The boto3 S3 client of the storage backend, or ``None``."""
        if hasattr(storage, "s3_connection"):
            # django-s3-storage (etianen): already a client
            client = storage.s3_connection
        elif hasattr(storage, "bucket_name") and hasattr(storage, "connection"):
            # django-storages: the connection is a boto3 resource
            client = getattr(getattr(storage.connection, "meta", None), "client", None)
        else:
            return None
        return client if hasattr(client, "get_paginator") else None

    def _get_s3_bucket_and_prefix(self, storage):
        """Extract bucket name and key prefix from storage backend."""
        bucket_name = None
        prefix = ""

        s3_settings = getattr(storage, "settings", None)
        if getattr(s3_settings, "AWS_S3_BUCKET_NAME", None):
            # django-s3-storage (etianen)
            bucket_name = s3_settings.AWS_S3_BUCKET_NAME
            prefix = getattr(s3_settings, "AWS_S3_KEY_PREFIX", "") or ""
        elif getattr(storage, "bucket_name", None):
            # django-storages
            bucket_name = storage.bucket_name
            prefix = getattr(storage, "location", "") or ""

        prefix = prefix.strip("/")
        return bucket_name, f"{prefix}/" if prefix else ""

    def _is_s3_storage(self, storage):
        """Check if the storage backend is S3-based."""
        return bool(
            self._get_s3_bucket_and_prefix(storage)[0]
            and self._get_s3_client(storage) is not None
        )

    def _enumerate_s3_files(self, storage):
        """{name: modified} of the files in S3, listed using boto3 directly."""
        client = self._get_s3_client(storage)
        bucket_name, key_prefix = self._get_s3_bucket_and_prefix(storage)
        paginator = client.get_paginator("list_objects_v2")

        files = {}
        for prefix in self.prefixes:
            pages = paginator.paginate(Bucket=bucket_name, Prefix=key_prefix + prefix)
            for page in pages:
                for obj in page.get("Contents", ()):
                    key = obj["Key"]
                    if not key.startswith(key_prefix):
                        continue
                    name = key[len(key_prefix) :]
                    # Skip directories (keys ending with /) and excluded paths
                    if name.endswith("/") or not self._is_listed(name):
                        continue
                    files[name] = _aware(obj.get("LastModified"), assume_utc=True)
                    self._progress(len(files))
        return files

    def _enumerate_filesystem_files(self, storage):
        """{name: modified} of the files of a FileSystemStorage."""
        root = os.path.abspath(str(storage.location))

        files = {}
        for prefix in self.prefixes:
            # Walk the deepest directory containing everything below the prefix
            start = os.path.join(root, *prefix.split("/")[:-1])
            for dirpath, dirnames, filenames in os.walk(start, followlinks=True):
                relpath = os.path.relpath(dirpath, root).replace(os.sep, "/")
                relpath = "" if relpath == "." else f"{relpath}/"
                dirnames[:] = [
                    d
                    for d in dirnames
                    if not self._should_exclude_path(f"{relpath}{d}/")
                ]
                for filename in filenames:
                    name = f"{relpath}{filename}"
                    if not self._is_listed(name):
                        continue
                    try:
                        mtime = os.stat(os.path.join(dirpath, filename)).st_mtime
                    except OSError:
                        files[name] = None
                    else:
                        files[name] = datetime.fromtimestamp(mtime, tz=timezone.utc)
                    self._progress(len(files))
        return files

    def _enumerate_storage_files(self, storage):
        """{name: modified} of the files, listed using the storage API."""
        files = {}

        def walk(path):
            try:
                dirs, filenames = storage.listdir(path)
            except FileNotFoundError:
                return
            for filename in filenames:
                name = posixpath.join(path, filename)
                if not self._is_listed(name):
                    continue
                try:
                    modified = storage.get_modified_time(name)
                except (NotImplementedError, OSError):
                    modified = None
                files[name] = _aware(modified, assume_utc=False)
                self._progress(len(files))
            for directory in dirs:
                if not self._should_exclude_path(posixpath.join(path, directory, "")):
                    walk(posixpath.join(path, directory))

        for prefix in self.prefixes:
            walk(posixpath.dirname(prefix))
        return files

    def _describe_storage(self, storage):
        name = storage.__class__.__name__
        if self._is_s3_storage(storage):
            bucket_name, prefix = self._get_s3_bucket_and_prefix(storage)
            return f"S3 ({name}) bucket={bucket_name} prefix={prefix or '(none)'}"
        if isinstance(storage, FileSystemStorage):
            return f"Filesystem ({name}) location={storage.location}"
        return name

    def _enumerate_files(self, storage):
        if self._is_s3_storage(storage):
            return self._enumerate_s3_files(storage)
        if isinstance(storage, FileSystemStorage):
            return self._enumerate_filesystem_files(storage)
        return self._enumerate_storage_files(storage)

    def _delete_file(self, storage, filename):
        """Delete a file using Django's storage API."""
        storage.delete(filename)

    def add_arguments(self, parser):
        parser.add_argument(
            "--delete-orphans",
            action="store_true",
            help="Delete orphaned files.",
        )
        parser.add_argument(
            "--blank-missing",
            action="append",
            metavar="app.model.field",
            default=[],
            help=(
                "Empty blank file field <app.model.field> if referenced"
                " media file is missing."
            ),
        )
        parser.add_argument(
            "--delete-invalid",
            action="append",
            metavar="app.model.field",
            default=[],
            help=(
                "Delete instances where <app.model.field> references a"
                " non-existing media file."
            ),
        )
        parser.add_argument(
            "--min-age-hours",
            type=float,
            default=DEFAULT_MIN_AGE_HOURS,
            help=(
                "Unreferenced files modified more recently (or whose age is"
                " unknown) are kept (default: %(default)s, 0 disables the check)."
            ),
        )
        parser.add_argument(
            "--prefix",
            action="append",
            dest="prefixes",
            metavar="PREFIX",
            default=[],
            help=(
                "Only consider files below this prefix, e.g. 'documents/'"
                " (can be given several times; default: everything)."
            ),
        )
        parser.add_argument(
            "--imagefield-processed",
            action="store_true",
            help=(
                f"Also check {PROCESSED_DIR}/ (django-imagefield): processed"
                " images of referenced images are kept, the others are orphans."
            ),
        )

    def handle(self, **options):
        if options["min_age_hours"] < 0:
            raise CommandError("--min-age-hours must not be negative.")
        self.prefixes = tuple(sorted({p.lstrip("/") for p in options["prefixes"]}))
        self.prefixes = self.prefixes or ("",)
        self.include_processed = options["imagefield_processed"]

        filefields, blank_missing_fields, delete_invalid_fields = self._file_fields(
            options
        )
        storages = []
        for fields in filefields.values():
            for field in fields:
                if field.storage not in storages:
                    storages.append(field.storage)
        # If there are no file fields at all, use default_storage
        if not storages:
            storages.append(default_storage)

        known_by_storage, processed_by_storage = self._collect_references(
            filefields, storages
        )
        known_count = sum(len(known) for known in known_by_storage.values())

        self._write_section(f"Known media files: {known_count}")
        if options["delete_orphans"] and not known_count:
            # E.g. an empty or the wrong database: everything would look orphaned
            raise CommandError(
                "The database references no file at all; not deleting orphans."
            )

        if self.prefixes != ("",):
            self.stdout.write(f"Only files below: {', '.join(self.prefixes)}")
        self.stdout.write(f"Found {len(storages)} storage backend(s)")
        existing_by_storage = {}
        for idx, storage in enumerate(storages, 1):
            self.stdout.write(
                f"Storage {idx}/{len(storages)}: {self._describe_storage(storage)}"
            )
            existing_by_storage[storage] = self._enumerate_files(storage)
        self.stdout.write(
            f"Found media files: {sum(map(len, existing_by_storage.values()))}"
        )

        self._write_section()
        self._handle_missing(
            known_by_storage,
            existing_by_storage,
            blank_missing_fields=blank_missing_fields,
            delete_invalid_fields=delete_invalid_fields,
            verbosity=options["verbosity"],
        )

        self._write_section()
        orphans_by_storage = self._find_orphans(
            known_by_storage,
            processed_by_storage,
            existing_by_storage,
            min_age_hours=options["min_age_hours"],
            verbosity=options["verbosity"],
        )
        if options["delete_orphans"]:
            self._delete_orphans(orphans_by_storage)
        elif options["verbosity"] > 1:
            self._write_by_storage(orphans_by_storage)

    def _write_section(self, line=None):
        self.stdout.write("\n")
        self.stdout.write("#" * 79)
        if line:
            self.stdout.write(line)

    def _file_fields(self, options):
        """File fields per model, and the fields to blank or delete if missing"""
        filefields = defaultdict(list)
        selected = {
            option: {name.lower(): None for name in options[option]}
            for option in ("blank_missing", "delete_invalid")
        }

        for model in apps.get_models():
            for field in model._meta.get_fields():
                if not isinstance(field, FileField):
                    continue
                key = f"{model._meta.label_lower}.{field.name.lower()}"
                for fields in selected.values():
                    if key in fields:
                        fields[key] = field
                # Read each column once (not again for proxies and children)
                if field.model is model and field.concrete:
                    filefields[model].append(field)

        for option, fields in selected.items():
            if invalid := {key for key, field in fields.items() if field is None}:
                raise CommandError(
                    f"{option.replace('_', '-')}: Invalid fields {invalid!r}"
                )

        self._write_section("File fields:")
        self.stdout.write(
            "\n".join(
                sorted(
                    f"{model._meta.label}: {', '.join(field.name for field in fields)}"
                    for model, fields in filefields.items()
                )
            )
        )
        self.stdout.write()
        return (
            filefields,
            set(selected["blank_missing"].values()),
            set(selected["delete_invalid"].values()),
        )

    def _collect_references(self, filefields, storages):
        """Referenced names and imagefield's processed file prefixes per storage

        Returns ``{storage: {name: [(model, field, pk), ...]}}`` (names as
        stored) and ``{storage: {directory: {basename prefix, ...}}}``.
        """
        if self.include_processed:
            try:
                from imagefield.fields import (  # noqa: PLC0415
                    ImageField,
                    ImageFieldFile,
                )
            except ImportError:
                raise CommandError(
                    "--imagefield-processed requires django-imagefield."
                ) from None
        else:
            ImageField = ()  # noqa: N806

        known_by_storage = {storage: defaultdict(list) for storage in storages}
        processed_by_storage = {storage: defaultdict(set) for storage in storages}
        for model, fields in filefields.items():
            # _base_manager: a filtering default manager would hide references
            for pk, *names in model._base_manager.order_by().values_list(
                "pk", *[field.name for field in fields]
            ):
                for field, name in zip(fields, names):
                    if not name:
                        continue
                    known_by_storage[field.storage][name].append((model, field, pk))
                    if not isinstance(field, ImageField):
                        continue
                    # Computed from the name as stored, like imagefield does
                    for candidate in {name, normalize_name(name)}:
                        file = ImageFieldFile(None, field, candidate)
                        base = file._process_base(candidate)
                        processed_by_storage[field.storage][
                            normalize_name(base.path)
                        ].add(base.basename)
        return known_by_storage, processed_by_storage

    def _handle_missing(
        self,
        known_by_storage,
        existing_by_storage,
        *,
        blank_missing_fields,
        delete_invalid_fields,
        verbosity,
    ):
        missing = defaultdict(list)
        not_checked = 0
        for storage, known in known_by_storage.items():
            existing = existing_by_storage[storage]
            for name in sorted(known):
                normalized = normalize_name(name)
                if not self._is_listed(normalized):
                    # Outside the prefixes or in an excluded directory
                    not_checked += 1
                    continue
                if name in existing or normalized in existing:
                    continue

                for model, field, pk in known[name]:
                    if field.blank and field in blank_missing_fields:
                        self.stdout.write(
                            f"Emptying {model._meta.label}.{field.name} of {pk} ({name})"
                        )
                        model._base_manager.filter(pk=pk).update(**{field.name: ""})
                    elif field in delete_invalid_fields:
                        self.stdout.write(
                            f"Deleting {model._meta.label} of {pk} because of invalid {field.name} ({name})"
                        )
                        model._base_manager.filter(pk=pk).delete()
                    else:
                        missing[(model, field)].append(name)

        self.stdout.write(
            f"Media files not in file system: {sum(map(len, missing.values()))}"
        )
        if not_checked:
            self.stdout.write(
                f"Media files outside of the checked prefixes: {not_checked}"
            )
        for (model, field), names in missing.items():
            self.stdout.write(f"{model._meta.label}.{field.name}: {len(names)}")
            if verbosity > 1:
                self.stdout.write("\n".join(sorted(names)))
                self.stdout.write()

    def _find_orphans(
        self,
        known_by_storage,
        processed_by_storage,
        existing_by_storage,
        *,
        min_age_hours,
        verbosity,
    ):
        """Report the unreferenced files and return the orphans per storage"""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=min_age_hours)
        orphans_by_storage, too_new_by_storage, unusual_by_storage = {}, {}, {}
        for storage, files in existing_by_storage.items():
            known = {
                n
                for name in known_by_storage[storage]
                for n in (name, normalize_name(name))
            }
            processed = processed_by_storage[storage]
            orphans, too_new, unusual = [], [], []
            for name, modified in files.items():
                if name in known or self._is_processed_of_known(name, processed):
                    continue
                if normalize_name(name) != name:
                    # The storage would resolve this name to another file
                    unusual.append(name)
                elif min_age_hours and (modified is None or modified > cutoff):
                    # Possibly stored before the row referring to it was saved
                    too_new.append(name)
                else:
                    orphans.append(name)
            orphans_by_storage[storage] = sorted(orphans)
            too_new_by_storage[storage] = sorted(too_new)
            unusual_by_storage[storage] = sorted(unusual)

        self.stdout.write(
            f"Media files not in DB: {sum(map(len, orphans_by_storage.values()))}"
        )
        if total := sum(map(len, too_new_by_storage.values())):
            self.stdout.write(
                "Media files not in DB but too new, kept (modified within the"
                f" last {min_age_hours:g} hours or age unknown): {total}"
            )
            if verbosity > 1:
                self._write_by_storage(too_new_by_storage)
        if total := sum(map(len, unusual_by_storage.values())):
            self.stdout.write(
                self.style.WARNING(
                    f"Media files not in DB with unusual names, never deleted: {total}"
                )
            )
            self._write_by_storage(unusual_by_storage)
        return orphans_by_storage

    def _is_processed_of_known(self, name, processed):
        if not processed or not name.startswith(f"{PROCESSED_DIR}/"):
            return False
        path, filename = posixpath.split(name)
        return any(filename.startswith(base) for base in processed.get(path, ()))

    def _write_by_storage(self, names_by_storage):
        for storage, names in names_by_storage.items():
            if names:
                self.stdout.write(f"\n{storage.__class__.__name__}:")
                self.stdout.write("\n".join(names))

    def _delete_orphans(self, orphans_by_storage):
        total = sum(len(orphans) for orphans in orphans_by_storage.values())
        deleted, failed = 0, []
        try:
            for storage, orphans in orphans_by_storage.items():
                if not orphans:
                    continue
                self.stdout.write(
                    f"Deleting {len(orphans)} orphan(s) from"
                    f" {storage.__class__.__name__}"
                )
                for name in orphans:
                    self.stdout.write(f"  {name}")
                    try:
                        self._delete_file(storage, name)
                    except Exception as exc:  # noqa: BLE001 - report and continue
                        failed.append((name, exc))
                        self.stdout.write(self.style.ERROR(f"  Failed: {exc}"))
                    else:
                        deleted += 1
        finally:
            # Also after an interrupt, so a partial run is traceable
            self.stdout.write(
                f"Deleted: {deleted}, failed: {len(failed)},"
                f" not attempted: {total - deleted - len(failed)}"
            )
            for name, exc in failed:
                self.stdout.write(self.style.ERROR(f"  {name}: {exc}"))

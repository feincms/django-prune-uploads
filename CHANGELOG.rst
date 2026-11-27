Change log
==========

Next version
~~~~~~~~~~~~

0.4 (2026-11-27)
~~~~~~~~~~~~~~~~

- Fixed listing S3 storages of django-storages: its ``connection`` is a boto3
  resource, the client is ``connection.meta.client``. S3 storages are now
  detected by their attributes instead of their class name.
- Added ``--min-age-hours`` (default: 24): unreferenced files modified more
  recently or of unknown age are kept and reported separately. **This changes
  the default behavior**; use ``--min-age-hours=0`` for the old one.
- Added ``--prefix`` to only consider files below the given prefixes.
- Added ``--imagefield-processed`` to also check the processed images of
  django-imagefield.
- References are read through ``_base_manager`` instead of
  ``_default_manager``, and only once per column (not again for proxy models
  and multi-table inheritance children). References outside the listed files
  (other prefixes, excluded directories) are no longer reported as missing,
  blanked or deleted.
- ``--delete-orphans`` refuses to run if the database references no file at
  all, reports failing deletions and continues, and prints a summary also
  after an interrupt. Names the storage would resolve to another file are
  never deleted.
- Storages which are neither S3 nor ``FileSystemStorage`` are listed using the
  storage API instead of walking ``MEDIA_ROOT``.
- Invalid field names for ``--blank-missing`` and ``--delete-invalid`` raise a
  ``CommandError``.
- Added a test suite. Requires Python 3.10 or later and Django 4.2 or later.
- Switched to ``pyproject.toml`` and hatchling, and to ruff for linting.
  ``prune_uploads.VERSION`` has been removed, use ``__version__``.
- Fixed orphan detection and deletion to work correctly per storage backend when
  multiple storages are in use (files are now only deleted from storages where
  they are actually orphaned).


0.3 (2025-10-11)
~~~~~~~~~~~~~~~~

- Added support for S3-based storage backends (django-storages, django-s3-storage)
  using boto3 directly for significantly faster file enumeration.
- Added optional ``s3`` extra for installing boto3 dependency:
  ``pip install django-prune-uploads[s3]``
- Added progress reporting during file enumeration (prints status every 1000 files).
- Added support for multiple storage backends per project (when different FileFields
  use different storage backends).


0.2 (2022-08-09)
~~~~~~~~~~~~~~~~

- Switched from ``null=True`` to ``blank=True`` for file fields (renamed
  ``--nullify-missing`` to ``--blank-missing``).
- Added support for ``MEDIA_ROOT`` being a ``Path`` instance.


0.1 (2020-10-28)
~~~~~~~~~~~~~~~~

- Initial release.

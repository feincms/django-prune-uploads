# django-prune-uploads — agent notes

A single management command, `prune_uploads`
(`prune_uploads/management/commands/prune_uploads.py`), which compares the
files in the storages of all `FileField`s with the names the database refers
to: it reports referenced files missing in the storage (optionally blanking
the field or deleting the row) and files no row refers to (orphans,
optionally deleted). Without options it changes nothing.

## Running tests

Use **tox** (with `tox-uv`, so it provisions Python/Django itself; don't
hand-roll a venv):

```bash
tox -l               # list the environments
tox -e py313-dj52    # one combination
tox run-parallel     # the whole matrix
```

The matrix lives in `tox.ini` (`tests/manage.py test testapp`). Only use env
names from its `envlist`: an undefined Django factor has no `deps` entry and
tox silently installs whatever Django the extras pull in.

- Tests live in `tests/testapp/`; imports at the top of test files.
- **Never touch a real bucket.** S3 storages are mocked objects with the
  attributes of each backend shape (see below), the filesystem storage uses
  a temporary `MEDIA_ROOT`. No network access in tests.

## How the command works

- **References** are read through `_base_manager` (a filtering default
  manager would make referenced files look orphaned), only from fields whose
  `field.model is model` (no duplicates from proxy models or multi-table
  inheritance), grouped per storage. Names are also compared normalized
  (`a//b`, leading `/`), since the storage resolves them that way.
- **Listing** per storage, three paths:
  - S3, detected by attributes, not by class name:
    - django-storages (`S3Storage`/`S3Boto3Storage`): `bucket_name`,
      `location` (key prefix), `connection` is a boto3 *resource*, so the
      client is `connection.meta.client`.
    - django-s3-storage (etianen): `settings.AWS_S3_BUCKET_NAME`,
      `settings.AWS_S3_KEY_PREFIX`, `s3_connection` is already a client.
    - Listed with `list_objects_v2`; `LastModified` gives the age without
      extra requests.
  - `FileSystemStorage` (and subclasses): `os.walk` + `os.stat` mtime.
  - Anything else: the generic `listdir`/`get_modified_time` API.
- **Prefixes** (`--prefix`, repeatable): only files below them are listed,
  checked or deleted; references outside them are not checked for missing
  files either (they would otherwise look missing and be blanked/deleted).
- **Excluded directories** (`EXCLUDE_DIRS`, `__something__`) are never listed.
  The exception is django-imagefield's `__processed__/` with
  `--imagefield-processed`: a processed file counts as referenced if it has
  the directory and file name prefix of a referenced imagefield `ImageField`
  value (`ImageFieldFile(None, field, name)._process_base(name)`, i.e.
  `__processed__/<bins of the SHA-1 of the name>/<basename>-`); the rest are
  orphans.
- **Too new** (`--min-age-hours`, default 24): unreferenced files modified
  more recently, or whose age is unknown, are kept and reported separately;
  code often stores a file before saving the row that refers to it.
- **Safety:** `--delete-orphans` refuses if the database references no file
  at all; names the storage would resolve to another key are reported and
  never deleted; a failing delete is reported and the run continues; the
  summary (deleted / failed / not attempted) is printed also after an
  interrupt.
- Project-specific guards (e.g. "not from a local database against the
  production bucket") stay in the project: subclass `Command` and check
  before calling `super().handle()`. The README shows this.

Motivation and reference for these features: the `cleanup_orphaned_media`
command of swiss-schools.ch (`~/projects/sites/swiss-schools.ch`), which this
command should be able to replace.

## Compatibility

- Keep the existing CLI options (`--delete-orphans`, `--blank-missing`,
  `--delete-invalid`, `-v2` listing) working.
- boto3 is only needed by the S3 storages themselves (`s3` extra); the
  command doesn't import it. django-imagefield is optional and only imported
  with `--imagefield-processed`.

## Docs

- `README.rst` is the single doc. Heading hierarchy: `=` with overline for the
  title, `=` for level 1, `~` for level 2, `-` for level 3; don't skip levels.
- Every user-visible change gets a `CHANGELOG.rst` entry under "Next
  version".
- After editing `README.rst`, validate with
  `uv build && uvx twine check dist/*`.

## Lint

`pre-commit run --all-files` (ruff-check, ruff-format, django-upgrade,
pyproject-fmt, validate-pyproject; config in `.pre-commit-config.yaml`, ruff
settings in `pyproject.toml`). Split code where that reads better; otherwise
silence complexity checks (mccabe, `PLR0912`, ...) with a `noqa` instead of
contorting it.

## Packaging

`pyproject.toml` with hatchling; the version is `__version__ = "x.y.z"` in
`prune_uploads/__init__.py` (a string literal: hatch and `make-release` read
it with a regex).

## Git and releases

- Always commit, without being asked: feature by feature (one commit per
  logical change), short subject line, usually no body.
- Commits without attribution: no `Co-Authored-By` trailer, no "Generated
  with" line.
- Never use `--no-verify`; stage files by name (no `git add -A`).
- Never bump the version (`prune_uploads/__init__.py`) or rename the
  "Next version" heading yourself: `make-release` takes care of that.
- Never tag, release or push without asking. Pushing a tag publishes to PyPI
  (`.github/workflows/publish.yml`, trusted publishing, environment
  `release`).

import os
import tempfile


DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "imagefield",
    "prune_uploads",
    "testapp",
]

MEDIA_ROOT = os.path.join(tempfile.gettempdir(), "prune-uploads-tests")
MEDIA_URL = "/media/"
SECRET_KEY = "supersikret"
USE_TZ = True

# The tests only store names, there are no actual images to process
IMAGEFIELD_AUTOGENERATE = False
IMAGEFIELD_BIN_DEPTH = 2

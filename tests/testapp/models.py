from django.db import models
from imagefield.fields import ImageField


class VisibleManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(hidden=False)


class Document(models.Model):
    file = models.FileField(upload_to="documents/", blank=True)
    hidden = models.BooleanField(default=False)

    objects = VisibleManager()


class DocumentProxy(Document):
    class Meta:
        proxy = True


class Image(models.Model):
    image = ImageField(upload_to="images/", blank=True, auto_add_fields=True)

from django.core.files.base import ContentFile


def clone_image_upload(upload):
    """Copy uploaded bytes for an independent original ImageField write."""
    file = upload.file if hasattr(upload, 'file') else upload
    name = upload.name
    file.seek(0)
    content = file.read()
    file.seek(0)
    return ContentFile(content, name=name)

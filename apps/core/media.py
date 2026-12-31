"""Public raster-only media serving; no HTML/SVG or private attachments."""
from pathlib import Path
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.exceptions import ImproperlyConfigured
from django.http import FileResponse, Http404
from django.views.decorators.http import require_safe

RASTER_TYPES = {'.jpg':'image/jpeg', '.jpeg':'image/jpeg', '.png':'image/png', '.webp':'image/webp', '.gif':'image/gif'}


class PersistentMediaStorage(FileSystemStorage):
    def _save(self, name, content):
        # The operator creates this sentinel only on the configured mounted volume.
        # Do not create a fallback directory on an ephemeral container filesystem.
        root = Path(self.location)
        if not root.is_dir() or not (root / '.destinos-media-volume').is_file():
            raise ImproperlyConfigured('O volume persistente de imagens não está disponível.')
        return super()._save(name, content)


@require_safe
def public_image(request, path):
    root = Path(settings.MEDIA_ROOT).resolve()
    if not (root / '.destinos-media-volume').is_file():
        raise Http404
    try:
        file = (root / path).resolve(strict=True)
        file.relative_to(root)
    except (OSError, ValueError, RuntimeError):
        raise Http404
    mime = RASTER_TYPES.get(file.suffix.lower())
    if not mime or not file.is_file():
        raise Http404
    try:
        response = FileResponse(file.open('rb'), content_type=mime)
    except OSError:
        raise Http404
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return response

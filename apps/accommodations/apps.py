from django.apps import AppConfig

class AccommodationsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.accommodations'
    verbose_name = 'Alojamentos'

    def ready(self):
        from .catalog import connect_catalog_signals
        connect_catalog_signals()

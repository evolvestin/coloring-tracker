from app.models import RuntimeSetting


def get_runtime_setting(key, default='', *, environment=None):
    """Read an application setting from the admin managed database table."""
    from django.conf import settings

    environment = environment or settings.ENVIRONMENT
    setting = RuntimeSetting.objects.filter(key=key).first()
    if setting is None:
        return default
    if not setting.value_for_environment(environment):
        return default
    return setting.typed_value(environment)

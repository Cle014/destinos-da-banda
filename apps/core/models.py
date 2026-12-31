from django.conf import settings
from django.db import models


class CustomerIdentity(models.Model):
    """A customer email verified through a one-time activation link.

    Existing staff/legacy users are not implicitly verified by matching email.
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='customer_identity')
    email_normalized = models.EmailField(max_length=254, unique=True)
    verified_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

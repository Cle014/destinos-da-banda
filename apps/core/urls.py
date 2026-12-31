
from django.urls import path
from . import views, customer

app_name = 'core'  # Namespace para usar em templates: {% url 'core:home' %}

urlpatterns = [
    path('', views.home_view, name='home'),
    path('conta/', customer.customer_home, name='customer_home'),
    path('conta/entrar/', customer.customer_login, name='customer_login'),
    path('conta/sair/', customer.customer_logout, name='customer_logout'),
    path('conta/associar/', customer.customer_claim, name='customer_claim'),
    path('conta/criar/', customer.customer_register, name='customer_register'),
    path('conta/activar/<str:uidb64>/<str:token>/', customer.customer_activate, name='customer_activate'),
    path('conta/recuperar/', customer.customer_reset, name='customer_reset'),
    path('conta/recuperar/<str:uidb64>/<str:token>/', customer.customer_reset_confirm, name='customer_reset_confirm'),
]

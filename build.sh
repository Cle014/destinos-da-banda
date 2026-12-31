#!/usr/bin/env bash
set -o errexit

pip install --upgrade pip
pip install -r requirements/prod.txt

python manage.py collectstatic --no-input
python manage.py migrate --no-input

if [ -f "initial_data.json" ]; then
  python manage.py shell -c "
from apps.destinations.models import Destination
from django.core.management import call_command
if Destination.objects.count() == 0:
    call_command('loaddata', 'initial_data.json')
    print('Dados iniciais carregados com sucesso.')
"
fi

# Privileged accounts are provisioned explicitly by an authorised operator.

import pytest
from django.core.management import call_command


@pytest.fixture
def game(db):
    call_command("seed_game", verbosity=0)


@pytest.fixture
def client():
    from rest_framework.test import APIClient
    return APIClient()

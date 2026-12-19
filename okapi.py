import base64
import json
import os

import httpx

import config  # noqa: F401  charge .env dans os.environ


def _env(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if not val:
        raise EnvironmentError(f"[Rosetta] Variable manquante dans .env : {key}")
    return val


def get_okapi_token(client_id=None, client_secret=None, scope=None):
    response = httpx.post(
        _env("OKAPI_URL"),
        data={
            "grant_type": "client_credentials",
            "scope": scope or _env("OKAPI_LITELLM_APP_SCOPE"),
        },
        auth=(client_id or _env("OKAPI_CLIENT_ID"), client_secret or _env("OKAPI_CLIENT_SECRET")),
        timeout=30,
    )
    if response.status_code != 200:
        try:
            detail = response.json()
        except:
            detail = response.text
        raise EnvironmentError(f"Okapi {response.status_code}: {detail}")
    return response.json()["access_token"]
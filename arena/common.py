import json
from functools import wraps

import yaml
from django.http import JsonResponse
from django.views.decorators.cache import never_cache

from . import ai

YAML_CONTENT_TYPES = frozenset(
    {"application/yaml", "application/x-yaml", "text/yaml"}
)
MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024


class Problem(Exception):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


def endpoint(method="GET", *, admin=False, public=False):
    def decorate(fn):
        @never_cache
        @wraps(fn)
        def view(request, *args, **kwargs):
            try:
                if request.method != method:
                    raise Problem("Method not allowed.", 405)
                if not public and not request.user.is_authenticated:
                    raise Problem("Please sign in.", 401)
                if admin and not request.user.is_staff:
                    raise Problem("Administrator access required.", 403)
                if request.content_type == "application/json":
                    if len(request.body) > MAX_REQUEST_BODY_BYTES:
                        raise Problem("Request body must be under 4 MB.")
                    try:
                        data = json.loads(request.body)
                    except (ValueError, UnicodeError):
                        raise Problem("Invalid JSON.")
                    if not isinstance(data, dict):
                        raise Problem("Expected a JSON object.")
                    request.payload = data
                elif request.content_type in YAML_CONTENT_TYPES:
                    if len(request.body) > MAX_REQUEST_BODY_BYTES:
                        raise Problem("Request body must be under 4 MB.")
                    try:
                        text = request.body.decode("utf-8")
                        data = yaml.safe_load(text)
                    except (UnicodeError, yaml.YAMLError, RecursionError):
                        raise Problem("Invalid YAML.")
                    if not isinstance(data, dict):
                        raise Problem("Expected a YAML mapping.")
                    request.payload = data
                else:
                    request.payload = request.POST
                return JsonResponse(
                    fn(request, *args, **kwargs),
                    json_dumps_params={"ensure_ascii": False},
                )
            except Problem as exc:
                return JsonResponse({"error": str(exc)}, status=exc.status)
            except ai.ModelError as exc:
                return JsonResponse({"error": str(exc)}, status=503)

        return view

    return decorate


def string(value, name, limit, required=True):
    if (
        not isinstance(value, str)
        or len(value.strip()) > limit
        or (required and not value.strip())
    ):
        raise Problem(f"Enter a valid {name} (up to {limit} characters).")
    return value.strip()


def integer(value, name="number", lower=1, upper=2147483647):
    if type(value) is int or (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) <= 10
    ):
        n = int(value)
        if lower <= n <= upper:
            return n
    raise Problem(f"Invalid {name}.")


def scope(data):
    from .models import Collection

    ids = data.get("collections")
    if not isinstance(ids, list) or not ids:
        raise Problem("Select at least one collection.")
    ids = sorted({integer(v, "collection") for v in ids})
    if Collection.objects.filter(id__in=ids).count() != len(ids):
        raise Problem("A selected collection is unavailable.")
    return ids


def audio_file(request):
    file = request.FILES.get("audio")
    if file is None or file.size > 8 * 1024 * 1024:
        raise Problem("A WAV recording of up to 8 MB is required.")
    audio = file.read()
    try:
        ai.check_wav(audio)
    except ValueError as exc:
        raise Problem(str(exc))
    return audio


def nickname(user):
    return user.first_name or f"Player {user.pk}"

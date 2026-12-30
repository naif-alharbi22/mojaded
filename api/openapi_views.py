from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .openapi import build_schema


@require_GET
def openapi_json(request):
    """Public, static, tenant-agnostic API description."""
    response = JsonResponse(build_schema(), json_dumps_params={"indent": 2})
    response["Cache-Control"] = "public, max-age=300"
    return response

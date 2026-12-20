"""Friendly HTML and JSON error handlers so users never see raw Django debug/console pages."""

from django.http import JsonResponse
from django.shortcuts import render


def _wants_json(request) -> bool:
    accept = request.headers.get("Accept", "")
    content_type = request.headers.get("Content-Type", "")
    xrw = request.headers.get("X-Requested-With", "")
    path = request.path or ""
    api_suffixes = (
        "/upload-ocr/",
        "/apply-slots/",
        "/toggle-cell/",
        "/matrix/save/",
        "/preview/save/",
        "/apply-batch/",
    )
    return (
        "application/json" in accept
        or "application/json" in content_type
        or xrw == "XMLHttpRequest"
        or any(path.endswith(sfx) for sfx in api_suffixes)
    )


def _render_error(request, *, status_code: int, title: str, message: str):
    if _wants_json(request):
        return JsonResponse({"status": "error", "message": message}, status=status_code)
    return render(
        request,
        "errors/error.html",
        {"status_code": status_code, "title": title, "message": message},
        status=status_code,
    )


def bad_request(request, exception=None):
    return _render_error(
        request,
        status_code=400,
        title="Invalid Request",
        message="The request could not be processed. Please check your inputs and try again.",
    )


def permission_denied(request, exception=None):
    return _render_error(
        request,
        status_code=403,
        title="Access Denied",
        message="You do not have permission to access or modify this register.",
    )


def page_not_found(request, exception=None):
    return _render_error(
        request,
        status_code=404,
        title="Page Not Found",
        message="The requested register or page could not be found.",
    )


def server_error(request):
    return _render_error(
        request,
        status_code=500,
        title="Something Went Wrong",
        message="An unexpected error occurred while processing your request. Your saved data is safe—please try again.",
    )

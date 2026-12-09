"""
The PREVIEW recorder: while a script previews, nothing leaves the server.

Every outbound side-effect entry point the app has is wrapped ONCE per process
(``install()``). Each wrapper asks a ContextVar whether the current context is
previewing; if not it calls straight through, so the app — and a COMMIT run —
behave exactly as before, in every thread. The ContextVar (not a thread-local)
is what follows ``async_to_sync`` into its event-loop thread, which is where a
websocket fan-out actually runs.

The entry points, found in the code rather than guessed:

| What | Wrapped at |
|---|---|
| Email (Resend) | ``requests.Session.request`` → api.resend.com (``utils.emails.send_email``) |
| Push (FCM) | ``FCMService.send_to_user`` and ``firebase_admin.messaging.send*`` |
| Celery outside on_commit | ``utils.background_jobs._dispatch`` and ``celery Task.apply_async`` |
| Storage (R2) | ``R2Service`` upload / delete / copy / multipart / CORS, and botocore write calls |
| Payments (Razorpay) | ``RazorpayProvider._request`` |
| Google Places, Google sign-in, anything else over HTTP | ``requests.Session.request`` |
| Websocket fan-out | the channel layers' ``send`` / ``group_send`` |

The recorder's ``head_object`` reports objects PLANNED in this preview (an
upload or a copy) as present, so the app's own media validators still pass;
any other key is a real HEAD, which is a read and changes nothing.

The same module holds the other script-only rule: inside a script,
``transaction.commit / rollback / set_autocommit`` raise a clear error,
because the connector owns the transaction.
"""

import contextvars
import json
import logging
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

MAX_PER_KIND = 200

_current = contextvars.ContextVar("admin_mcp_recorder", default=None)
_in_script = contextvars.ContextVar("admin_mcp_in_script", default=False)
_install_lock = threading.Lock()
_installed = False


class ScriptTransactionError(RuntimeError):
    pass


TRANSACTION_MESSAGE = (
    "Scripts can't manage transactions: the connector runs the whole script in "
    "one transaction and commits it (commit=true) or rolls it back (preview)."
)


class Recorder:
    def __init__(self):
        self.effects = {}
        self.planned = {}
        self._count = 0

    def record(self, kind, **details):
        items = self.effects.setdefault(kind, [])
        if len(items) < MAX_PER_KIND:
            items.append(details)
        elif len(items) == MAX_PER_KIND:
            items.append({"note": f"more than {MAX_PER_KIND}; the rest were not listed"})

    def plan_object(self, key, *, size_bytes=None, content_type=""):
        self.planned[key] = {"size_bytes": size_bytes, "content_type": content_type or ""}

    def next_id(self, prefix="preview"):
        self._count += 1
        return f"{prefix}_{self._count}"

    def as_dict(self):
        return {kind: list(items) for kind, items in self.effects.items()}


def current():
    return _current.get()


@contextmanager
def previewing(recorder: Recorder):
    install()
    token = _current.set(recorder)
    try:
        yield recorder
    finally:
        _current.reset(token)


@contextmanager
def passthrough():
    """Lift the recorder for a block that must really run in a preview (a
    read the preview needs, like downloading an image to check it)."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def script_running():
    install()
    token = _in_script.set(True)
    try:
        yield
    finally:
        _in_script.reset(token)


# ---------------------------------------------------------------------------
# The wrappers
# ---------------------------------------------------------------------------


def _masked(addresses):
    from utils.emails import mask_email

    if isinstance(addresses, str):
        addresses = [addresses]
    return [mask_email(a) for a in (addresses or [])]


def _fake_response(url, body=None):
    import requests

    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(body if body is not None else {"id": "preview"}).encode()
    response.headers["Content-Type"] = "application/json"
    response.url = url
    response.encoding = "utf-8"
    return response


def _wrap_requests():
    import requests

    original = requests.Session.request

    def request(self, method, url, *args, **kwargs):
        rec = current()
        if rec is None:
            return original(self, method, url, *args, **kwargs)
        parts = urlsplit(str(url))
        host = (parts.hostname or "").lower()
        if host.endswith("resend.com"):
            payload = kwargs.get("json") or {}
            rec.record("emails", to=_masked(payload.get("to")), subject=payload.get("subject", ""))
            return _fake_response(url, {"id": rec.next_id("email")})
        if host.endswith("razorpay.com"):
            rec.record("payments", method=str(method).upper(), path=parts.path)
        elif host in ("places.googleapis.com", "maps.googleapis.com"):
            rec.record("places", method=str(method).upper(), path=parts.path)
        elif host == "fcm.googleapis.com":
            rec.record("push", method=str(method).upper(), path=parts.path)
        else:
            rec.record("http", method=str(method).upper(), url=f"{parts.scheme}://{host}{parts.path}")
        return _fake_response(url, {})

    request.__wrapped__ = original
    requests.Session.request = request


def _wrap_fcm():
    import firebase_admin.messaging as messaging

    from apps.notifications.services.fcm_service import FCMService

    original_send_to_user = FCMService.__dict__["send_to_user"].__func__

    def send_to_user(user, data):
        rec = current()
        if rec is None:
            return original_send_to_user(user, data)
        data = data or {}
        rec.record(
            "push",
            user=str(getattr(user, "pk", user)),
            type=str(data.get("type") or data.get("notification_type") or ""),
            title=str(data.get("title") or "")[:120],
        )
        return None

    FCMService.send_to_user = staticmethod(send_to_user)

    for name in ("send", "send_each", "send_each_for_multicast"):
        original = getattr(messaging, name, None)
        if original is None:
            continue

        def make(fn, label):
            def wrapper(*args, **kwargs):
                rec = current()
                if rec is None:
                    return fn(*args, **kwargs)
                rec.record("push", via=f"firebase_admin.messaging.{label}")
                return None

            wrapper.__wrapped__ = fn
            return wrapper

        setattr(messaging, name, make(original, name))


def _task_name(task):
    return getattr(task, "name", None) or getattr(task, "__name__", repr(task))


def _short(value, limit=300):
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _wrap_celery():
    from celery.app.task import Task

    import utils.background_jobs as background_jobs

    original_dispatch = background_jobs._dispatch

    def _dispatch(task, args=(), kwargs=None, *a, **kw):
        rec = current()
        if rec is None:
            return original_dispatch(task, args, kwargs, *a, **kw)
        rec.record("tasks", task=_task_name(task), args=_short(args), kwargs=_short(kwargs or {}))
        return None

    _dispatch.__wrapped__ = original_dispatch
    background_jobs._dispatch = _dispatch

    original_apply_async = Task.apply_async

    def apply_async(self, args=None, kwargs=None, *a, **kw):
        rec = current()
        if rec is None:
            return original_apply_async(self, args, kwargs, *a, **kw)
        rec.record("tasks", task=_task_name(self), args=_short(args), kwargs=_short(kwargs or {}))
        return None

    apply_async.__wrapped__ = original_apply_async
    Task.apply_async = apply_async


STORAGE_WRITE_OPERATIONS = frozenset({
    "PutObject", "DeleteObject", "DeleteObjects", "CopyObject",
    "CreateMultipartUpload", "UploadPart", "UploadPartCopy",
    "CompleteMultipartUpload", "AbortMultipartUpload", "PutBucketCors",
    "PutBucketLifecycleConfiguration", "DeleteBucketCors",
})


def _wrap_storage():
    from botocore.client import BaseClient

    from services.storage.r2 import R2Service

    def plain(method_name, describe):
        original = getattr(R2Service, method_name, None)
        if original is None:
            return

        def wrapper(self, *args, **kwargs):
            rec = current()
            if rec is None:
                return original(self, *args, **kwargs)
            return describe(rec, *args, **kwargs)

        wrapper.__wrapped__ = original
        setattr(R2Service, method_name, wrapper)

    def upload_file(rec, path, key, content_type="", cache_control="", **_):
        import os

        size = os.path.getsize(path) if path and os.path.exists(path) else None
        rec.plan_object(key, size_bytes=size, content_type=content_type)
        rec.record("storage", op="upload", key=key, content_type=content_type, size_bytes=size)

    def delete_file(rec, key, **_):
        if key:
            rec.record("storage", op="delete", key=key)

    def delete_folder_data(rec, folder_path, **_):
        if folder_path:
            rec.record("storage", op="delete_folder", prefix=folder_path)

    def copy_object(rec, src_key, dst_key, **_):
        source = rec.planned.get(src_key)
        if source is None:
            with passthrough():
                source = R2Service().head_object(src_key) or {}
        rec.plan_object(dst_key, size_bytes=source.get("size_bytes"), content_type=source.get("content_type", ""))
        rec.record("storage", op="copy", src=src_key, dst=dst_key)

    def create_multipart_upload(rec, key, content_type="", **_):
        rec.record("storage", op="multipart_create", key=key)
        return rec.next_id("upload")

    def complete_multipart_upload(rec, key, upload_id="", parts=None, **_):
        rec.plan_object(key)
        rec.record("storage", op="multipart_complete", key=key)

    def abort_multipart_upload(rec, key, upload_id="", **_):
        rec.record("storage", op="multipart_abort", key=key)

    def put_bucket_cors(rec, rules=None, **_):
        rec.record("storage", op="put_bucket_cors")

    plain("upload_file", upload_file)
    plain("delete_file", delete_file)
    plain("delete_folder_data", delete_folder_data)
    plain("copy_object", copy_object)
    plain("create_multipart_upload", create_multipart_upload)
    plain("complete_multipart_upload", complete_multipart_upload)
    plain("abort_multipart_upload", abort_multipart_upload)
    plain("put_bucket_cors", put_bucket_cors)

    original_head = R2Service.head_object

    def head_object(self, key, *args, **kwargs):
        rec = current()
        if rec is not None and key in rec.planned:
            return dict(rec.planned[key])
        return original_head(self, key, *args, **kwargs)

    head_object.__wrapped__ = original_head
    R2Service.head_object = head_object

    # The catch-all under R2Service: any write call made straight on a boto3
    # client in this context.
    original_api_call = BaseClient._make_api_call

    def _make_api_call(self, operation_name, api_params):
        rec = current()
        if rec is None or operation_name not in STORAGE_WRITE_OPERATIONS:
            return original_api_call(self, operation_name, api_params)
        rec.record("storage", op=operation_name, key=str(api_params.get("Key", "")))
        return {}

    _make_api_call.__wrapped__ = original_api_call
    BaseClient._make_api_call = _make_api_call


def _wrap_payments():
    from apps.billing.payments.razorpay import RazorpayProvider

    original = RazorpayProvider._request

    def _request(self, method, path, *args, **kwargs):
        rec = current()
        if rec is None:
            return original(self, method, path, *args, **kwargs)
        rec.record("payments", provider="razorpay", method=str(method).upper(), path=str(path))
        return {"id": rec.next_id("rzp"), "status": "created", "entity": "preview", "items": []}

    _request.__wrapped__ = original
    RazorpayProvider._request = _request


def _wrap_realtime():
    from channels.layers import InMemoryChannelLayer

    classes = [InMemoryChannelLayer]
    try:
        from channels_redis.core import RedisChannelLayer

        classes.append(RedisChannelLayer)
    except ImportError:  # pragma: no cover
        pass

    for cls in classes:
        for name in ("send", "group_send"):
            original = cls.__dict__.get(name)
            if original is None:
                continue

            def make(fn, label):
                async def wrapper(self, target, message, *args, **kwargs):
                    rec = current()
                    if rec is None:
                        return await fn(self, target, message, *args, **kwargs)
                    kind = message.get("type") if isinstance(message, dict) else ""
                    rec.record("realtime", op=label, target=str(target), type=str(kind or ""))
                    return None

                wrapper.__wrapped__ = fn
                return wrapper

            setattr(cls, name, make(original, name))


def _wrap_transactions():
    from django.db import transaction
    from django.db.backends.base.base import BaseDatabaseWrapper

    def guard(fn):
        def wrapper(*args, **kwargs):
            if _in_script.get():
                raise ScriptTransactionError(TRANSACTION_MESSAGE)
            return fn(*args, **kwargs)

        wrapper.__wrapped__ = fn
        return wrapper

    for name in ("commit", "rollback", "set_autocommit"):
        setattr(transaction, name, guard(getattr(transaction, name)))
    # Not BaseDatabaseWrapper.set_autocommit: connect() calls it, and a
    # connection opened while a script runs must still open. Django itself
    # refuses connection.set_autocommit inside an atomic block.
    for name in ("commit", "rollback"):
        setattr(BaseDatabaseWrapper, name, guard(getattr(BaseDatabaseWrapper, name)))


def install():
    """Wrap every entry point, once per process. Safe to call often."""
    global _installed
    if _installed:
        return
    with _install_lock:
        if _installed:
            return
        for step in (
            _wrap_requests, _wrap_fcm, _wrap_celery, _wrap_storage,
            _wrap_payments, _wrap_realtime, _wrap_transactions,
        ):
            try:
                step()
            except Exception:
                # A missing optional piece (firebase not configured, say) must
                # not take the connector down; the requests-level catch-all
                # still stands behind most of them.
                logger.exception("admin_mcp | recorder could not wrap %s", step.__name__)
        _installed = True

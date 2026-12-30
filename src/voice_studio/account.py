"""HTTPS accounts, OS-protected sessions, and server-signed offline leases."""
from __future__ import annotations

import base64
import ctypes
import json
import os
import platform
import secrets
import hashlib
import math
import threading
import time
from email.utils import parsedate_to_datetime
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from .domain import app_root, atomic_json, load_entitlements, machine_id, user_root


class ServiceClock:
    """A short-lived clock sampled only by the certificate-verified HTTPS client.

    HTTP Date is transport authenticated; JSON challenges never set this clock.
    The monotonic anchor survives user clock changes without extending any lease.
    No system time, persisted offset, or TLS verification setting is modified.
    """
    def __init__(self):
        self._anchor = None
        self._lock = threading.Lock()

    def observe_https_date(self, value, started, received):
        if (not isinstance(value, str) or not 20 <= len(value) <= 64
                or not value.endswith(' GMT')
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in (started, received))
                or not 0 <= received - started <= 5):
            raise ValueError('无法校验服务器时间，请检查网络与 Windows 日期和时间后重试')
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
                raise ValueError('timezone')
            epoch = parsed.timestamp()
            if not math.isfinite(epoch) or epoch <= 0:
                raise ValueError('epoch')
        except (ValueError, TypeError, OverflowError):
            raise ValueError('服务器时间格式无效，请重新连接') from None
        # Date has one-second precision. Use the request midpoint rather than
        # the user's wall clock; the existing ±5s receipt bound is unchanged.
        estimate = epoch + 0.5 + (received - started) / 2
        with self._lock:
            if self._anchor is not None:
                old_epoch, old_received = self._anchor
                if received < old_received:
                    return
                # Concurrent replies must never move this in-memory clock back.
                estimate = max(estimate, old_epoch + received - old_received)
            self._anchor = (estimate, received)

    def now(self):
        with self._lock:
            anchor = self._anchor
        if anchor is None:
            return time.time()
        elapsed = time.monotonic() - anchor[1]
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError('服务器时间校验状态已变化，请重新连接')
        return anchor[0] + elapsed


def account_time(account):
    """Use this account's verified transport clock, with source-test compatibility."""
    method = getattr(account, 'server_time', None)
    return method() if callable(method) else time.time()


def service_url():
    value = json.loads((app_root() / "data/service.json").read_text(encoding="utf-8"))["url"].rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}):
        raise ValueError("远程服务需要 HTTPS")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("远程服务地址无效")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def protect(value: bytes, decrypt=False):
    if os.name != "nt":
        raise RuntimeError("会话加密需要 Windows")
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]
    source = ctypes.create_string_buffer(value)
    incoming = Blob(len(value), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte)))
    outgoing = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        fn = library.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        arguments = (ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing))
    else:
        fn = library.CryptProtectData
        fn.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        arguments = (ctypes.byref(incoming), "Voice Studio Session", None, None, None, 1, ctypes.byref(outgoing))
    fn.restype = wintypes.BOOL
    if not fn(*arguments):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(outgoing.data, outgoing.length)
    finally:
        kernel.LocalFree(outgoing.data)


class AccountClient:
    def __init__(self, root=None, url=None):
        self.root = root or user_root()
        self.url = url or service_url()
        self.path = self.root / "account-session.bin"

    def saved(self):
        try:
            value = json.loads(protect(self.path.read_bytes(), True))
            if value.get("url") == self.url and isinstance(value.get("token"), str) and isinstance(value.get("user"), dict):
                return value
        except (OSError, ValueError, RuntimeError):
            pass
        return None

    def save(self, state):
        self.root.mkdir(parents=True, exist_ok=True)
        encoded = protect(json.dumps(state).encode())
        temp = self.path.with_suffix(".tmp")
        temp.write_bytes(encoded)
        os.replace(temp, self.path)

    def request(self, path, data=None, token=None, method=None):
        raw = json.dumps(data).encode() if data is not None else None
        headers = {"Content-Type": "application/json", "X-Voice-Client": "desktop"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.url + "/api" + path, raw, headers, method=method)
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
                return json.loads(response.read(2 * 1024 * 1024))
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read()).get("detail", "远程服务请求失败")
            except ValueError:
                message = "远程服务请求失败"
            if error.code == 401 and token:
                self.clear()
            raise RuntimeError(message if isinstance(message, str) else "远程服务请求失败") from None
        except (urllib.error.URLError, TimeoutError):
            raise RuntimeError("暂时无法连接模型服务；本地模型仍可使用") from None

    def login(self, email, password, register=False):
        data = self.request("/auth/register" if register else "/auth/login", {"email": email, "password": password})
        self.save({"url": self.url, "token": data["access_token"], "user": data["user"]})
        result = self.renew()
        result["recovery_code"] = data.get("recovery_code")
        return result

    def renew(self):
        state = self.saved()
        if not state:
            raise RuntimeError("云端功能未启用")
        result = self.request("/desktop/lease", {"device_id": machine_id(), "name": platform.node()[:60] or "Windows 电脑"}, state["token"])
        # Validate with the public key bundled by the publisher, never a key supplied by this HTTP response.
        envelope = result["license"]
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        key_path = app_root() / "data/license-public-key.txt"
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_path.read_text().strip(), validate=True))
        key.verify(base64.b64decode(envelope["signature"], validate=True), base64.b64decode(envelope["payload"], validate=True))
        self.root.mkdir(parents=True, exist_ok=True)
        pending = self.root / "license.pending.json"
        atomic_json(pending, envelope)
        if not load_entitlements(pending, key_path).valid:
            pending.unlink(missing_ok=True)
            raise RuntimeError("服务端校验未通过")
        os.replace(pending, self.root / "license.json")
        state["user"] = result["user"]
        self.save(state)
        return result

    def clear(self):
        self.path.unlink(missing_ok=True)
        (self.root / "license.json").unlink(missing_ok=True)

    def logout(self):
        state = self.saved()
        self.clear()
        if state:
            try:
                self.request("/auth/logout", {}, state["token"])
            except RuntimeError:
                return {"offline": True}
        return {"ok": True}

    def qq_start(self):
        verifier=secrets.token_urlsafe(48)
        result=self.request('/auth/qq/desktop/start',{'challenge':hashlib.sha256(verifier.encode()).hexdigest()})
        result['verifier']=verifier
        return result

    def qq_poll(self,flow):
        result=self.request('/auth/qq/desktop/poll',{'request_id':flow['request_id'],'verifier':flow['verifier']})
        if result.get('status')=='complete':
            self.save({'url':self.url,'token':result['access_token'],'user':result['user']})
            return self.renew()
        return result

    def recent_orders(self):
        state=self.saved()
        if not state: raise RuntimeError('云端功能未启用')
        return self.request('/orders',token=state['token'])

    def browser_ticket(self,plan):
        state=self.saved()
        if not state:raise RuntimeError('云端功能未启用')
        return self.request('/auth/desktop/browser-ticket',{'plan':plan},state['token'])

"""Verified TLS control plane, device proofs and WSS streaming client.

No model, service credential, or private inference endpoint belongs here.
"""
from __future__ import annotations
import base64
import hashlib
import json
import math
import os
import platform
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from .account import AccountClient, NoRedirect, ServiceClock, account_time
from .domain import app_root, user_root
from .device_keys import WindowsDeviceKey
from .audio_wire import encode_frame, decode_frame, MAX_FRAME_BYTES
from .cloud_release import ReleaseApproval

PREFIX = '/api/security/v2'


class CloudNetworkError(RuntimeError):
    """Transient transport failure; certificate and authorization failures differ."""


def cloud_origin():
    path = user_root() / 'cloud-test-config.json'
    if os.environ.get('VOICE_STUDIO_CLOUD_TESTING') == '1' and path.is_file():
        origin = json.loads(path.read_text(encoding='utf-8'))['origin']
    else:
        origin = json.loads((app_root() / 'data/service.json').read_text(encoding='utf-8'))['url']
    origin = origin.rstrip('/')
    parsed = urlparse(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError('云端服务必须使用完整 HTTPS 地址')
    return origin


def verified_tls_context():
    cafile = None
    if os.environ.get('VOICE_STUDIO_CLOUD_TESTING') == '1':
        config = json.loads((user_root() / 'cloud-test-config.json').read_text(encoding='utf-8'))
        if urlparse(config['origin']).hostname not in {'127.0.0.1', 'localhost', '::1'}:
            raise ValueError('测试证书只能用于明确配置的本机隔离服务')
        cafile = config.get('ca_file')
        if not cafile:
            raise ValueError('本机测试也需要可信 CA 和正确的服务器证书')
    context = ssl.create_default_context(cafile=cafile)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


class CloudAccountClient(AccountClient):
    def __init__(self, root=None, url=None):
        super().__init__(root, url or cloud_origin())
        self._service_clock = ServiceClock()
        parsed = urlparse(self.url)
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise ValueError('云远程服务需要 HTTPS origin')

    def server_time(self):
        return self._service_clock.now()

    def request(self, path, data=None, token=None, method=None):
        if not isinstance(path, str) or not path.startswith('/') or path.startswith('//') or '?' in path or '#' in path:
            raise ValueError('无效的云账号请求路径')
        raw = json.dumps(data, allow_nan=False).encode() if data is not None else None
        headers = {'Content-Type': 'application/json', 'X-Voice-Client': 'desktop'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        request = urllib.request.Request(self.url + '/api' + path, raw, headers, method=method)
        try:
            opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=verified_tls_context()))
            started = time.monotonic()
            with opener.open(request, timeout=5) as response:
                body = response.read(2 * 1024 * 1024 + 1)
                if len(body) > 2 * 1024 * 1024:
                    raise ValueError('云端响应过大')
                result = json.loads(body)
                # Only a successful response over the unchanged verified TLS
                # transport can supply time. Challenge payloads cannot do so.
                if response.geturl() != request.full_url:
                    raise ValueError('云端响应地址不匹配')
                self._service_clock.observe_https_date(response.headers.get('Date'), started, time.monotonic())
                return result
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read(8192)).get('detail', '云端请求被拒绝')
            except (ValueError, AttributeError):
                message = '云端请求被拒绝'
            if error.code == 401 and token:
                self.clear()
            raise RuntimeError(message if isinstance(message, str) else '云端请求被拒绝') from None
        except ssl.SSLError:
            raise RuntimeError('无法建立可信的云端连接，请检查网络或测试服务') from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, ssl.SSLError):
                raise RuntimeError('云端证书验证失败，已停止连接') from None
            raise CloudNetworkError('云端网络暂时中断') from None
        except (TimeoutError, ConnectionError):
            raise CloudNetworkError('云端网络暂时中断') from None

    def renew(self):
        state = self.saved()
        if not state:
            raise RuntimeError('云端体验功能未启用')
        profile = self.request('/account', token=state['token'])
        state['user'] = profile
        self.save(state)
        return {'user': profile}


def sign_challenge(key, challenge, *, origin, purpose, path, user_id, model_id=None, session_id=None, credential_hash=None, now=None):
    """Do not turn the device key into an arbitrary remote signing oracle."""
    if challenge.get('algorithm') != 'ES256-DER':
        raise ValueError('不支持的设备签名算法')
    raw = base64.b64decode(challenge['signing_payload'], validate=True)
    if not 1 <= len(raw) <= 8192:
        raise ValueError('设备挑战过大')
    payload = json.loads(raw)
    expected = dict(schema=1, protocol='voxmod-security-v2', domain=urlparse(origin).netloc,
                    purpose=purpose, audience='voice-stream', method='POST', path=path,
                    challenge_id=challenge['challenge_id'], user_id=user_id,
                    device_id=key.device_id, model_id=model_id, session_id=session_id,
                    credential_hash=credential_hash)
    if any(payload.get(field) != value for field, value in expected.items()):
        raise ValueError('设备挑战的用途或身份不匹配')
    expires = payload.get('expires_at')
    now = time.time() if now is None else now
    if (type(expires) not in (int, float) or not math.isfinite(expires)
            or type(now) not in (int, float) or not math.isfinite(now)
            or not now < expires <= now + 65):
        raise ValueError('设备挑战已过期或时间无效')
    if not isinstance(payload.get('nonce'), str) or len(payload['nonce']) < 20:
        raise ValueError('设备挑战随机数无效')
    return {'challenge_id': challenge['challenge_id'], 'signature': key.sign(raw)}


class CloudConnection:
    def __init__(self, account=None, key=None):
        self.account = account or CloudAccountClient()
        self.key = key or WindowsDeviceKey(self.account.root)
        self.owns_key = key is None
        self.ws = None
        self.session = None
        self.sequence = 0
        self.cancel = threading.Event()
        self.refresh_thread = None
        self.refresh_error = None
        self.last_telemetry = {}
        self.release_approval = ReleaseApproval(self.account, self.key, self._post)

    def _post(self, suffix, body):
        state = self.account.saved()
        if not state:
            raise RuntimeError('云端体验功能未启用')
        return self.account.request('/security/v2' + suffix, body, state['token'])

    def _proof(self, challenge, purpose, path, *, model_id=None, session_id=None):
        state = self.account.saved()
        return sign_challenge(self.key, challenge, origin=self.account.url, purpose=purpose,
            path=path, user_id=state['user']['id'], model_id=model_id, session_id=session_id,
            now=account_time(self.account),
            credential_hash=(hashlib.sha256(self.session['stream_token'].encode()).hexdigest()
                             if purpose in {'stream.connect', 'stream.refresh'} else None))

    def open(self, model_id, parameters=None):
        from websockets.sync.client import connect
        self.release_approval.check_installation()
        registration = self._post('/devices/challenge', dict(public_key=self.key.public_key,
            name=(platform.node() or 'Windows 电脑')[:60], key_storage=self.key.storage))
        self._post('/devices/register', self._proof(registration, 'device.register', PREFIX + '/devices/register'))
        self.release_approval.ensure(force=True)
        challenge = self._post('/sessions/challenge', dict(device_id=self.key.device_id, model_id=model_id))
        self.session = self._post('/sessions', self._proof(challenge, 'stream.create', PREFIX + '/sessions', model_id=model_id))
        sid = self.session['session_id']
        try:
            if self.cancel.is_set():
                raise RuntimeError('云端连接已取消')
            self.ws = connect('wss' + self.account.url[5:] + PREFIX + '/audio', ssl=verified_tls_context(),
                legacy=True, proxy=None, compression=None, max_size=MAX_FRAME_BYTES, max_queue=2,
                open_timeout=5, close_timeout=.5, ping_interval=15, ping_timeout=10)
            self.ws.send(json.dumps({'op': 'start', 'protocol': 2, 'stream_token': self.session['stream_token'],
                                      'parameters': parameters or {}}))
            challenge = json.loads(self.ws.recv(timeout=5))
            if challenge.get('op') != 'challenge':
                raise RuntimeError('云端音频会话未建立')
            proof = self._proof(challenge, 'stream.connect', PREFIX + '/audio', model_id=model_id, session_id=sid)
            self.ws.send(json.dumps(dict(op='proof', **proof)))
            ready = json.loads(self.ws.recv(timeout=120))
            if ready.get('op') != 'ready' or ready.get('sample_rate') != 48000 or ready.get('codec') != 'f32le':
                raise RuntimeError(ready.get('detail', '云端音频初始化失败'))
            frames = ready.get('block_frames')
            if type(frames) is not int or not 5760 <= frames <= 24000 or frames % 480:
                raise ValueError('云端音频块无效')
            self.frames = frames
            self.features = frozenset(ready.get('features', []))
            self.refresh_thread = threading.Thread(target=self._refresh, daemon=True)
            self.refresh_thread.start()
            return ready
        except Exception:
            self.close()
            raise

    def _refresh(self):
        while self.session and not self.cancel.wait(max(1,
                min(self.session['expires_at'], self.release_approval.expires_at()) - account_time(self.account) - 30)):
            try:
                self.release_approval.ensure()
                if self.session['expires_at'] > account_time(self.account) + 35:
                    continue
                sid = self.session['session_id']
                challenge = self._post(f'/sessions/{sid}/refresh/challenge', {})
                self.session = self._post(f'/sessions/{sid}/refresh', self._proof(challenge,
                    'stream.refresh', PREFIX + f'/sessions/{sid}/refresh',
                    session_id=sid, model_id=self.session['model_id']))
            except Exception:
                self.refresh_error = '云端会话续期失败，已停止音频会话'
                self.cancel.set()
                if self.ws:
                    self.ws.close()
                return

    def process(self, pcm):
        if self.refresh_error:
            raise RuntimeError(self.refresh_error)
        if self.cancel.is_set() or not self.ws:
            raise RuntimeError('云端音频会话已停止')
        self.ws.send(encode_frame(self.sequence, pcm))
        for _ in range(4):
            message = self.ws.recv(timeout=3)
            if isinstance(message, bytes):
                result = decode_frame(message, expected_samples=self.frames, expected_sequence=self.sequence)
                self.sequence += 1
                return result
            control = json.loads(message)
            if control.get('op') == 'telemetry':
                self.last_telemetry = control
            else:
                raise RuntimeError(control.get('detail', '云端音频请求被拒绝'))
        raise RuntimeError('云端音频响应异常')

    def update_parameters(self, parameters):
        if not self.ws or self.cancel.is_set():
            raise RuntimeError('云端音频会话尚未启动')
        self.ws.send(json.dumps({'op': 'parameters', 'parameters': parameters}, allow_nan=False))
        for _ in range(4):
            control = json.loads(self.ws.recv(timeout=3))
            if control.get('op') == 'parameters_applied':
                return
            if control.get('op') == 'telemetry':
                self.last_telemetry = control
            else:
                raise RuntimeError(control.get('detail', '调音请求被拒绝'))
        raise RuntimeError('云端调音响应异常')

    def close(self):
        self.cancel.set()
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        if self.refresh_thread and self.refresh_thread is not threading.current_thread():
            self.refresh_thread.join(timeout=.2)
        if self.session:
            try:
                self._post('/sessions/' + self.session['session_id'] + '/close', {})
            except Exception:
                pass
            self.session = None
        if self.owns_key:
            self.key.close()

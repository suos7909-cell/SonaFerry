"""Device-bound release approvals. Only permissions are downloaded, never code.

The native publisher manifest authenticates the local receipt verification key.
Neither a manifest digest claim nor a device signature is remote binary attestation.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
from urllib.parse import urlparse

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .domain import app_root
from .account import account_time
from .release_integrity import ReleaseIntegrityError, check_current_release

APPROVE_PATH = '/api/security/v2/releases/approve'


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('ascii')


def parent_identity(account):
    state = account.saved()
    if not state or not isinstance(state.get('token'), str) or not state['token']:
        raise ReleaseIntegrityError('云端发布校验未启用')
    return state['user']['id'], hashlib.sha256(state['token'].encode()).hexdigest()


def sign_release_challenge(key, challenge, *, origin, user_id, parent_hash, release, now=None):
    """Constrain the CNG key to this exact account, release and approval endpoint."""
    now = time.time() if now is None else now
    try:
        if challenge['algorithm'] != 'ES256-DER':
            raise ValueError('algorithm')
        raw = base64.b64decode(challenge['signing_payload'], validate=True)
        if not 1 <= len(raw) <= 8192:
            raise ValueError('length')
        payload = json.loads(raw)
        expected = dict(schema=1, protocol='voxmod-security-v2', domain=urlparse(origin).netloc,
            purpose='release.approve', audience='voice-release-approval', method='POST',
            path=APPROVE_PATH, challenge_id=challenge['challenge_id'], user_id=user_id,
            device_id=key.device_id, parent_hash=parent_hash, credential_hash=parent_hash,
            release_id=release.release_id, manifest_digest=release.manifest_digest)
        if any(payload.get(field) != value for field, value in expected.items()):
            raise ValueError('context')
        expires = payload.get('expires_at')
        if type(expires) not in (int, float) or not now < expires <= now + 65:
            raise ValueError('expiry')
        nonce = payload.get('nonce')
        if not isinstance(nonce, str) or not 20 <= len(nonce) <= 128:
            raise ValueError('nonce')
    except (KeyError, TypeError, ValueError):
        raise ReleaseIntegrityError('客户端发布挑战的用途、身份或有效期校验失败') from None
    return {'challenge_id': challenge['challenge_id'], 'signature': key.sign(raw)}


def verify_approval(response, *, public_key, origin, user_id, device_id, parent_hash, release, now=None):
    """Verify server permission with the key covered by the publisher manifest."""
    now = time.time() if now is None else now
    try:
        envelope = response['approval']
        if envelope['algorithm'] != 'Ed25519' or envelope['key_id'] != 'release-approval-v1':
            raise ValueError('algorithm')
        payload = envelope['payload']
        signature = base64.b64decode(envelope['signature'], validate=True)
        if len(signature) != 64:
            raise ValueError('signature length')
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, canonical(payload))
        expected = dict(schema='voxmod-security-v2-release-approval-1', protocol='voxmod-security-v2',
            domain=urlparse(origin).netloc, purpose='release.approved', audience='voice-stream',
            user_id=user_id, device_id=device_id, parent_hash=parent_hash, credential_hash=parent_hash,
            release_id=release.release_id, manifest_digest=release.manifest_digest)
        if any(payload.get(field) != value for field, value in expected.items()):
            raise ValueError('context')
        for field in ('approval_id', 'release_id', 'manifest_digest', 'expires_at'):
            if response[field] != payload[field]:
                raise ValueError('envelope context')
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,96}', payload['approval_id']):
            raise ValueError('id')
        issued, expires = payload['issued_at'], payload['expires_at']
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in (issued, expires)):
            raise ValueError('time type')
        if not now - 65 <= issued <= now + 30 or not max(now, issued) < expires <= issued + 300:
            raise ValueError('time')
        if not isinstance(payload.get('nonce'), str) or not 20 <= len(payload['nonce']) <= 128:
            raise ValueError('nonce')
        return dict(payload)
    except Exception as error:
        # Cryptography's InvalidSignature deliberately has an empty message.
        raise ReleaseIntegrityError('服务器发布校验失败') from error


class ReleaseApproval:
    def __init__(self, account, key, post):
        self.account, self.key, self.post = account, key, post
        self.release = None
        self.receipt = None
        self.initialized = False

    def check_installation(self):
        current = check_current_release(expected_domain=urlparse(self.account.url).netloc)
        if self.initialized and current != self.release:
            raise ReleaseIntegrityError('客户端文件或发布版本已变化，请重新启动软件')
        self.release = current
        self.initialized = True
        return current

    def ensure(self, *, force=False):
        if not self.initialized:
            self.check_installation()
        if self.release is None:
            # Only explicit, unpackaged development source can reach this branch.
            # Production gateways still require a publisher-approved release.
            return
        if not force and self.receipt and self.receipt['expires_at'] > account_time(self.account) + 35:
            return
        self.check_installation()
        uid, parent = parent_identity(self.account)
        challenge = self.post('/releases/challenge', dict(device_id=self.key.device_id,
            release_id=self.release.release_id, manifest_digest=self.release.manifest_digest))
        proof = sign_release_challenge(self.key, challenge, origin=self.account.url, user_id=uid,
            parent_hash=parent, release=self.release, now=account_time(self.account))
        response = self.post('/releases/approve', proof)
        if parent_identity(self.account) != (uid, parent):
            raise ReleaseIntegrityError('会话状态已变化，请重新验证')
        key_path = app_root() / 'data/license-public-key.txt'
        encoded = key_path.read_bytes()
        if len(encoded) > 128:
            raise ReleaseIntegrityError('服务器校验公钥无效')
        public = base64.b64decode(encoded.strip(), validate=True)
        receipt = verify_approval(response, public_key=public, origin=self.account.url, user_id=uid,
            device_id=self.key.device_id, parent_hash=parent, release=self.release, now=account_time(self.account))
        if self.receipt and self.receipt['approval_id'] != receipt['approval_id']:
            raise ReleaseIntegrityError('服务器发布信息已变化，请重新建立音频会话')
        self.receipt = receipt

    def expires_at(self):
        return self.receipt['expires_at'] if self.receipt else float('inf')

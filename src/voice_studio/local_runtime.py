"""Authenticated native core delivery and short leases for LOCAL inference.

No downloaded Python is executed. A signed, fixed-ABI native package is staged
only after account/device/release verification. Native code is still analyzable
on an owner-controlled PC; this module never claims otherwise.
"""
from __future__ import annotations
import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import re
import threading
import time
import urllib.request
from urllib.parse import urlparse
import zipfile

from .account import NoRedirect, protect, account_time
from .domain import app_root, user_root
from .cloud_security import CloudAccountClient, CloudNetworkError, sign_challenge, verified_tls_context, PREFIX as AUTH_PREFIX
from .cloud_release import ReleaseApproval, parent_identity
from .device_keys import WindowsDeviceKey
from .release_integrity import verify_release, canonical_manifest

PREFIX='/api/local/v1'
ACTIVE_GUARD=None


def install_root():
    import sys
    if getattr(sys,'frozen',False):return Path(sys.executable).resolve().parent
    return Path(os.environ.get('VOICE_STUDIO_LOCAL_INSTALL_ROOT',app_root())).resolve()


class LocalReleaseApproval(ReleaseApproval):
    def check_installation(self):
        current=verify_release(install_root(),expected_domain=urlparse(self.account.url).netloc,now=account_time(self.account))
        if self.initialized and self.release!=current:
            raise RuntimeError('客户端文件或发布版本已变化，请重新启动')
        self.release=current;self.initialized=True
        return current


def verify_core(envelope,keys,now=None):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    now=time.time() if now is None else now
    if not isinstance(envelope,dict) or set(envelope)!={'payload','key_id','algorithm','signature'}:
        raise ValueError('核心组件签名格式无效')
    if envelope['algorithm']!='Ed25519' or envelope['key_id'] not in keys:
        raise ValueError('核心组件签名者不受信任')
    p=envelope['payload']
    Ed25519PublicKey.from_public_bytes(keys[envelope['key_id']]).verify(
        base64.b64decode(envelope['signature'],validate=True),canonical_manifest(p))
    if (p.get('schema')!='voxmod-local-core-v1' or p.get('abi')!='cp312-win_amd64'
            or type(p.get('not_before')) is not int or type(p.get('expires_at')) is not int
            or not p['not_before']<=now<p['expires_at']
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}',p.get('core_id',''))
            or not re.fullmatch('[a-f0-9]{64}',p.get('archive_sha256',''))
            or type(p.get('archive_size')) is not int or not 0<p['archive_size']<=128*1024*1024
            or not isinstance(p.get('files'),list) or not 1<=len(p['files'])<=256):
        raise ValueError('核心组件版本、平台或有效期无效')
    seen=set();total=0
    for row in p['files']:
        if not isinstance(row,dict) or set(row)!={'path','size','sha256'}:raise ValueError('核心文件清单无效')
        name=row['path'];parts=PurePosixPath(name).parts
        if (not isinstance(name,str) or not parts or any(part in {'.','..'} for part in parts)
                or name!=str(PurePosixPath(name)) or name.startswith('/') or '\\' in name or ':' in name
                or name.casefold() in seen or len(name)>180
                or PurePosixPath(name).suffix.lower() not in {'.pyd','.json','.txt'}
                or type(row['size']) is not int or not 0<row['size']<=64*1024*1024
                or not re.fullmatch('[a-f0-9]{64}',row.get('sha256',''))):
            raise ValueError('核心文件路径或哈希无效')
        seen.add(name.casefold());total+=row['size']
    if total>128*1024*1024:raise ValueError('核心文件清单过大')
    return p


def extract_core(data,manifest,destination):
    destination=Path(destination)
    if len(data)!=manifest['archive_size'] or hashlib.sha256(data).hexdigest()!=manifest['archive_sha256']:
        raise ValueError('核心组件下载校验失败')
    expected={row['path']:row for row in manifest['files']}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos=archive.infolist()
        if len(infos)!=len(expected) or len({i.filename for i in infos})!=len(infos) or {i.filename for i in infos}!=set(expected):
            raise ValueError('核心组件内容与签名清单不符')
        checked=[]
        for info in infos:
            row=expected[info.filename]
            mode=info.external_attr>>16
            if info.is_dir() or (mode&0o170000)==0o120000 or info.flag_bits&1 or info.file_size!=row['size']:
                raise ValueError('核心组件文件类型无效')
            with archive.open(info) as stream:content=stream.read(row['size']+1)
            if len(content)!=row['size'] or hashlib.sha256(content).hexdigest()!=row['sha256']:
                raise ValueError('核心组件文件哈希无效')
            checked.append((row,content))
        destination.mkdir(parents=True,exist_ok=True)
        for row,content in checked:
            target=destination/row['path']
            for parent in (destination,*target.parents):
                if parent==destination.parent:break
                if parent.is_symlink() or (hasattr(parent,'is_junction') and parent.is_junction()):
                    raise ValueError('核心缓存不能包含重解析路径')
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists():
                if target.is_symlink() or not target.is_file() or target.stat().st_nlink!=1:
                    raise ValueError('核心缓存文件类型无效')
                if hashlib.sha256(target.read_bytes()).hexdigest()!=row['sha256']:
                    raise ValueError('核心缓存已被修改，请重新下载')
            else:
                with target.open('xb') as stream:stream.write(content)
    actual={p.relative_to(destination).as_posix() for p in destination.rglob('*') if p.is_file()}
    if actual!=set(expected):raise ValueError('核心缓存包含额外文件')
    return destination


class LocalRuntimeClient:
    def __init__(self,account=None,key=None):
        self.account=account or CloudAccountClient()
        self.key=key or WindowsDeviceKey(self.account.root)
        self.owns_key=key is None
        self.approval=LocalReleaseApproval(self.account,self.key,self._auth_post)
        self.manifest=None;self.receipt=None;self.model_id=None
        self.deadline=0.;self.error=None;self.cancel=threading.Event();self.thread=None

    def _request(self,path,body=None):
        state=self.account.saved()
        if not state:raise RuntimeError('本地变声尚未就绪')
        return self.account.request(path,body,state['token'])

    def _auth_post(self,suffix,body):return self._request('/security/v2'+suffix,body)

    def enroll(self):
        challenge=self._auth_post('/devices/challenge',dict(public_key=self.key.public_key,
            name=(platform.node() or 'Windows 电脑')[:60],key_storage=self.key.storage))
        uid,_=parent_identity(self.account)
        proof=sign_challenge(self.key,challenge,origin=self.account.url,purpose='device.register',
            path=AUTH_PREFIX+'/devices/register',user_id=uid,now=account_time(self.account))
        self._auth_post('/devices/register',proof)
        self.approval.ensure(force=True)

    def renew(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        self.approval.ensure()
        uid,parent=parent_identity(self.account)
        core=self.manifest
        challenge=self._request('/local/v1/lease/challenge',dict(device_id=self.key.device_id,
            model_id=self.model_id,core_id=core['core_id']))
        proof=sign_challenge(self.key,challenge,origin=self.account.url,purpose='local.compute',
            path=PREFIX+'/lease',user_id=uid,model_id=self.model_id,session_id=core['core_id'],credential_hash=parent,now=account_time(self.account))
        receipt=self._request('/local/v1/lease',proof)
        signed=receipt['lease'];p=signed['payload']
        if signed.get('algorithm')!='Ed25519':raise ValueError('本地校验算法无效')
        public=base64.b64decode((app_root()/'data/license-public-key.txt').read_text(encoding='ascii').strip(),validate=True)
        Ed25519PublicKey.from_public_bytes(public).verify(base64.b64decode(signed['signature'],validate=True),canonical_manifest(p))
        expected=dict(schema='voxmod-local-lease-v1',purpose='local.compute',domain=urlparse(self.account.url).netloc,
            user_id=uid,device_id=self.key.device_id,parent_hash=parent,model_id=self.model_id,
            core_id=core['core_id'],core_sha256=core['archive_sha256'])
        now=account_time(self.account)
        if any(p.get(k)!=v for k,v in expected.items()):raise ValueError('本地校验身份或音色不匹配')
        if (any(type(p.get(k)) not in (int,float) or not math.isfinite(p[k]) for k in ('issued_at','expires_at'))
                or not now-10<=p['issued_at']<=now+5 or not now<p['expires_at']<=now+125
                or not isinstance(p.get('features'),list) or any(not isinstance(v,str) for v in p['features'])
                or not isinstance(p.get('nonce'),str) or len(p['nonce'])<20):raise ValueError('本地校验有效期无效')
        if parent_identity(self.account)!=(uid,parent):raise RuntimeError('会话已变化，请重新开始')
        if self.receipt and self.receipt['lease']['payload']['features']!=p['features']:
            raise RuntimeError('运行配置已变化，请重新开始变声')
        self.receipt=receipt;self.deadline=time.monotonic()+min(120,p['expires_at']-now)
        return receipt

    def open(self,model_id):
        from ._release_trust import TRUSTED_RELEASE_PUBLIC_KEYS
        self.model_id=model_id
        self.enroll()
        envelope=self._request('/local/v1/core/manifest')
        self.manifest=verify_core(envelope,TRUSTED_RELEASE_PUBLIC_KEYS,now=account_time(self.account))
        self.renew()
        self.thread=threading.Thread(target=self._heartbeat,name='VoxMod-Local-Lease',daemon=True)
        self.thread.start()
        return self

    def _heartbeat(self):
        delay=30
        while not self.cancel.wait(delay):
            try:
                self.renew()
                delay=30
            except CloudNetworkError:
                # A dropped control-plane packet does not revoke an already
                # verified local lease. Retry only within its signed lifetime;
                # check() continues to enforce the original monotonic expiry.
                remaining=self.deadline-time.monotonic()
                if remaining<=0:
                    self.error='本地推理校验已到期，请重新连接'
                    self.cancel.set();return
                delay=min(5,remaining)
            except Exception:
                self.error='音色校验已失效，变声已停止，请重新开始'
                self.cancel.set();return

    def check(self):
        if self.error:raise RuntimeError(self.error)
        if self.cancel.is_set() or time.monotonic()>=self.deadline:
            raise RuntimeError('本地推理校验已到期，请重新连接')

    def get_core(self):
        self.check();m=self.manifest
        folder=user_root()/'protected-core'/m['archive_sha256'];folder.mkdir(parents=True,exist_ok=True)
        protected=folder/'native-core.dpapi'
        data=None
        if protected.is_file():
            try:data=protect(protected.read_bytes(),True)
            except (OSError,RuntimeError,ValueError):pass
        if data is None:
            state=self.account.saved();path=self.receipt['download_path']
            if path!=PREFIX+'/core/'+m['core_id']+'/download':raise ValueError('核心下载路径无效')
            request=urllib.request.Request(self.account.url+path,headers=dict(Authorization='Bearer '+state['token'],
                **{'X-VoxMod-Lease':self.receipt['download_token']}))
            opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPSHandler(context=verified_tls_context()))
            with opener.open(request,timeout=30) as response:data=response.read(m['archive_size']+1)
            if len(data)!=m['archive_size'] or hashlib.sha256(data).hexdigest()!=m['archive_sha256']:
                raise ValueError('核心组件下载校验失败')
            temporary=folder/'native-core.dpapi.part'
            with temporary.open('xb') as stream:stream.write(protect(data))
            os.replace(temporary,protected)
        self.check()
        return extract_core(data,m,folder/'active')

    def close(self):
        self.cancel.set()
        if self.thread and self.thread is not threading.current_thread():self.thread.join(timeout=.5)
        if self.owns_key:self.key.close()


def ensure_active(model_id):
    global ACTIVE_GUARD
    if ACTIVE_GUARD and ACTIVE_GUARD.model_id==model_id and not ACTIVE_GUARD.cancel.is_set():
        ACTIVE_GUARD.check()
        return ACTIVE_GUARD
    if ACTIVE_GUARD:ACTIVE_GUARD.close()
    ACTIVE_GUARD=LocalRuntimeClient().open(model_id)
    return ACTIVE_GUARD


def active_entitlements():
    from .domain import Entitlements
    if not ACTIVE_GUARD:raise RuntimeError('请先验证本地推理')
    ACTIVE_GUARD.check()
    p=ACTIVE_GUARD.receipt['lease']['payload']
    return Entitlements(tier=p['tier'],models=frozenset({p['model_id']}),expires=p['expires_at'],
        tier_expires=p['expires_at'],message='服务器已验证本地推理')

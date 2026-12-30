"""Publisher-signed model metadata updates; no executable code or local paths in manifests."""
import base64,json,re
from dataclasses import fields
from .domain import Model,REQUIRED_CATALOG_IDS,NUOMI_ID,NUOMI_SHA256,NUOMI_SIZE,app_root,atomic_json,user_root

def verify_manifest(envelope,key_path=None):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    raw=base64.b64decode(envelope['payload'],validate=True)
    if len(raw)>1024*1024:raise ValueError('模型目录过大')
    key=Ed25519PublicKey.from_public_bytes(base64.b64decode((key_path or app_root()/'data/license-public-key.txt').read_text().strip(),validate=True))
    key.verify(base64.b64decode(envelope['signature'],validate=True),raw)
    data=json.loads(raw)
    revision=data.get('naming_revision',0)
    if type(revision) is not int or not 0<=revision<=1000000:raise ValueError('音色命名版本无效')
    if data.get('schema_version')!=1 or not isinstance(data.get('models'),list) or not 2<=len(data['models'])<=2000:raise ValueError('模型目录格式无效')
    allowed={f.name for f in fields(Model)};seen=set()
    for m in data['models']:
        if not isinstance(m,dict) or set(m)-allowed:raise ValueError('模型字段无效')
        mid=m.get('id','');sha=m.get('sha256','')
        if not re.fullmatch(r'[a-z0-9_-]{1,80}',mid) or mid in seen or not re.fullmatch(r'[a-f0-9]{64}',sha):raise ValueError('模型身份或校验值无效')
        if m.get('weights') is not None or m.get('index') is not None:raise ValueError('在线目录不能包含本地路径')
        if type(m.get('size_bytes')) is not int or not 0<m['size_bytes']<=512*1024*1024:raise ValueError('模型大小无效')
        if not isinstance(m.get('name'),str) or not 1<=len(m['name'])<=100:raise ValueError('模型名称无效')
        filename=m.get('filename')
        if filename is not None and (not isinstance(filename,str) or not 1<=len(filename)<=240
                or '/' in filename or '\\' in filename or not filename.lower().endswith('.pth')
                or any(ord(c)<32 for c in filename)):raise ValueError('原模型文件名无效')
        if m.get('version') not in {'v1','v2'} or m.get('sample_rate') not in {32000,40000,48000}:raise ValueError('模型引擎版本不兼容')
        if m.get('gender') not in {'male','female','other'} or not re.fullmatch(r'#[0-9a-fA-F]{6}',m.get('color','')):raise ValueError('模型展示信息无效')
        if not isinstance(m.get('aliases',[]),list) or any(not isinstance(x,str) for x in m.get('aliases',[])):raise ValueError('模型别名无效')
        if m.get('avatar') is not None and not re.fullmatch(r'[a-z0-9_-]{1,80}\.webp',m['avatar']):raise ValueError('音色头像路径无效')
        if m.get('preview') is not None and not re.fullmatch(r'[a-z0-9_-]{1,80}\.wav',m['preview']):raise ValueError('音色试听路径无效')
        if mid == NUOMI_ID and (sha != NUOMI_SHA256 or m['size_bytes'] != NUOMI_SIZE):
            raise ValueError('糯米模型与内置版本不符')
        Model(**m);seen.add(mid)
    if not REQUIRED_CATALOG_IDS.issubset(seen):raise ValueError('缺少基础音色条目')
    return data

def sync_catalog(client):
    envelope=client.request('/model-manifest')
    data=verify_manifest(envelope)
    target=client.root/'catalog.signed.json'
    try:
        old=verify_manifest(json.loads(target.read_text(encoding='utf-8')))
        if old==data:return False
    except Exception:pass
    atomic_json(target,envelope)
    return True

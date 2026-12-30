"""Resumable, unauthenticated model downloads with publisher catalog hashes.

Open-source build: downloads never carry an account token, so any voice can be
pulled without signing in.
"""
import hashlib,json,os,re,shutil,sys,urllib.error,urllib.request
from pathlib import Path
from urllib.parse import quote,urlparse
from .account import AccountClient,NoRedirect
from .domain import app_root,atomic_json
from .security_mode import protected_local

def cache_directory(client):
    if getattr(sys,'frozen',False):
        # The signed client directory is immutable. Local products keep large
        # weights next to client/, on the user's chosen installation disk.
        folder=(Path(sys.executable).resolve().parent.parent/'models'
                if protected_local() else app_root().parent/'models')
    else:folder=client.root/'models'
    try:
        folder.mkdir(parents=True,exist_ok=True)
        test=folder/'.voice-download-write-test';test.write_bytes(b'');test.unlink()
        return folder
    except OSError:
        folder=client.root/'models';folder.mkdir(parents=True,exist_ok=True);return folder

def local_weight_candidates(model):
    """所有可能已经存在该音色权重的本地目录，按优先级排列。"""
    folders=[]
    try:folders.append(app_root()/'data'/'models')
    except Exception:pass
    if getattr(sys,'frozen',False):
        folders.append(Path(sys.executable).resolve().parent/'data'/'models')
        folders.append(Path(sys.executable).resolve().parent.parent/'models')
    try:folders.append(app_root().parent/'models')
    except Exception:pass
    folders.append(Path(__file__).resolve().parents[3]/'data'/'models')
    return folders


def find_local_weight(model):
    """开源版离线可用：本地已有同名哈希权重就直接返回路径，不需要联网。"""
    sha=model.sha256 or ''
    if not re.fullmatch('[a-f0-9]{64}',sha):return None
    for folder in local_weight_candidates(model):
        for name in (sha+'.pth',sha+'.pt',sha+'.bin'):
            candidate=folder/name
            try:
                if candidate.is_file() and candidate.stat().st_size>0:return candidate
            except OSError:continue
    return None


def download_model(model,client,progress=None,cancelled=None,directory=None):
    cancelled=cancelled or (lambda:False)
    if not re.fullmatch('[a-f0-9]{64}',model.sha256 or '') or not re.fullmatch('[a-z0-9_-]{1,80}',model.id):
        raise ValueError('模型校验信息无效')
    # 开源版：全部音色权重随包提供，命中本地文件即视为安装完成，不再联网。
    existing=find_local_weight(model)
    if existing is not None:
        size=existing.stat().st_size
        if progress:progress(size,size)
        return {'id':model.id,'path':str(existing.resolve()),'bytes':size,'verified':True,'resumed_from':0,'local':True}
    if type(model.size_bytes) is not int or not 0<model.size_bytes<=512*1024*1024:raise ValueError('模型大小无效')
    url=urlparse(client.url)
    if url.scheme!='https' and not (url.scheme=='http' and url.hostname in {'127.0.0.1','localhost','::1'}):raise ValueError('模型下载需要 HTTPS')
    folder=Path(directory) if directory else cache_directory(client);folder.mkdir(parents=True,exist_ok=True)
    target=folder/(model.sha256+'.pth');partial=folder/(model.sha256+'.pth.part')
    if partial.is_symlink() or target.is_symlink():raise ValueError('模型下载目标不能是符号链接')
    offset=partial.stat().st_size if partial.exists() else 0
    if offset>=model.size_bytes:partial.unlink();offset=0
    if shutil.disk_usage(folder).free<model.size_bytes-offset+64*1024*1024:raise OSError('模型目录磁盘空间不足')
    headers={'X-Voice-Client':'desktop'}
    if offset:headers['Range']=f'bytes={offset}-'
    req=urllib.request.Request(client.url+'/api/models/'+quote(model.id,safe='')+'/download',headers=headers)
    if cancelled():raise InterruptedError('下载已暂停，再次选择可继续下载')
    try:
        response=urllib.request.build_opener(NoRedirect()).open(req,timeout=20)
    except urllib.error.HTTPError as error:
        try:message=json.loads(error.read(16384)).get('detail','模型下载失败，请稍后重试')
        except ValueError:message='模型下载失败，请稍后重试'
        raise RuntimeError(message if isinstance(message,str) else '模型下载失败') from None
    except (urllib.error.URLError,TimeoutError):raise RuntimeError('无法连接模型服务，已有模型仍可使用') from None
    with response:
        if response.status==200:offset=0
        elif response.status==206:
            match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',response.headers.get('Content-Range',''))
            if not match or int(match[1])!=offset or int(match[3])!=model.size_bytes or int(match[2])>=model.size_bytes:raise ValueError('模型续传响应无效')
        else:raise ValueError('模型服务返回了不支持的响应')
        digest=hashlib.sha256()
        if offset:
            with partial.open('rb') as f:
                while chunk:=f.read(1024*1024):digest.update(chunk)
        received=offset
        # Report the server-confirmed resume offset, rather than displaying zero
        # until the first new network chunk arrives.
        if progress and offset:progress(received,model.size_bytes)
        with partial.open('ab' if offset else 'wb') as f:
            while True:
                if cancelled():raise InterruptedError('下载已暂停，再次选择可继续下载')
                chunk=response.read(256*1024)
                if not chunk:break
                received+=len(chunk)
                if received>model.size_bytes:raise ValueError('模型文件大小不匹配')
                f.write(chunk);digest.update(chunk)
                if progress:progress(received,model.size_bytes)
    if received!=model.size_bytes:raise RuntimeError('下载未完成，再次选择音色可继续下载')
    if digest.hexdigest()!=model.sha256:
        partial.unlink(missing_ok=True);raise ValueError('模型哈希校验失败，请重新下载')
    os.replace(partial,target)
    try:locations=json.loads((client.root/'model-locations.json').read_text(encoding='utf-8'))
    except (OSError,ValueError):locations={}
    if not isinstance(locations,dict):locations={}
    locations[model.sha256]=str(target.resolve());atomic_json(client.root/'model-locations.json',locations)
    return {'id':model.id,'path':str(target.resolve()),'bytes':received,'verified':True,'resumed_from':offset}

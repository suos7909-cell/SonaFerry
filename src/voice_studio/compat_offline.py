"""Pinned internal offline resources and installation-relative path binding."""
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

from .domain import NUOMI_SHA256, NUOMI_SIZE, atomic_json

ARCHIVE_SHA256 = '0e90e37ae218fded259cd6b3dcc6269da6306d71bc0016d14234cbe6a8d856cc'
BUNDLE_ID = 'unified-offline-0635'
# The pinned source ZIP still contains Qingzhi. Verify its membership in
# the archive but never ship its paid weights in the offline installer.
MEMBER_ONLY = 'models/fb48c0a982317073c343e440e0c88337c3c605908429d81d420ea123bc83b5b5.pth'
SUPPLEMENT = ('models/' + NUOMI_SHA256 + '.pth', NUOMI_SIZE, NUOMI_SHA256)
RESOURCE_FILES = (
    ('assets/hubert_base/config.json', 1492, '0346950779dfb7f9316fa74ed846e2b8a22a08eedfdc5387b73f327cb1a4a7cf'),
    ('assets/hubert_base/preprocessor_config.json', 225, '7c1976a680fb7acc757cd36fb08eef878fa36c70b4c9d2d595df9c608bbbbf0e'),
    ('assets/hubert_base/pytorch_model.bin', 189206711, 'cc8c20f4b90a520757260197a3ff2505705a7adbd20ad9eeaa4e1a9b38442ef5'),
    ('assets/rmvpe/rmvpe.pt', 181184272, '6d62215f4306e3ca278246188607209f09af3dc77ed4232efdd069798c4ec193'),
    ('models/76179ab61bf1822f5dbaa111d5512281b3adc10c9e910b5b0de5a7319a847b53.pth', 55223738, '76179ab61bf1822f5dbaa111d5512281b3adc10c9e910b5b0de5a7319a847b53'),
    ('models/fb48c0a982317073c343e440e0c88337c3c605908429d81d420ea123bc83b5b5.pth', 55025320, 'fb48c0a982317073c343e440e0c88337c3c605908429d81d420ea123bc83b5b5'),
)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def installed_files():
    return [dict(path=('_internal/data/' + name if name.startswith('models/') else name),
                 bytes=size, sha256=sha) for name, size, sha in (*RESOURCE_FILES, SUPPLEMENT) if name != MEMBER_ONLY]


def stage_resources(archive, product):
    archive, product = Path(archive), Path(product)
    if digest(archive) != ARCHIVE_SHA256:
        raise ValueError('离线资源 ZIP 摘要不符，尚未解包')
    supplement_name, length, checksum = SUPPLEMENT
    supplement = archive.with_name(Path(supplement_name).name)
    if (supplement.is_symlink() or not supplement.is_file() or supplement.stat().st_size != length
            or digest(supplement) != checksum):
        raise ValueError('缺少糯米离线模型或校验失败')
    expected = {name: (size, sha) for name, size, sha in RESOURCE_FILES}
    with zipfile.ZipFile(archive) as zipped:
        infos = zipped.infolist()
        allowed = set(expected) | {'resources-manifest.json', '资源导入说明.txt'}
        if len(infos) != len(allowed) or {info.filename for info in infos} != allowed:
            raise ValueError('离线资源文件集合不符')
        for info in infos:
            if info.is_dir() or info.flag_bits & 1 or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError('离线资源文件类型不符')
            if info.filename not in expected:
                continue
            size, sha = expected[info.filename]
            if info.file_size != size:
                raise ValueError('离线资源大小不符')
            if info.filename == MEMBER_ONLY:
                continue
            relative = '_internal/data/' + info.filename if info.filename.startswith('models/') else info.filename
            target = product / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipped.open(info) as source, target.open('xb') as dest:
                shutil.copyfileobj(source, dest, length=1024 * 1024)
            if digest(target) != sha:
                raise ValueError('离线资源解包校验失败')
    target = product / '_internal/data' / supplement_name
    with supplement.open('rb') as source, target.open('xb') as dest:
        shutil.copyfileobj(source, dest, length=1024 * 1024)
    if target.stat().st_size != length or digest(target) != checksum:
        raise ValueError('糯米离线模型复制校验失败')
    manifest = dict(schema='voxmod-offline-compat-resources-v1', bundle_id=BUNDLE_ID,
                    archive_sha256=ARCHIVE_SHA256, files=installed_files())
    atomic_json(product / '_internal/data/offline-resources.json', manifest)
    return manifest


def verify_resources(resource_root):
    resource_root = Path(resource_root).resolve(strict=True)
    install = resource_root.parent
    path = resource_root / 'data/offline-resources.json'
    if path.is_symlink() or not 0 < path.stat().st_size <= 16384:
        raise ValueError('离线资源清单不可用')
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if manifest != dict(schema='voxmod-offline-compat-resources-v1', bundle_id=BUNDLE_ID,
                        archive_sha256=ARCHIVE_SHA256, files=installed_files()):
        raise ValueError('离线资源清单与当前安装包不符')
    for row in manifest['files']:
        target = install / row['path']
        if (not target.is_file() or target.is_symlink() or not target.resolve().is_relative_to(install)
                or any(parent.is_symlink() or getattr(parent, 'is_junction', lambda: False)()
                       for parent in target.parents if parent.is_relative_to(install))
                or target.stat().st_size != row['bytes'] or digest(target) != row['sha256']):
            raise ValueError('离线资源缺失或校验失败：' + row['path'])
    return manifest


def configure_resources(resource_root, state_root, *, legacy_roots=()):
    """Bind resources without reading/writing any audio or mixer preferences."""
    resource_root, state_root = Path(resource_root).resolve(strict=True), Path(state_root)
    manifest = verify_resources(resource_root)
    install = resource_root.parent
    worker = install / 'components/cpu'
    if not any((worker / name).is_file() for name in ('VoxModWorker.exe', 'VoxModTestWorker.exe')) or not (worker / '_internal/torch').is_dir():
        raise ValueError('离线 CPU 运行时缺失')
    config = dict(asset_root=str(install / 'assets'), components=[dict(id='cpu', name='CPU · 兼容回退',
        root=str(worker), backend='cpu', packaged_test_worker=True)])
    accelerated = install / 'components/directml'
    if (any((accelerated / name).is_file() for name in ('VoxModWorker.exe', 'VoxModTestWorker.exe'))
            and (accelerated / '_internal/torch').is_dir()):
        config['components'].insert(0, dict(id='directml', name='通用显卡加速 · AMD / Intel / NVIDIA',
            root=str(accelerated), backend='directml', packaged_test_worker=True))
    # Keep prepared NVIDIA-specific runtimes discoverable across an upgrade.
    # Missing families remain visible as unprepared, never as fake GPU support.
    prior = []
    for folder in (state_root,*legacy_roots):
        try:
            candidate = Path(folder)/'runtime-config.json'
            if candidate.stat().st_size<=65536:
                prior.extend(json.loads(candidate.read_text(encoding='utf-8')).get('components',[]))
        except (OSError,ValueError,TypeError):
            continue
    for family,title in (('cuda11','NVIDIA 专用 · CUDA 11'),('cuda12','NVIDIA 专用 · CUDA 12'),('cuda13','NVIDIA 专用 · CUDA 13')):
        existing = next((c for c in prior if isinstance(c,dict) and c.get('id')==family
            and isinstance(c.get('root'),str) and (Path(c['root'])/'runtime/python.exe').is_file()
            and (Path(c['root'])/'runtime/Lib/site-packages/torch').is_dir()),None)
        config['components'].append(dict(id=family,name=title,backend=family,
            root=existing['root'] if existing else str(install/'components'/family)))
    state_root.mkdir(parents=True, exist_ok=True)
    path = state_root / 'runtime-config.json'
    previous = path.read_bytes() if path.exists() else None
    try:
        same = previous is not None and json.loads(previous) == config
    except (ValueError, UnicodeError):
        same = False
    if not same:
        backup = state_root / 'runtime-config.before-offline.json'
        if previous is not None and not backup.exists():
            with backup.open('xb') as stream:
                stream.write(previous)
        atomic_json(path, config)
    result = dict(schema='voxmod-offline-resource-binding-v1', bundle_id=manifest['bundle_id'],
                  install_root=str(install), asset_root=config['asset_root'], files_verified=len(manifest['files']),
                  model_paths=[str(install / row['path']) for row in manifest['files'] if row['path'].endswith('.pth')],
                  audio_settings_changed=False, audio_opened=False)
    atomic_json(state_root / 'offline-resource-setup.json', result)
    return result

"""Public native bootstrap. Neural code is obtained only after server approval."""
from __future__ import annotations
import argparse
import itertools
import json
import os
from pathlib import Path
import sys

from .voxmod_audio_descriptor import DESCRIPTOR, SINK_KIND, require_wire_descriptor


def bootstrap_sink_capabilities():
    from .compat_audio_descriptor import SINK_KIND as COMPAT_SINK_KIND
    try:
        require_wire_descriptor(DESCRIPTOR)
    except ValueError:
        return (COMPAT_SINK_KIND,)
    return (SINK_KIND, COMPAT_SINK_KIND)


BOOTSTRAP_AUDIO_SINK_CAPABILITIES = bootstrap_sink_capabilities()


def validate_runtime_resources(config_path, vendor, *, executable=None):
    """Independent native entry check before adding downloaded vendor paths."""
    from .domain import app_root
    online = (app_root() / 'data/runtime-resources.json').is_file()
    if not online:
        if config_path:
            raise ValueError('当前安装包没有匹配的联网资源配置')
        return None
    if not config_path:
        raise ValueError('请先在客户端完整准备并校验运行资源')
    path = Path(config_path)
    if (not path.is_absolute() or path.name != 'runtime-config.json' or path.is_symlink()
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError('运行资源注册配置无效')
    from .runtime import RuntimeRegistry, resource_configuration
    registry = RuntimeRegistry(path.parent)
    if not registry.resource_pending:
        raise ValueError('运行资源没有已签名的完整注册记录')
    _, origin = resource_configuration()
    registry.register_prepared_resources(registry.resource_envelope, registry.resource_roots,
        registry.resource_cache_root, expected_origin=origin, persist=False)
    component = registry.select('directml')
    if (Path(executable or sys.executable).resolve() != component.python.resolve()
            or Path(vendor).resolve() != component.vendor_root.resolve()):
        raise ValueError('启动的推理环境或依赖路径与已签名资源不匹配')
    return registry


def configure_mutable_caches():
    """Immutable verified bundles must not accumulate Python or ML cache files."""
    from .domain import user_root
    cache = user_root() / 'cache'
    paths = {
        'NUMBA_CACHE_DIR': cache / 'numba', 'TORCH_HOME': cache / 'torch',
        'HF_HOME': cache / 'huggingface', 'HF_HUB_CACHE': cache / 'huggingface/hub',
        'HUGGINGFACE_HUB_CACHE': cache / 'huggingface/hub',
        'HF_DATASETS_CACHE': cache / 'huggingface/datasets',
        'TRANSFORMERS_CACHE': cache / 'huggingface/transformers',
        'XDG_CACHE_HOME': cache, 'MPLCONFIGDIR': cache / 'matplotlib',
    }
    os.environ.update({key: str(value) for key, value in paths.items()})
    return paths


def require_core_audio_sink(request, worker):
    """An older downloaded core must never ignore Feed and open PA output."""
    spec = request.get('audio_sink')
    if spec is None:
        return
    from .driver_feed_protocol import normalize_feed_sink
    normalize_feed_sink(spec)  # Validate the explicitly requested transport before capability negotiation.
    capabilities = getattr(worker, 'AUDIO_SINK_CAPABILITIES', ())
    if (not isinstance(spec, dict) or not isinstance(spec.get('kind'), str)
            or not isinstance(capabilities, (tuple, list, frozenset))
            or spec['kind'] not in capabilities):
        raise RuntimeError('当前推理核心尚不支持此独立声卡通道，请更新组件后重试；未切换到其他输出设备')


def main(argv=None):
    # -B is also passed by the GUI; set it here for explicit native entry calls.
    # -I ignores PYTHONDONTWRITEBYTECODE, so the environment variable is not enough.
    sys.dont_write_bytecode = True
    parser=argparse.ArgumentParser()
    parser.add_argument('--app-root',required=True)
    parser.add_argument('--install-root',required=True)
    parser.add_argument('--vendor',required=True)
    parser.add_argument('--runtime-config')
    args=parser.parse_args(argv)
    os.environ.update(VOICE_STUDIO_LOCAL_RUNTIME='1',VOICE_STUDIO_LOCAL_RESOURCE_ROOT=args.app_root,
        VOICE_STUDIO_LOCAL_INSTALL_ROOT=args.install_root,HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',
        OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1',MKL_NUM_THREADS='1',RVC_CUDA_GRAPH='0')
    configure_mutable_caches()
    for stream in (sys.stdin,sys.stdout,sys.stderr):stream.reconfigure(encoding='utf-8',errors='replace')
    pipe=sys.stdout
    def emit(event,**fields):
        pipe.write(json.dumps(dict(event=event,**fields),ensure_ascii=False)+'\n');pipe.flush()
    try:
        if args.runtime_config:
            emit('progress', message='正在独立校验本地运行环境与公共底模…')
        runtime = validate_runtime_resources(args.runtime_config, args.vendor)
    except Exception as error:
        emit('error', message=str(error) if isinstance(error, (ValueError, RuntimeError))
             else '运行资源校验失败，请在客户端重新准备')
        emit('state', state='idle')
        return
    sys.path.append(args.vendor)
    emit('ready')
    for line in sys.stdin:
        try:
            if len(line)>100000:raise ValueError('请求过大')
            request=json.loads(line)
            if request['command']=='exit':return
            if request['command']=='stop':emit('state',state='idle');continue
            if request['command']=='probe':
                emit('progress',message='正在检测本机音频设备与显卡…')
                sys.stdout=sys.stderr
                try:
                    import torch
                    from .audio_inventory import query_audio_devices
                    devices=query_audio_devices(refresh=True)
                    accelerators=[]
                    if torch.cuda.is_available():
                        for n in range(torch.cuda.device_count()):
                            accelerators.append(dict(backend='cuda',index=n,name=torch.cuda.get_device_name(n)))
                    try:
                        import torch_directml
                        for n in range(torch_directml.device_count()):
                            accelerators.append(dict(backend='directml',index=n,name=torch_directml.device_name(n).rstrip('\0')))
                    except ImportError:pass
                    emit('probe',devices=devices,accelerators=accelerators,torch=torch.__version__,cuda=torch.version.cuda,
                         audio_sink_capabilities=list(BOOTSTRAP_AUDIO_SINK_CAPABILITIES),
                         audio_sink_capability_source='bootstrap-start-gated')
                finally:sys.stdout=pipe
            elif request['command']=='start':
                if runtime is not None and Path(request.get('asset_root', '')).resolve() != runtime.assets.resolve():
                    raise ValueError('公共底模路径与已签名资源不匹配，请重新准备环境')
                emit('state',state='loading')
                emit('progress',message='正在验证账号并准备本机推理核心…')
                from .local_runtime import ensure_active
                guard=ensure_active(request['settings']['model_id'])
                core=guard.get_core()
                import voice_studio
                voice_studio.__path__.append(str(core/'voice_studio'))
                sys.path.insert(0,str(core/'engine'))
                sys.path.insert(0,str(core))
                # The original start request and subsequent stop/parameter
                # commands enter the existing, tested local audio lifecycle.
                try:
                    from . import worker
                    require_core_audio_sink(request, worker)
                    sys.stdin=itertools.chain([line],sys.stdin)
                    worker.main()
                finally:guard.close()
                return
            else:raise ValueError('请先开始变声')
        except Exception as error:
            sys.stdout=pipe
            emit('error',message=str(error) if isinstance(error,(RuntimeError,ValueError)) else '本机推理初始化失败，请重新连接')
            emit('state',state='idle')

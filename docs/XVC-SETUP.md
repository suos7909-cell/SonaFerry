# X-VC 自然女声实验设置

> 这是面向已有授权参考音频及兼容专用驱动的实验路径。公开版的 RVC 变声、实时耳返和方言录入均无需本步骤。仓库未分发旧版驱动和参考音频。

面向 Windows / Python 3.12 / NVIDIA CUDA。先按 README 准备本项目的 `.venv`、CUDA 13 推理依赖和已核验的旧版专用虚拟麦线路（VoxMod Virtual Microphone）。下面的安装脚本只向独立环境安装 X-VC 兼容依赖，复用原环境的 Torch/TorchAudio，不降级原环境。

```powershell
git clone https://github.com/Jerrister/X-VC.git .experiments/X-VC
git -C .experiments/X-VC checkout b11679abce9ab381263dafdf18c3478b9e8e8e70
.venv/Scripts/python.exe scripts/prepare_xvc_env.py plan
.venv/Scripts/python.exe scripts/prepare_xvc_env.py install
.venv/Scripts/python.exe scripts/download_xvc_aux.py
.venv/Scripts/python.exe scripts/download_xvc_ranges.py
.venv/Scripts/python.exe scripts/prepare_xvc_env.py verify
.venv/Scripts/python.exe run_sonaferry.py
```

主检查点约 5 GB，分段下载和组装同时最多需要约 10 GB 临时磁盘空间。下载必须通过固定版本官方 SHA-256；完整校验与严格参数加载失败时，不打开麦克风。源代码与配置的小文件另按随项目的版本清单检查。网络中断可重新运行下载脚本继续；下载中不更改代理或安全设置。

当前目标参考是本地已有的 `data/previews/rvc_1e06a35d8669464f72e4-preview4.wav`。这个原始音频不随公开仓库重新分发，需自行提供具有相应权利的参考；它缺失时会明确提示未准备。暂未提供任意参考上传界面。

本地验证生成的参考副本与转换 WAV 也被版本控制忽略；公开的是实现、来源清单与不含麦克风音频的数值报告。

工作台选择实体 WASAPI 麦克风与声域虚拟麦。点击“开始自然女声”后，在游戏中选择界面显示的接收麦克风。点击“开启耳返”会在指定实体耳机返听变声后的同一份信号；再次点击关闭耳返，不停止虚拟麦。首次需要校验、加载与预热，随后连续处理。耳返仍有模型前视、处理与设备缓冲带来的延迟。

原音色库和参数保留在“音色库与调音”。切入新引擎前退出旧空闲推理进程以释放显存；不会改动旧音色文件。本地 RVC 音色库中的可用模型也支持运行中单独开启、关闭耳返，缺少试听样品不影响这项功能；更换耳返设备仍需先停止变声。旧签名或云端组件若不支持动态开关，界面会明确提示先停止后调整。

X-VC 自身代码 MIT，但内嵌 GLM 参数是独立自定义许可；Built with glm-4。完整来源和随附协议见 [第三方说明](../THIRD_PARTY_NOTICES.md)。这些实验结果不能作为主观真人听感或实际游戏共同负载的验收。

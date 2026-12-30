<p align="center">
  <img src="data/brand/sonaferry-mark.svg" width="84" alt="声渡标识">
</p>
<h1 align="center">声渡 · SonaFerry</h1>
<p align="center"><strong>在 Windows 上实时变声，戴上耳机就能听见转换后的自己。</strong><br>Local real-time voice conversion for Windows</p>
<p align="center">
  <a href="https://github.com/suos7909-cell/SonaFerry/releases/tag/v1.0.0"><img alt="Release 1.0.0" src="https://img.shields.io/badge/release-v1.0.0-c8ee5e?style=flat-square&labelColor=202623"></a>
  <img alt="Windows x64" src="https://img.shields.io/badge/Windows-x64-3578bb?style=flat-square&labelColor=202623">
  <img alt="NVIDIA CUDA" src="https://img.shields.io/badge/NVIDIA-CUDA-76b900?style=flat-square&labelColor=202623">
  <a href="LICENSE"><img alt="License MIT" src="https://img.shields.io/badge/code-MIT-c8ee5e?style=flat-square&labelColor=202623"></a>
</p>
<p align="center">
  <a href="https://github.com/suos7909-cell/SonaFerry/releases/download/v1.0.0/SonaFerry-v1.0.0-Windows-x64.zip"><strong>下载 Windows 版</strong></a> ·
  <a href="docs/WINDOWS.md">安装与设备连接</a> ·
  <a href="CHANGELOG.md">更新记录</a> ·
  <a href="CONTRIBUTING.md">参与开发</a>
</p>

声渡将麦克风里的人声实时转换成选定音色，可送到游戏、语音聊天或 OBS。你可以同时用耳机监听处理后的声音。推理在电脑上完成，基础变声无需账号、订阅或激活码。

![声渡工作台，显示音色、耳返、麦克风线路和两组说话人录入](docs/workspace.png)

## 快速开始

1. 下载上方 Windows x64 压缩包，**全部解压**到可写目录，例如 `D:\SonaFerry`。也可以下载 [同一版本的源码包](https://github.com/suos7909-cell/SonaFerry/archive/refs/tags/v1.0.0.zip)。
2. 双击 **启动声渡.bat**。首次启动联网准备 Python 3.12、PyTorch CUDA 和约 481 MB 的模型文件，运行环境还需数 GB。等待安装窗口完成，下次直接用同一个入口启动。
3. 戴上耳机，在 **音频与设备** 中选择实体麦克风、虚拟声卡和耳返耳机。回到工作台，选音色并开启耳返。第一次接入游戏请先看 [接线图与恢复步骤](docs/WINDOWS.md#连接游戏和耳返)。

> 游戏输入需要可用的虚拟音频线路。启动器不会安装声卡驱动，也不会擅自更改 Windows 默认设备。没有虚拟声卡时，可从 [VB-CABLE 官网](https://vb-audio.com/Cable/) 获取并按厂商说明安装。

## 可以做什么

| 功能 | 使用方式 |
| --- | --- |
| 实时变声 | 选择 Bunga 女声或 Ariff 男声。男转女、女转男提供起始音高，可在耳返中继续微调。 |
| 实时耳返 | 监听当前模型处理后的麦克风信号。音色没有预录样本时也能使用。 |
| 只听我说 | 双击 **安装只听我说.bat** 准备可选组件。普通话和方言可各录入一份，每份约 9 秒。 |
| 设备切换 | 分别保存游戏耳机和日常音箱、显示器等设备组合，支持恢复首次切换前的设置。 |
| 声音微调 | 提供音高、音色厚度、咬字清晰度、轻声与尾音保护以及降噪选项。 |

方言录入用于比对同一位说话人的不同说话方式。它不做语音转写或方言翻译。多人同时说话时仍可能串音。四川话、重庆话等可用自己的日常说法录入，实际表现取决于录入质量和背景噪声。

## 运行环境

| 项目 | 推荐与验证范围 |
| --- | --- |
| 系统 | Windows 11 x64 主线。Windows 10 x64 待更多设备验证。 |
| 显卡 | 建议 NVIDIA RTX 4070 或更高，使用支持 CUDA 13 的驱动。已验证 RTX 4080 SUPER 上的两套公开音色推理。 |
| 内存和存储 | 建议至少 16 GB 内存、20 GB 可用磁盘空间，给安装缓存和模型留出余量。 |
| 音频 | 实体麦克风、有线或 USB 耳机、虚拟线路。建议先统一为 48 kHz。 |
| 网络 | 首次准备需访问 PyPI、PyTorch、Hugging Face 等上游站点。模型与依赖齐备后可本地运行。 |

其他显卡、操作系统和更低配置欢迎通过 [设备反馈](https://github.com/suos7909-cell/SonaFerry/issues/new/choose) 提交实测。仓库中的 CPU 和 DirectML 兼容代码未纳入此版本的一键安装流程。

## 音色与验证

公开版从 [fahmifauzi 的模型库](https://huggingface.co/fahmifauzi/rvc-malaysian-voices) 下载两套 RVC v2 示例音色。原始训练素材为马来语，跨语言听感因人而异。[下载清单](data/windows-downloads.json) 固定上游版本、大小和 SHA-256。未核实授权的旧音色、个人录音和声纹均不随公开包分发。

在 RTX 4080 SUPER 上用同一段普通话测试语音分别处理 36 个音频块，Bunga 和 Ariff 都有有效输出。单块处理时间的第 95 百分位分别为 34.1 ms 和 36.1 ms。该数值仅包含离线推理处理，游戏中的完整延迟还包括录音、缓冲、设备和播放。详情见 [验证范围](docs/VALIDATION.md)。

## 开发与贡献

在仓库根目录使用 PowerShell。完成安装后可单独运行校验和回归测试。

```powershell
.\SonaFerry.cmd --setup-only
.\SonaFerry.cmd --check
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

欢迎改善实时连续性、贡献设备兼容结果、优化不同口音下的表现，或提交无障碍和翻译改进。请先阅读 [贡献指南](CONTRIBUTING.md) 与 [安全反馈说明](SECURITY.md)。

## 致谢与许可

感谢 [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)、[RNNoise](https://github.com/xiph/rnnoise)、[VoxLock](https://github.com/arbazsiddiqui/voxlock) 等开源社区。项目代码采用 [MIT 许可](LICENSE)。模型、依赖、驱动及其他第三方材料保留各自条款，见 [第三方声明](THIRD_PARTY_NOTICES.md)。请只使用获得授权的声音，尊重说话人的知情与选择。

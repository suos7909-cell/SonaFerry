<p align="center">
  <img src="data/brand/sonaferry-mark.svg" width="78" alt="声渡标识">
</p>
<h1 align="center">声渡 · SonaFerry</h1>
<p align="center">Windows 本地实时变声 · 游戏语音、耳返试听与个人音色库<br>Real-time voice conversion for Windows</p>
<p align="center">
  <a href="https://github.com/suos7909-cell/SonaFerry/releases/tag/v2.0.0"><img alt="Release 2.0.0" src="https://img.shields.io/badge/release-v2.0.0-ffa369?style=flat-square&labelColor=24252c"></a>
  <img alt="Windows x64" src="https://img.shields.io/badge/Windows-x64-6599da?style=flat-square&labelColor=24252c">
  <img alt="CPU and NVIDIA CUDA" src="https://img.shields.io/badge/RVC-CPU%20%2B%20CUDA-f6b58f?style=flat-square&labelColor=24252c">
  <a href="LICENSE"><img alt="MIT" src="https://img.shields.io/badge/code-MIT-e0dee5?style=flat-square&labelColor=24252c"></a>
</p>

<p align="center">
  <a href="https://github.com/suos7909-cell/SonaFerry/releases/download/v2.0.0/SonaFerry-v2.0.0-Windows-x64.zip"><strong>下载 Windows 版</strong></a>
  · <a href="docs/WINDOWS.md">安装与设备设置</a>
  · <a href="docs/XVC-SETUP.md">导入音色</a>
  · <a href="CHANGELOG.md">更新记录</a>
  · <a href="https://github.com/suos7909-cell/SonaFerry/issues/new/choose">反馈问题</a>
</p>

![声渡 2.0 深色工作台，包含音色、六档延迟、除电流声和耳返设备](docs/workspace.png)

## 从这里开始

1. 下载并**完整解压** [Windows x64 发布包](https://github.com/suos7909-cell/SonaFerry/releases/tag/v2.0.0)，双击 **启动声渡.bat**。首次运行需联网准备 Python、推理依赖和两套公开音色。请留出下载时间和磁盘空间。
2. 戴上耳机，在「音频与设备」选择实体麦克风和耳返设备。选 Bunga 女声或 Ariff 男声，点「开启耳返」试听。没有虚拟声卡也能单独试听。
3. 想让队友听到变声，按[接线指南](docs/WINDOWS.md#游戏语音与耳返)配置虚拟线路，点「开始变声」，在游戏中选择对应的虚拟麦克风。看到「仅本机耳返」时，游戏还收不到声音。

## 选一种变声方式

| 你手里的素材 | 在工作台怎么选 | 硬件和响应 |
| --- | --- | --- |
| 先试试效果 | 直接选择公开音色，按变声方向调整音调 | RVC，支持 CPU 和 NVIDIA 显卡 |
| 已训练的模型 | 添加音色 → RVC 模型 → 选择 `.pth`，可附带配套 `.index` | 支持标准 RVC v1 / v2 推理导出和六档调节 |
| 获得许可的单人说话录音 | 添加音色 → 参考录音，推荐清晰干声 6 至 12 秒，男声和女声均可 | 需安装独立 X-VC 组件和 NVIDIA CUDA。每次处理 120 ms，另需 120 ms 前瞻 |

录音在本机用作音色参考，无需训练。实际相似度受音质、口音、说话方式影响。请仅导入有权使用并已获说话人许可的素材。打开[音色指南](docs/XVC-SETUP.md)查看格式、隐私和移除方法。

## 2.0 的变化

- **延迟可调**。RVC 提供极速、轻量、均衡、清晰、稳流、兼容六档。停止变声后点选，启动时自动测速。面板分别显示实际处理块、计算耗时和缺音次数。档位数字不能直接当作游戏通话延迟。
- **除电流声**。自动识别 50 / 60 Hz 电源嗡声，可手选频率或关闭。静音保护减少输入静音时模型产生的杂声。爆音、回授和接地问题请看[排查步骤](docs/WINDOWS.md#常见问题)。
- **设备可恢复**。保存「游戏耳机」和「日常扬声器」，需要时切换或恢复。可选「只听我说」支持普通话与方言两份说话人样本，减少旁人干扰。
- **新工作台**。石墨色背景、暖铜色声波与浅色主题。常用音色、即时耳返和性能反馈集中在首页。

## 设备建议

| 项目 | 建议 |
| --- | --- |
| 操作系统 | 主测 Windows 11 x64 和 Python 3.12。欢迎补充 Windows 10 x64 实测 |
| 轻量版 | 没有合适的 NVIDIA 驱动时可用 CPU。优先试「轻量」，持续缺音则试「稳流」或「兼容」。处理能力不足时仍可能断续 |
| 显卡版 | CUDA 13 兼容的 NVIDIA 显卡及驱动。游戏同时运行建议 RTX 4070 级或以上，实测机为 RTX 4080 SUPER |
| 内存和存储 | 建议内存 16 GB 起，首次安装预留 20 GB 可用空间。选装参考音色另预留约 15 GB |
| 音频 | 实体麦克风与耳机，优先 Windows WASAPI 和 48 kHz。送入游戏需另备 VB-CABLE 等兼容虚拟线路 |

[验证记录](docs/VALIDATION.md)列出了实测环境、各档处理耗时、样本范围和限制。欢迎通过[设备反馈](https://github.com/suos7909-cell/SonaFerry/issues/new/choose)提交其他配置的表现。

## 开发与贡献

在项目目录打开 PowerShell。

```powershell
.\SonaFerry.cmd --setup-only
.\SonaFerry.cmd --check
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

设备适配、实时音频优化、界面无障碍和文档修正都欢迎提交。请先读[贡献指南](CONTRIBUTING.md)和[安全与隐私](SECURITY.md)。

## 致谢与许可

感谢 [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)、[X-VC](https://github.com/Jerrister/X-VC)、[RNNoise](https://github.com/xiph/rnnoise) 和 [VoxLock](https://github.com/arbazsiddiqui/voxlock) 社区。Bunga 和 Ariff 来自 [fahmifauzi 的公开模型](https://huggingface.co/fahmifauzi/rvc-malaysian-voices)，训练素材为马来语，跨语言效果可能不同。[下载清单](data/windows-downloads.json)固定来源、版本、大小与摘要。

项目代码采用 [MIT 许可](LICENSE)。模型、依赖和驱动保留各自许可。X-VC 选装组件包含独立条款的语音参数，详见[第三方声明](THIRD_PARTY_NOTICES.md)。Built with glm-4.

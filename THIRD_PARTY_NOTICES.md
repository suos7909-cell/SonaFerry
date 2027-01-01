# 第三方组件与许可声明

本仓库代码在运行与分发时会依赖下列第三方组件。各组件版权归其各自作者所有，
按各自许可条款使用。仓库保留下列随附文件的声明。通过安装器另行取得的依赖还需遵循上游包中的许可。

## 客户端

| 名称 | 版本 | 许可 |
| --- | --- | --- |
| PySide6 / shiboken6 | 6.x | LGPL-3.0 |
| cryptography | 42+ | Apache-2.0 / BSD-3-Clause |
| psutil | 5.9+ | BSD-3-Clause |
| Lucide icons | - | ISC |

## Windows 显卡版与轻量版

- [RVC](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) 的派生代码保留 [engine/LICENSE](engine/LICENSE) 中的 MIT 版权声明。
- [CUDA 运行依赖](requirements-worker-cuda.txt)、[Windows CPU 运行依赖](requirements-windows-cpu.txt)和[客户端依赖](requirements.txt) 由使用者首次启动时安装，包含 PyTorch、TorchAudio、Transformers、NumPy、SciPy、librosa、FAISS、sounddevice、soundfile、SoXR、pycaw 和 comtypes。NVIDIA 二进制组件遵循各自许可。
- 缺少 Python 3.12 时，启动器从 [PyPI](https://pypi.org/project/uv/0.14.0/) 取得 [uv](https://github.com/astral-sh/uv)（MIT / Apache-2.0）并校验摘要，再由 uv 获取 Python。
- [Bunga 与 Ariff](https://huggingface.co/fahmifauzi/rvc-malaysian-voices/tree/5ceac1c1dea37142f46cf7949a389e18a7ef4a96) 由 fahmifauzi 发布。上游模型卡标注 MIT。对应文件为 suara_wanita_2.pth 和 suara_lelaki_2.pth。基础文件来自 [RVC 模型仓库](https://huggingface.co/lj1995/VoiceConversionWebUI/tree/e6d0c1a17da07c33557852f9dfa2bd44cc75737d)。版本、原文件名、字节数与摘要见 [下载清单](data/windows-downloads.json)。这些权重独立下载。
- RNNoise 许可见 [原文](data/native/RNNoise-LICENSE.txt)，构建信息见 [rnnoise-build.json](data/native/rnnoise-build.json)。GTCRN 许可见 [原文](data/denoise/GTCRN-MIT.txt)。

## 历史组件兼容性参考（旧版独立 CPU 环境）

torch 2.10.0、torchaudio 2.10.0（BSD-3-Clause）、numpy 2.5.4（BSD-3-Clause）、
librosa 0.11.0（ISC）、scikit-learn 1.10.0（BSD-3-Clause）、onnxruntime 1.23.2（MIT）、
safetensors 0.6.2（Apache-2.0）、tokenizers 0.21.4（Apache-2.0）、
huggingface_hub 0.36.2（Apache-2.0）、transformers（Apache-2.0）、
protobuf 7.37.0（BSD-3-Clause）、regex 2026.12.10（Apache-2.0）、
pyyaml 6.0.3（MIT）、tqdm 4.70.2（MPL-2.0 / MIT）、requests 2.34.2（Apache-2.0）、
jinja2 3.1.6（BSD-3-Clause）、markupsafe 3.0.3（BSD-3-Clause）、
filelock 4.3.3（Unlicense）、pluggy 1.7.0（MIT）、packaging 26.4（Apache-2.0 / BSD）

## 兼容性参考（可选 DirectML 组件）

torch 2.4.1、torchaudio 2.4.1、torchvision 0.19.1（BSD-3-Clause）、
torch-directml 0.2.5.dev240914（MIT）、numpy 1.26.4、pillow 13.0.0（MIT-CMU）、
filelock 4.6.1、markupsafe 3.0.4，其余同上。

## 模型

| 名称 | 许可 | 来源说明 |
| --- | --- | --- |
| HuBERT base | 按上游模型声明 | 内容特征提取（`assets/hubert_base`） |
| RMVPE | 按上游模型声明 | 音高提取（`assets/rmvpe`） |
| GTCRN | MIT | 降噪 ONNX 模型（`data/denoise/gtcrn.onnx`），见 `data/denoise/GTCRN-MIT.txt` |
| RNNoise | BSD-3-Clause | 原生降噪库（`data/native/rnnoise.dll`） |
| RVC 音色权重 | 各作者保留权利 | `data/models/*.pth` **不在本仓库分发范围内** |

## 新版界面与音色资料

声渡工作台、声波标识和音色抽象配图按项目 MIT 许可提供。界面使用本机系统字体。[Lucide 图标许可](data/ui/Lucide-LICENSE.txt) 单独保留。

[音色资料](data/voice-metadata.json) 保留旧模型的身份与文件校验信息，用于识别用户已有的本机文件。原始归档名仅作为来源线索。未核实授权的旧音色权重、参考音频、个人录音和试听文件均不随公开版分发。

## X-VC 参考录音转换组件

Built with glm-4.

此组件按需安装。声渡会从各发布方下载[固定版本的源码与模型](data/xvc-provenance.json)。用户添加的参考音频和 RVC 模型适用原始素材的使用条件，声渡的代码许可不会改变这些条件。请只导入可信且获得授权的素材。

- X-VC 代码：MIT，Copyright (c) 2026 Jerrister Zheng；固定源码 `b11679abce9ab381263dafdf18c3478b9e8e8e70`。原许可全文见 `data/third-party/X-VC-MIT.txt`。
- X-VC 发布模型：固定版本 `9e54747d8c4d1ef544b903e2300a4ba040dcc126`，其[原始模型卡](https://huggingface.co/chenxie95/X-VC/blob/9e54747d8c4d1ef544b903e2300a4ba040dcc126/README.md)标记为 MIT。其内嵌的 GLM 参数来源仍需保留以下独立条款。
- GLM-4-Voice tokenizer 内嵌参数：自定义 glm-4-voice 参数许可，商用登记、协议随附和署名等要求以[固定版本原文](https://huggingface.co/zai-org/glm-4-voice-tokenizer/blob/a5f2404e63c84e92f5238908e1706316324ebafa/LICENSE)为准。完整副本见 `data/third-party/GLM4-Voice-Parameters-LICENSE.txt`。未将其重新标记为 MIT。
- ERes2Net：来自 [3D-Speaker / ModelScope 官方模型](https://modelscope.cn/models/iic/speech_eres2net_sv_en_voxceleb_16k)，固定 `fc341bb386377fe12a6ef8f1a67deeceb3f24483`，模型卡 Apache-2.0。
- SAC、HF Whisper、Descript 派生代码保留上游 Apache-2.0 归属。SoXR 及其 Python 包含 LGPL-2.1-or-later 组件，二进制再分发需一并遵循原许可。

这些模型与独立环境在本地单独下载，不属于项目主代码 MIT 许可的重新授权范围。完整实时游戏、主观真人听感和所有设备兼容性尚未验收。

## 本地说话人分离和声纹核对

- [VoxLock Multi-talker bilingual ONNX](https://huggingface.co/cci497/voxlock-multitalker-bilingual-onnx/tree/7419f8123e4b0bff6e14765929bec27ddefea940) 由 cci497 发布。采用 crowd6 v2 的 `enroll.onnx` 和 `chunk_int8.onnx`，上游标注 Apache-2.0。该模型在 [VoxLock](https://github.com/arbazsiddiqui/voxlock) 及 [REAL-TSE WeSep](https://github.com/REAL-TSE/wesep-real-tse) 基线上训练。保留 Arbaz Siddiqui 和 Ke Zhang 的[归属声明](data/third-party/VoxLock-NOTICE.txt)与[许可全文](data/third-party/VoxLock-Apache-2.0.txt)。本项目自行实现流式窗口、增益、声纹核对和设备衔接，未引入上游示例录音或网页包。
- [3D-Speaker CAM++ 中文英文高级模型](https://www.modelscope.cn/models/iic/speech_campplus_sv_zh_en_16k-common_advanced/summary) 的模型卡列出 Apache-2.0。使用 [sherpa-onnx 提供的 ONNX 导出](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models)。三个文件的名称、大小、固定下载来源和 SHA-256 均见 [speaker_assets.py](src/voice_studio/speaker_assets.py)。模型独立安装，不随源码分发。
- 独立运行目录使用 [ONNX Runtime](https://github.com/microsoft/onnxruntime) 1.32.0（MIT）、[FlatBuffers](https://github.com/google/flatbuffers) 26.12.11（Apache-2.0）及 [Protobuf](https://github.com/protocolbuffers/protobuf) 7.37.1（BSD-3-Clause）。版本与轮子摘要在 [requirements-speaker-focus.txt](scripts/requirements-speaker-focus.txt) 中。再分发二进制时请同时保留安装包所含的许可证和第三方声明。
- 本地验证使用 [THCHS-30](https://www.openslr.org/18/)（Dong Wang、Xuewei Zhang、Zhiyong Zhang）及 [AISHELL-1](https://www.openslr.org/33/)（Hui Bu 等）普通话语料。两者的 OpenSLR 页面列出 Apache-2.0。验证包括裁剪、调节电平、模拟室内混响、合成多人混合语音、分离和变声。原始语料、听音片段、试验声纹与评测用识别模型均不随源码分发。
- 仅用于本机非商业对照评测的 [NISQA 和 NISQA-TTS](https://github.com/gabrielmittag/NISQA) 由 Gabriel Mittag 等开发。使用 [OpenVoiceOS 导出的 ONNX 权重](https://huggingface.co/OpenVoiceOS-Model-Exports/nisqa-onnx/tree/7e5953d149b89234cb0f6b5b8ee471e81052c850)，权重许可为 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)。字错误统计使用 [中文 Paraformer 的 sherpa-onnx 导出](https://huggingface.co/csukuangfj/sherpa-onnx-paraformer-zh-2023-09-14/tree/def027084691107096b5ebba69785756d63de6c5)。这些评测模型均未打包进应用，实时变声和声纹录入不依赖它们。

## 音频驱动

旧版独立虚拟麦驱动与 [VB-CABLE](https://vb-audio.com/Cable/) 均未随仓库分发。使用者按需通过厂商渠道取得驱动并遵守各自条款。

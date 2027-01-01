# 参与声渡开发

感谢你帮助改进声渡。复现设备问题、测试不同口音、修订使用说明和提交代码都很有价值。

## 反馈问题

先搜索 [现有问题](https://github.com/suos7909-cell/SonaFerry/issues)。新报告请给出版本、Windows 版本、CPU、显卡与驱动、麦克风和输出类型、操作步骤、预期与实际结果。音频断续时请说明是否开启耳返、降噪和「只听我说」，以及关闭它们后有何变化。延迟或电流声问题还请写明使用 RVC 还是参考录音，所选档位、实际块长、处理耗时、缺音次数和 50 / 60 Hz 开关状态。默认用文字描述即可。

## 开发与测试

1. Fork 仓库，基于 main 新建分支。建议使用 Windows x64 和 Python 3.12。
2. 在根目录按 [Windows 指南](docs/WINDOWS.md) 准备运行环境。开发时使用 `.\SonaFerry.cmd` 打开工作台。
3. 每个 PR 聚焦一个问题，为改动补充测试。修改工作台 HTML、CSS、JS 后更新资源清单。

```powershell
.\SonaFerry.cmd --setup-only
.\.venv\Scripts\python.exe scripts\update_studio_assets.py
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

- 桌面交互位于 `src/voice_studio` 与 `data/ui`，推理引擎位于 `engine`，安装和诊断工具位于 `scripts`。
- 提交设备相关改动时，请注明是否真的切换了设备、是否恢复成功。提交音质改动时请分别说明处理时间、完整延迟与主观听感。
- 请勿上传私人录音、声纹、设置、模型权重或含个人信息的日志。提交第三方素材前请附原始来源和明确许可，并更新 [第三方声明](THIRD_PARTY_NOTICES.md)。
- 提交原创代码代表你同意按项目 [MIT 许可](LICENSE) 贡献。请在 PR 中列出验证步骤、尚未验证的场景及可能的影响。

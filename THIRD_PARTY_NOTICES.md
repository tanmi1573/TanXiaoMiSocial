# 第三方项目致谢与许可说明

谭小迷社交器的微信数据库读取和语音转写依赖以下开源项目。感谢原作者和贡献者，相关代码、模型及运行库的权利归原作者所有。

| 项目 | 在本应用中的用途 | 许可及来源 |
| --- | --- | --- |
| [chenanhan230-del/WeChatMsg-4x](https://github.com/chenanhan230-del/WeChatMsg-4x) | 微信 4.x 账号定位、数据库读取及副本生成、聊天解析、语音库查询和导出适配 | GNU GPLv3，见包内 LICENSES/WeChatMsg-GPL-3.0.txt |
| [LC044/WeChatMsg](https://github.com/LC044/WeChatMsg) | WeChatMsg-4x 的上游项目 | GNU GPLv3，保留原项目来源和作者权利 |
| [FunAudioLLM/SenseVoice](https://github.com/FunAudioLLM/SenseVoice) | 语音识别模型 | 以原项目及模型页所附许可证为准 |
| [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | Windows CPU 上的 SenseVoice 离线推理 | Apache-2.0，见包内 LICENSES |
| [SenseVoice ONNX INT8 模型](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17) | 随便携包提供的模型和词表 | 保留模型转换者及上游来源 |
| [synodriver/pysilk](https://github.com/synodriver/pysilk) | silk-python，微信 SILK 语音解码 | BSD，见上游项目及包内许可文件 |
| [kn007/silk-v3-decoder](https://github.com/kn007/silk-v3-decoder) | silk-python 所依赖的 SILK 编解码实现来源 | 保留原项目及 SILK 组件各自许可 |
| [Qt for Python / PySide6](https://doc.qt.io/qtforpython-6/) | Windows 桌面界面与 Qt 运行库 | 适用 Qt/PySide6 的开源许可或相应商业许可 |
| [NumPy](https://numpy.org/) | 音频数组和重采样处理 | BSD 及随库附带的第三方许可 |
| [Zstandard Python bindings](https://github.com/indygreg/python-zstandard) | 微信消息正文解压 | 见包内运行库许可 |
| [PyCryptodome](https://www.pycryptodome.org/) | 数据库副本的密码学运算 | BSD 与公共领域组件，见上游说明 |
| [PyInstaller](https://pyinstaller.org/) | Windows 便携应用打包 | GPL 与其 bootloader 分发例外，见上游说明 |

## 本项目的整合修改

2026 年 12 月，本项目对上述模块进行了应用集成，增加了 PySide6 账号选择和读取任务管理、单账号数据库副本检查、语音媒体库同步、语音文字和时长解析、去重归档、增量追加、导出命名、SenseVoice 本地转写、转写缓存及失败状态说明。以上是整合与适配工作，微信底层读取和语音模型来自相应上游项目。

WeChatMsg-4x 读取代码的来源记录包含 ea4d3f295f767996883958cf88aa5f793cac4c75 及当时主分支中的 wx4 模块。具体来源和原版权信息保留在安装包的 third_party 说明及 LICENSES 中。

## 历史源码与当前应用

仓库中的历史源码已不再完整对应当前新版应用。新版调整了部分实现，并整合多个其他开发者的代码库与模型。目前仅发布打包应用，整合版源码暂不公开并保留在本地。GitHub 自动生成的源码下载仍是仓库历史代码。详见 [源码版本与发布状态](SOURCE_STATUS.md)。

## 发布范围与许可证

本次 GitHub 发布上传 Windows x64 应用包、运行依赖、离线模型、使用说明和许可文件，当前版项目源码保留在本机，不随本次发布上传。仓库早期已经公开的代码属于旧版，不能据此认定其完整对应本版应用。

WeChatMsg 衍生模块的 GNU GPLv3 要求继续适用。公开分发时需要按其许可证安排对应源码的获取方式。致谢和上游仓库链接不能代替本项目修改部分的源码提供义务。本说明不将未上传源码解释为获得了闭源分发授权。

语音识别在本机运行，音频不会发给云端。朋友圈在线 AI 摘要属于单独的可选功能，使用前由应用确认发送范围。



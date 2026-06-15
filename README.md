# Screen Recorder

一个轻量级 Windows 桌面录屏工具，基于 Python + MSS + imageio-ffmpeg 开发，支持系统音频录制。

## 功能特性

- **全屏录制** — 一键录制整个屏幕
- **区域录制** — 拖选任意矩形区域，录制时显示绿色边框标识范围
- **窗口录制** — 自动识别并录制指定窗口
- **系统音频录制** — 通过 WASAPI Loopback 捕获电脑播放的声音（非麦克风）
- **倒计时** — 1~10 秒可调倒计时
- **录制计时浮窗** — 右上角实时显示已录制时长
- **暂停/继续** — 录制中途可暂停
- **历史记录** — 查看历史录屏文件，支持双击播放、右键菜单

## 快速开始

### 直接运行（已打包）

下载 `dist/ScreenRecorder.exe`，双击运行即可，无需安装任何依赖。

### 从源码运行

```bash
pip install mss numpy imageio imageio-ffmpeg sounddevice cffi pycparser
python screen_recorder.py
```

## 依赖

| 库 | 用途 |
|---|---|
| `mss` | 跨平台屏幕截图 |
| `numpy` | 帧数据处理 |
| `imageio` + `imageio-ffmpeg` | 视频编码（H.264/MP4） |
| `sounddevice` | WASAPI Loopback 音频捕获 |
| `cffi` + `pycparser` | sounddevice 底层依赖 |
| `tkinter` | GUI 界面（Python 内置） |

## 构建 exe

```bash
pip install pyinstaller
pyinstaller --onefile --windowed --name "ScreenRecorder" \
  --hidden-import mss --hidden-import numpy \
  --hidden-import imageio_ffmpeg --hidden-import sounddevice \
  --hidden-import cffi --hidden-import pycparser \
  --copy-metadata imageio --copy-metadata imageio-ffmpeg \
  --copy-metadata numpy --copy-metadata mss \
  --copy-metadata sounddevice --copy-metadata cffi --copy-metadata pycparser \
  --add-data "path/to/ffmpeg.exe;imageio_ffmpeg/binaries" \
  screen_recorder.py
```

## 系统要求

- Windows 10/11
- 无需安装 Python（exe 版本）
- 录制系统音频需要支持 WASAPI Loopback 的声卡驱动

## License

MIT

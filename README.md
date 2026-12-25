# LUMIX S9 Live Studio (`S9 Live Lite`)

面向 **Panasonic LUMIX DC-S9 (FW 0210)** 的纯内存实验性实况照片（Live Photo）在线加载与 iPhone 无线传图静态站点。

> **免责声明**：本项目为非官方实验性工具，仅供个人研究与体验。模块仅在相机运行内存中加载（正常断电重启后恢复原厂固件状态），但任何非官方工具都存在不确定性，**使用前请务必备份存储卡内的重要素材**。

## 主要功能

- **浏览器 USB-C 在线加载**：使用电脑端 Chrome / Edge 通过 WebSerial 连接处于调试串口模式的 DC-S9，通过 USB-CDC 二进制直传 + LZ4 解压完成内存加载与 FNV-1a 校验。
- **双触发实况拍摄**：支持在机内菜单切换按住 `AF-ON` 或半按快门预录，全按快门拍摄 24MP 静态照片并配对动态片段。
- **拍照档 Open Gate 规格扩展**：支持在拍照档位调用 3.8K / 6K 3:2 Open Gate 录制，保留原厂相位对焦。
- **机内 OSD 菜单与后台传图**：按 `LUT + AF-ON` 呼出机内触摸/按键菜单，支持在取景状态下通过相机 5GHz Wi-Fi 后台无线传图。
- **iPhone 客户端配置**：基于 App Store 免费开源应用 `a-Shell mini` 运行，扫码完成初始化后可直接将 24MP Live Photo、独立照片或视频写入系统相册。

## 目录结构

- `index.html` — 电脑端 WebSerial 加载页与 iPhone 配置二维码
- `install.html` — iPhone 扫码落地页（唤起 `a-Shell mini` 完成初始化）
- `js/s9_webserial.js` — WebSerial 串口通信、USB-CDC 二进制直传与校验逻辑
- `js/qrcode.js` — 本地离线二维码生成模块
- `payload/` — 编译打包后的相机内存载荷与客户端运行包

## 本地预览

由于 WebSerial 需要安全上下文（`https://` 或 `http://localhost`），请勿直接双击打开 HTML 文件，可使用本地静态服务预览：

```bash
python -m http.server 8080
```

然后用 Chrome / Edge 访问 `http://localhost:8080/`。

## 托管方式

本仓库为纯静态站点，可直接免费部署至：
- **Cloudflare Pages / Netlify**（支持从私有仓库直接部署，自动分配 HTTPS）
- **GitHub Pages**（仓库转为公开后，在 `Settings → Pages` 选择 `main` 分支根目录即可启用）

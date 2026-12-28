# Open-Source Code (`src/`)

本目录按 MIT 协议开源 **VividGate** 的实况研究原型与伴侣工具源码，供开发者自由学习、查阅、修改与二次开发。

> **重要说明**：本目录中的实验原型代码**存在已知 Bug 与不完善之处**，仅供开发者研究学习与自行修改。如需稳定省心的日常拍摄体验，请直接使用个人持续维护版本 **[https://vividgate.cc](https://vividgate.cc/)**。

## 文件清单

| 文件 | 说明 |
| :--- | :--- |
| `s9_live_past.py` | 纯内存实况触发原型（`S9P4` 实验版，**存在已知 Bug 与场景限制**，供开发者研究学习与自行修改） |
| `s9_livephoto_pack.py` | 零重编码 Apple Live Photo 字节级封装工具（JPEG Apple MakerNote `0x0011` + QuickTime `moov/meta` + `mebx` 静态帧时间轨道） |
| `s9_a64.py` | 极简 ARM64 指令编码辅助脚本 |
| `s9_live_app.py` | VividGate Lite 配套 iPhone `a-Shell mini` 无线相册客户端源码（与仓库内 `payload/client.dat` 对应） |

此外，仓库根目录的 [`js/s9_webserial.js`](../js/s9_webserial.js) 同样为完整可读源码，公开展示了浏览器 WebSerial 纯内存加载流程与闪存/EEPROM 地址安全围栏机制。

## 免责声明

本目录所有代码均为第三方个人实验性研究内容，与松下电器产业株式会社（Panasonic / LUMIX®）及其他任何品牌方无任何关联。所有实验均基于运行内存（RAM），不包含任何原厂固件文件；使用或二次开发前请务必自行备份重要素材，风险自担。

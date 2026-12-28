# Early Open-Source Prototypes & Companion Code (`early-src/`)

本目录公开 **VividGate** 早期实况照片研究阶段的原始原型脚本与伴侣工具源码（MIT 协议开源），供摄影技术爱好者与开发者学习原理、自由查阅与二次实验。

> **重要说明**：`s9_live_past.py` 为最早期的实验原型（存在已知局限、边角情况与不稳定性），仅供技术原理参考，**不代表最新线上版本实现**。日常稳定使用请前往官方主页 **[https://vividgate.cc](https://vividgate.cc/)** 或使用根目录的 VividGate Lite 在线加载页。

## 文件清单

| 文件 | 说明 |
| :--- | :--- |
| `s9_live_past.py` | 早期纯内存实况触发原型（`S9P4` 历史实验版，已知存在局限与不稳定，供研究学习） |
| `s9_livephoto_pack.py` | 零重编码 Apple Live Photo 字节级封装工具（JPEG Apple MakerNote `0x0011` + QuickTime `moov/meta` + `mebx` 静态帧时间轨道） |
| `s9_a64.py` | 极简 ARM64 指令编码辅助脚本 |
| `s9_live_app.py` | VividGate Lite 配套 iPhone `a-Shell mini` 无线相册客户端源码（与仓库内 `payload/client.dat` 对应） |

此外，仓库根目录的 [`js/s9_webserial.js`](../js/s9_webserial.js) 同样为完整可读源码，公开展示了浏览器 WebSerial 纯内存加载流程与闪存/EEPROM 地址安全围栏机制。

## 免责声明

本目录所有代码均为第三方个人实验性研究内容，与松下电器产业株式会社（Panasonic / LUMIX®）及其他任何品牌方无任何关联。所有实验均基于运行内存（RAM），不包含任何原厂固件文件；使用或二次开发前请务必自行备份重要素材，风险自担。

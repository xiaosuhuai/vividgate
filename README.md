# VividGate · For LUMIX S9

> **全新官网已上线 → [https://vividgate.cc](https://vividgate.cc/)**  
> *风还在 —— 多年以后再点开，那天的光与风，依然在流动。VividGate，为松下 S9 增添无限可能。*

| 版本 | 入口 | 说明 |
| :--- | :--- | :--- |
| **VividGate（个人持续维护版本 · 推荐）** | **[https://vividgate.cc](https://vividgate.cc/)** | 作者个人持续维护与迭代的在线版本，网页直连十几秒启用，仅内存运行、关机还原；小红书 / 微信可免费领取激活码 |
| **VividGate Lite `v1.0-rc1`（开发者开源版本）** | [Netlify 直连](https://vividgate.netlify.app/) · [GitHub Pages](https://xiaosuhuai.github.io/vividgate/) | 开源版本，**存在已知 Bug 与不完善之处**，供开发者自由学习、修改与二次开发；源码见 [`src/`](./src/) |

---

## VividGate Lite `v1.0-rc1`（开发者开源版本）

适用于 **Panasonic LUMIX DC-S9（固件 2.1 / 内部版本 `0210`）** 的纯内存实验性机内增强与 24MP 实况照片（Live Photo）无线传图工具（by Suhuai）。

> 注意：开源版本存在已知 Bug 与场景限制，适合开发者研究学习与自行修改；追求稳定体验请直接使用个人持续维护版本 **[https://vividgate.cc](https://vividgate.cc/)**。

![VividGate Lite v1.0-rc1 四步工作流总览](./assets/guide/00_workflow_cover.png)

---

## 在线加载入口

- **个人持续维护版本（推荐）**：**[https://vividgate.cc](https://vividgate.cc/)**
- **开发者开源版本 · 线路 1（Netlify）**：https://vividgate.netlify.app/
- **开发者开源版本 · 线路 2（GitHub Pages）**：https://xiaosuhuai.github.io/vividgate/

---

## 使用前准备

| 物品 | 要求 | 说明 |
| :--- | :--- | :--- |
| **相机** | LUMIX DC-S9（FW `2.1` / `0210`） | 机身菜单「设置 → 版本显示」确认；加载前程序会自动校验指纹，版本不符会自动停止 |
| **电脑** | Windows / macOS + Chrome 或 Edge | 需支持 WebSerial 串口通信 |
| **数据线** | 支持数据传输的 USB-C 线 | 勿用纯充电线 |
| **手机** | iPhone + [a-Shell mini](https://apps.apple.com/app/a-shell-mini/id1543537943) | 从 App Store 免费下载，无需自行签名 |

---

## 图文上手教程（4 步）

### 第 1 步：开启临时调试串口并加载内存模块

1. **进入临时调试串口**（如果电脑已有 `COMx` 串口可直接跳到第 2 步）：
   - **先进入服务模式并连 USB**：相机先**关机**，同时按住 **`回放键（▶）+ AF-ON + 下方向键（↓）`** 拨动电源开机进入服务模式，然后**用 USB-C 数据线连接相机与电脑**（此时电脑会识别到服务模式设备 `04DA:2370`）；
   - **Windows 首次安装 Zadig 驱动（macOS / Linux 免驱可跳过）**：**务必在相机已进入服务模式、且 USB 已连着电脑的状态下**，再打开 [Zadig](https://zadig.akeo.ie/)（没连相机或未进服务模式时列表里不会出现设备）→ 点菜单 `Options → List All Devices` → 下拉选中 USB ID 为 **`04DA 2370`** 的相机设备 → 目标驱动选 **`WinUSB`** → 点击 `Install Driver` / `Replace Driver` 装一次即可（以后免再操作；**切勿**对后续串口 `04DA:FFFE` 使用 Zadig）；
   - **临时开启串口**：打开上方在线入口，点 **「① 临时开启调试串口」** 选中 `04DA:2370`（仅写内存 `0x9340=1`，不改动闪存）→ 提示完成后**保持相机开机，拔插一次 USB-C 线**，2 秒后电脑即识别出 `COMx` 串口。
2. **加载 VividGate Lite**：点击黄色按钮 **「② 连接 S9 并加载 VividGate Lite」** 选择 `COMx`（走浏览器 WebSerial，无需 Zadig），通过 USB-CDC 二进制直传 + LZ4 解压与 FNV-1a 校验通常数秒完成；看到完成提示后拔掉 USB 线（**保持相机开机**）。

![电脑端 WebSerial 加载页面与 iPhone 配置二维码](./assets/guide/01_web_activator.png)

---

### 第 2 步：呼出机内控制中心并开启 Wi-Fi

同时按下机身 **`LUT + AF-ON`** 键呼出 960×640 原生触控菜单（支持触屏点选与方向键操作）：

![S9 机内四栏控制中心](./assets/guide/02_osd_menu_grid.png)

- **实况栏**：支持切换 **按住 `AF-ON`** 或 **半按快门** 预录，双击 `AF-ON` 快速切换实况总开关，未拍松手可自动清理临时片段，机身红键保留给原厂录视频；
- **视频栏**：拍照档下可直接切换 **3.8K OG 30p（MP4 Lite）** 或 **6K OG 30p（高画质）**，保留原厂相位对焦；
  - **推荐拍摄格式**：日常拍实况**最推荐 `JPG + 3.8K MP4 (Lite)`**——3:2 全画幅、体积小、写卡快、5GHz Wi-Fi 传输约 1.5–2 秒即可入库，且兼容 V30/V60/V90 各类存储卡；追求更高视频画质且使用高速卡时可切换 `6K OG 30p`；
- **Wi-Fi 栏**：点击 **「开启相机 Wi-Fi」**（约 3 秒），页面底部说明栏会直接显示 5GHz 热点的名称与密码。

---

### 第 3 步：iPhone 首次扫码配置客户端（仅首次需要）

1. 先在 App Store 免费下载 **[a-Shell mini](https://apps.apple.com/app/a-shell-mini/id1543537943)**；
2. 用 iPhone **原生相机**扫描电脑网页右侧二维码，进入配置页后点击 **「配置并启动 VividGate Lite」** 并在弹窗点「打开」；
3. 首次进入时请允许 **「本地网络」** 与 **「添加照片」** 权限。初始化完成后默认开启「启动自动进入相册」，之后直接点开桌面 `a-Shell mini` 图标即可进入。

<p align="center">
  <img src="./assets/guide/03_iphone_setup.png" alt="iPhone 扫码配置落地页" width="380">
</p>

---

### 第 4 步：无线预览并保存 24MP 实况到相册

1. iPhone 连接相机 Wi-Fi 栏显示的 5GHz 热点，点开桌面 **a-Shell mini** 即可自动发现相机；
2. 支持按「全部 / 实况 / 视频 / 照片」筛选与多选批量入库，点开任意项目可自由选择 **存为 24MP 实况 Live Photo**、**仅存 24MP 照片** 或 **仅存原视频**（5GHz 环境下实测约 10–15 MB/s，具体受信号与存储卡影响）；
3. 打开右上角 **自动传** 后，拍完可实时推送并按所选类型自动存入 iPhone 系统相册。

<p align="center">
  <img src="./assets/guide/04_iphone_gallery.png" alt="iPhone 无线传图相册界面" width="420">
</p>

---

## 更新日志

### `v1.0-rc1`（2026-12-26）
- **6K Open Gate 稳定性大幅提升**：修复 6K 实况预录取消及连续拍摄时偶发卡死/无限录制问题，连续高码率 6K 实况与中途取消均已实测稳定；
- **拍摄绝对优先 + 断点续传**：手机后台自动传大体积 6K 视频期间随时半按/抓拍，相机可毫秒级暂停传图优先保障拍摄，手机端支持 HTTP 206 断点续传并在拍摄停歇后自动补传入库；
- **彻底修复 iPhone 入库卡 95% / 界面假死**：改用无锁临时目录清理与单遍快速封装，连续批量传输 1 GB+ 实况顺滑不卡顿；
- **手机端新增软件内一键更新**：iPhone 客户端设置页新增「检查客户端更新」，后续升级直接 App 内一键热更新，无需重复扫码配置；
- **完善新手驱动与操作指引**：补充 Windows 首次使用 Zadig 的准确先后顺序（需先让相机进服务模式并用 USB-C 连接电脑，再打开 Zadig 安装 `04DA:2370` 的 `WinUSB` 驱动）。

> **旧版升级方式**：电脑端刷新本网页重新加载一次相机内存模块；iPhone 端打开 App 点击右上角 **「设置 → 检查客户端更新」**（旧版若无该按钮，重新扫码配置一次即可，后续永久支持一键内更新）。

---

## 常见问题

- **为什么 v1.0-rc1 目前只考虑纯内存加载，暂不做开机持久化？** 现阶段以安全稳妥为先——纯内存方式不改动机身固件闪存，正常关机断电重启即可恢复原厂状态，便于在早期版本收集反馈、持续打磨稳定性；后续待各模块在更多场景下充分验证稳定后，再考虑推出持久化方案。
- **浏览器串口弹窗为空 / Windows 需要装 Zadig 吗？**
  - **步骤 ②（串口加载，`04DA:FFFE` / `COMx`）**：不需要 Zadig，Windows 10/11 原生自带 `usbser` 驱动，**切勿**对 `04DA:FFFE` 运行 Zadig；
  - **步骤 ①（首次把原厂 S9 服务模式 `04DA:2370` 临时切出串口）**：macOS / Linux 免驱直连；Windows 首次使用前，**必须先让相机按住「回放 + AF-ON + 下方向键」开机进入服务模式，并用 USB-C 连接电脑，再打开 [Zadig](https://zadig.akeo.ie/)**（`Options → List All Devices`）选中 `04DA:2370` 安装一次 `WinUSB` 驱动（装一次后续免再操作）。
- **iPhone 连不上或无法存入相册？** 请在 iPhone「设置 → 隐私与安全性」检查 `a-Shell mini` 的「本地网络」与「照片」权限是否已开启。

---

## 开源代码与协议

- **浏览器纯内存加载器**：[`js/s9_webserial.js`](./js/s9_webserial.js)（公开完整 WebSerial 通信逻辑与只写运行内存安全校验）
- **实况研究与伴侣源码**：[`src/`](./src/)（包含 `S9P4` 实况原型、Apple Live Photo 零重编码封装器、ARM64 编码辅助脚本及 iPhone `a-Shell` 客户端源码，**存在已知 Bug**，按 MIT 协议开放给开发者自由学习与修改）
- **开源协议**：[MIT License](./LICENSE)

---

## 交流与反馈

- **官方主页**：[https://vividgate.cc](https://vividgate.cc/)
- **小红书主页**：[https://xhslink.com/o/6zdVQlHtldb](https://xhslink.com/o/6zdVQlHtldb)
- **微信联系**：`Aqshaluo888`（添加时建议备注 `VividGate` 或 `S9`）
- **问题与建议**：欢迎在本仓库提交 [Issue](https://github.com/xiaosuhuai/vividgate/issues)

---

## 重要说明与免责声明

- 本项目为非官方实验性工具，与松下（Panasonic / LUMIX）无任何关联。
- 所有模块仅加载在运行内存中，不改动固件闪存，正常断电重启后恢复原厂状态。
- 非官方工具仍存在不确定性，**使用前请务必先备份存储卡内的重要素材**，使用风险由使用者自行承担。

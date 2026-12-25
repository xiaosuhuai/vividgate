# VividGate Lite `v1`

适用于 **Panasonic LUMIX DC-S9（固件 2.1 / 内部版本 `0210`）** 的纯内存实验性机内增强与 24MP 实况照片（Live Photo）无线传图工具（by Suhuai）。

> 如果这个免费工具对你有帮助，欢迎先点击页面右上角的 **⭐ Star** 支持后续维护与功能更新，后续版本动态也会第一时间同步在本仓库。

![VividGate Lite v1 四步工作流总览](./assets/guide/00_workflow_cover.png)

---

## 在线加载入口

> 请使用电脑端 **Google Chrome** 或 **Microsoft Edge** 打开以下任意线路（支持电脑 USB-C 加载与 iPhone 扫码配置）：

- **线路 1（国内直连推荐 · Netlify）**：https://vividgate.netlify.app/
- **线路 2（GitHub Pages 备用）**：https://xiaosuhuai.github.io/vividgate/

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
   - 相机先**关机**，同时按住 **`回放键（▶）+ AF-ON + 下方向键（↓）`** 拨动电源开机，USB-C 连电脑后识别为服务模式 `04DA:2370`；
   - **驱动说明**：macOS / Linux 免驱直连；**Windows 仅首次需要**用 [Zadig](https://zadig.akeo.ie/)（`Options → List All Devices`）为 `04DA:2370` 安装一次 `WinUSB` 驱动（切勿修改后续 `04DA:FFFE` 的系统自带 `usbser` 驱动）；
   - 打开上方在线入口，点 **「① 临时开启调试串口」** 选中 `04DA:2370`（仅写内存 `0x9340=1`，不改动闪存）→ 提示完成后**保持相机开机，拔插一次 USB-C 线**，2 秒后电脑即识别出 `COMx` 串口。
2. **加载 VividGate Lite**：点击黄色按钮 **「② 连接 S9 并加载 VividGate Lite」** 选择 `COMx`（走浏览器 WebSerial，无需 Zadig），通过 USB-CDC 二进制直传 + LZ4 解压与 FNV-1a 校验通常数秒完成；看到完成提示后拔掉 USB 线（**保持相机开机**）。

![电脑端 WebSerial 加载页面与 iPhone 配置二维码](./assets/guide/01_web_activator.png)

---

### 第 2 步：呼出机内控制中心并开启 Wi-Fi

同时按下机身 **`LUT + AF-ON`** 键呼出 960×640 原生触控菜单（支持触屏点选与方向键操作）：

![S9 机内四栏控制中心](./assets/guide/02_osd_menu_grid.png)

- **实况栏**：支持切换 **按住 `AF-ON`** 或 **半按快门** 预录，双击 `AF-ON` 快速切换实况总开关，未拍松手可自动清理临时片段，机身红键保留给原厂录视频；
- **视频栏**：拍照档下可直接切换 **3.8K OG 30p（轻量）** 或 **6K OG 30p（高画质）**，保留原厂相位对焦；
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

## 常见问题

- **为什么 v1 目前只考虑纯内存加载，暂不做开机持久化？** 现阶段以安全稳妥为先——纯内存方式不改动机身固件闪存，正常关机断电重启即可恢复原厂状态，便于在早期版本收集反馈、持续打磨稳定性；后续待各模块在更多场景下充分验证稳定后，再考虑推出持久化方案。
- **浏览器串口弹窗为空 / Windows 需要装 Zadig 吗？**
  - **步骤 ②（串口加载，`04DA:FFFE` / `COMx`）**：不需要 Zadig，Windows 10/11 原生自带 `usbser` 驱动，**切勿**对 `04DA:FFFE` 运行 Zadig；
  - **步骤 ①（首次把原厂 S9 服务模式 `04DA:2370` 临时切出串口）**：macOS / Linux 免驱直连；Windows 首次需要用 [Zadig](https://zadig.akeo.ie/) 给 `04DA:2370` 装一次 `WinUSB` 驱动（装一次后续免再操作）。
- **iPhone 连不上或无法存入相册？** 请在 iPhone「设置 → 隐私与安全性」检查 `a-Shell mini` 的「本地网络」与「照片」权限是否已开启。

---

## 交流与反馈

- **微信联系**：`Aqshaluo888`（添加时建议备注 `VividGate` 或 `S9`）
- **问题与建议**：欢迎在本仓库提交 [Issue](https://github.com/xiaosuhuai/vividgate/issues)

---

## 重要说明与免责声明

- 本项目为非官方实验性工具，与松下（Panasonic / LUMIX）无任何关联。
- 所有模块仅加载在运行内存中，不改动固件闪存，正常断电重启后恢复原厂状态。
- 非官方工具仍存在不确定性，**使用前请务必先备份存储卡内的重要素材**，使用风险由使用者自行承担。

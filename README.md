# VividGate Lite `v1`

适用于 **Panasonic LUMIX DC-S9 (FW 2.1 / 0210)** 的纯内存实验性机内增强与 24MP 实况照片（Live Photo）无线传图工具（by Suhuai）。

> 如果这个免费工具对你有帮助，欢迎先点击页面右上角的 **⭐ Star** 支持后续维护与新功能更新，版本动态也会第一时间同步在此仓库。

---

## 在线加载入口

> 请使用电脑端 **Google Chrome** 或 **Microsoft Edge** 打开以下任意线路（支持电脑 USB-C 加载与 iPhone 扫码配置）：

- **线路 1（国内直连推荐 · Netlify）**：*待绑定 Netlify 后填入 `https://xxx.netlify.app`*
- **线路 2（GitHub Pages）**：https://xiaosuhuai.github.io/vividgate/

---

## 核心功能

- **USB-C 浏览器加载**：基于 WebSerial 与 USB-CDC 二进制直传 + LZ4 解压，通常数秒即可完成内存加载与 FNV-1a 校验。
- **双触发 24MP 实况拍摄**：支持在机内菜单切换按住 `AF-ON` 或半按快门预录，全按快门定格 2400 万像素封面照片并配对动态片段，未拍松手可自动清理临时录像。
- **拍照档 Open Gate 规格扩展**：在拍照档位支持调用 3.8K / 6K 3:2 Open Gate 录制，保留原厂相位对焦。
- **机内触摸 / 按键控制中心**：按 `LUT + AF-ON` 呼出机内 OSD 菜单，方便切换实况模式、Open Gate 规格与相机 5GHz Wi-Fi 热点。
- **iPhone 扫码直配入库**：基于 App Store 免费开源应用 `a-Shell mini` 运行，扫码初始化后可在相册视图中浏览原片，并将 24MP Live Photo、独立照片或视频写入 iOS 系统相册（5GHz 环境下实测约 10–15 MB/s，具体受信号与存储卡影响）。

---

## 快速上手（3 步）

1. **确认固件与连接电脑**：确认 S9 机身固件为 `2.1`（内部版本 `0210`）并处于调试串口模式，用 USB-C 数据线连上电脑，在 Chrome / Edge 打开上方在线加载入口点击加载；
2. **iPhone 扫码配置**：在 App Store 免费下载 `a-Shell mini`，用 iPhone 原生相机扫描网页右侧二维码 → 点击「配置并启动 VividGate Lite」完成初始化；
3. **开启 Wi-Fi 开始传图**：拔掉 USB 线，按相机 `LUT + AF-ON` 打开菜单开启相机 Wi-Fi，iPhone 连入热点后直接点开 `a-Shell mini` 即可浏览并保存 24MP 实况照片。

---

## 交流与反馈

- **微信**：`Aqshaluo888`（添加时建议备注 `VividGate` 或 `S9`）
- **问题与建议**：欢迎在本仓库提交 Issue

---

## 重要说明与免责声明

- 本项目为非官方实验性工具，与松下（Panasonic / LUMIX）无任何关联。
- 所有模块仅加载在相机运行内存中，不写入固件闪存，正常断电重启后恢复原厂状态。
- 非官方工具仍存在不确定性，**使用前请务必先备份存储卡内的重要素材**，使用风险由使用者自行承担。

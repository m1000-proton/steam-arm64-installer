# Steam ARM64 Public Beta Installer

在 ARM64 Linux 桌面上安装或卸载 Valve 原生 **Steam ARM64 Public Beta** 的一键脚本。脚本直接使用 Valve 官方更新清单和 CDN，校验每个下载包的 SHA-256 与大小，不包含 Steam 客户端二进制，也不包含任何机器、用户或主机特定信息。

## 快速使用

推荐先关闭 Steam，然后以当前桌面用户执行：

```bash
git clone https://github.com/m1000-proton/steam-arm64-installer.git
cd steam-arm64-installer
./steam-install-linux-aarch64
```

如果已经配置 GitHub SSH key，也可以使用：

```bash
git clone git@github.com:m1000-proton/steam-arm64-installer.git
cd steam-arm64-installer
./steam-install-linux-aarch64
```

脚本默认执行 `install`，直接运行即可。安装完成后可从桌面菜单启动 Steam，或执行：

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/Steam/steamrtarm64/steam" \
    -disablelauncherservice
```

首次启动时 Steam bootstrapper 会根据已经 staged 的 Public Beta manifest 完成客户端更新。

## 安装为系统命令

克隆仓库后，可以把命令和实现安装到系统目录：

```bash
sudo install -Dm755 steam-install-linux-aarch64 \
    /usr/local/bin/steam-install-linux-aarch64
sudo install -Dm755 steam-install-linux-aarch64.py \
    /usr/local/lib/steam-arm64-installer/steam-install-linux-aarch64.py
sudo install -Dm644 steam.svg \
    /usr/local/lib/steam-arm64-installer/steam.svg
```

之后任意桌面用户都可以执行：

```bash
steam-install-linux-aarch64
```

以 root 执行时，包装脚本会自动选择唯一的活动 X11/Wayland 桌面用户：

```bash
sudo steam-install-linux-aarch64
```

如果有多个活动图形用户或无法自动确定用户，请显式切换用户执行：

```bash
sudo -u <desktop-user> /usr/local/bin/steam-install-linux-aarch64
```

也可以通过 `STEAM_USER` 指定：

```bash
sudo env STEAM_USER=<desktop-user> steam-install-linux-aarch64
```

## 卸载

使用与安装相同的入口执行 `uninstall`：

```bash
./steam-install-linux-aarch64 uninstall
```

安装为系统命令后：

```bash
steam-install-linux-aarch64 uninstall
```

卸载会删除安装器管理的客户端运行时、staged packages、桌面入口、图标、兼容 symlink 和安装收据，同时保留：

- `config/`
- `steamapps/`
- `userdata/`
- `$HOME/.steam/` 下由其他程序创建的内容
- 下载缓存 `~/.cache/steam-arm64-install`

确认不再需要缓存时，可手动删除：

```bash
rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/steam-arm64-install"
```

## 运行条件

- 原生 `aarch64` / `arm64` Linux 系统
- Python 3.9 或更新版本
- 可访问 Valve 官方更新服务 `https://client-update.steamstatic.com`
- 系统已有 `libvpx.so.6`，或已有 `libvpx.so.9` 供脚本创建兼容链接
- 一个 X11/Wayland 桌面会话（用于生成桌面菜单入口和图标）
- root 自动选择桌面用户时需要 `loginctl` 和 `runuser`

安装前必须退出目标用户的 Steam。检测到 Steam 正在运行时脚本会安全退出，并提示先关闭 Steam。

## 可选环境变量

| 变量 | 说明 |
| --- | --- |
| `STEAM_USER` | root 运行时指定目标桌面用户 |
| `STEAMROOT` | 自定义 Steam 根目录，默认 `${XDG_DATA_HOME:-$HOME/.local/share}/Steam`；主要用于隔离测试 |
| `STEAM_DOWNLOAD_DIR` | 下载缓存目录，默认 `${XDG_CACHE_HOME:-$HOME/.cache}/steam-arm64-install` |
| `XDG_DATA_HOME` | XDG 数据目录，用于 Steam、桌面入口和图标 |
| `XDG_CACHE_HOME` | XDG 缓存目录 |
| `STEAM_INSTALL_ALLOW_RUNNING=1` | 跳过默认 Steam 运行检查，不建议在正常升级时使用 |

## 脚本执行内容

1. 检查当前机器是否为 ARM64，并校验安装路径安全性。
2. 从 Valve 获取 `steam_client_publicbeta_linuxarm64` 最新清单。
3. 下载或复用缓存，逐包校验大小和 SHA-256；断线时保留并续传 `.part` 文件。
4. 安全解压 3 个 bootstrap seed 包，并将全部 bootstrap 包 stage 到 `Steam/package/`。
5. 写入 `package/beta = publicbeta`，生成 `.steam/{steam,root,sdkarm64}` symlink。
6. 为 `steamrtarm32` 创建指向 ARM64 `gldriverquery` / `vulkandriverquery` 的兼容链接。
7. 设置目标用户文件权限和可执行位，安装桌面入口与图标。
8. 写入卸载收据，卸载时按收据删除安装器拥有的文件。

默认安装位置：

```text
${XDG_DATA_HOME:-$HOME/.local/share}/Steam/
├── steamrtarm64/
├── steamrt64/
├── linuxarm64/
├── steamrtarm32/
├── package/
│   ├── beta
│   └── steam_client_publicbeta_linuxarm64
└── ...

$HOME/.local/share/applications/steam.desktop
$HOME/.local/share/icons/hicolor/scalable/apps/steam.svg
$HOME/.steam/{steam,root,sdkarm64}
```

下载缓存默认位于：

```text
$HOME/.cache/steam-arm64-install/
```

当前 Public Beta 缓存约 565 MiB，安装后的 Steam 目录约 1 GiB。

## 常见问题

**提示 `Steam is running for the target user`**

先完全退出目标用户的 Steam 再重新执行。脚本默认不会在客户端运行时覆盖文件；`STEAM_INSTALL_ALLOW_RUNNING=1` 仅用于明确了解风险的调试场景。

**提示 `Cannot determine a unique active desktop user`**

root 无法确定唯一的 X11/Wayland 用户。直接以该桌面用户运行，或使用：

```bash
sudo -u <desktop-user> /usr/local/bin/steam-install-linux-aarch64
```

**提示 `neither libvpx.so.6 nor libvpx.so.9 was found`**

安装系统的 libvpx 包，或把包含 `libvpx.so.9` 的目录加入 `LD_LIBRARY_PATH` 后重试。

**下载很慢或中途断开**

直接重新执行同一条命令，脚本会复用已有缓存并继续未完成的 `.part` 下载；下载目录由 `STEAM_DOWNLOAD_DIR` 控制。

## 验证

- 已在 M1000 ARM64 Linux 桌面环境验证。
- 已使用临时独立系统用户和完全隔离的 HOME/XDG/Steam 根目录完成端到端安装测试。
- 验证结果：Public Beta manifest `1798075442`、22 个 bootstrap 包、3 个 seed 包、6,172 个运行时文件。
- 已验证重复安装幂等、卸载保留游戏与用户数据、下载续传、校验失败处理和 ZIP 路径逃逸防护。

## 说明

- 本仓库只包含安装脚本、包装脚本和桌面图标；Steam 客户端文件由脚本从 Valve 官方 CDN 下载。
- `steam.svg` 仅用于桌面菜单图标。Steam 和 Valve 是其各自权利人的商标。
- 本项目没有内置遥测，不会上传机器信息、用户名或安装统计。

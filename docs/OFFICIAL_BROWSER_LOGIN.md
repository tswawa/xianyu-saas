# 官方浏览器扫码辅助服务（可选）

v0.5.0 保留原有 HTTP 官方扫码流程，未安装辅助服务的普通部署无需额外浏览器依赖。API 使用 `SAAS_LOGIN_TRANSPORT=auto`，发现权限正确的私有 Unix socket 时复用独立浏览器服务；没有 socket 时使用 HTTP 流程。已连接但异常的辅助服务不会被静默绕过。可以明确设置 `http` 或 `browser`；后者在服务未配置时直接报错，不循环重试。

部分账号或出口需要在官方正常浏览器中完成安全验证。辅助服务源码位于 `backend/auth_browser/`，需独立安装和配置，不会因普通文件更新自动安装 Chrome、降低 API 服务限制或开启公网远程桌面。HTTP 流程被平台要求浏览器验证时，不能保证所有账号无需人工处理，更不能绕过人脸、滑块或风控。

## Ubuntu 配置

以下为维护者按实际安装目录配置的可选流程，普通文件更新不自动执行：

1. 安装发行版提供的 `Xvfb`、`xauth`、浏览器所需的系统库，以及官方 Google Chrome 或发行版 Chromium。浏览器必须能以普通服务用户、启用沙箱正常运行，不添加 `--no-sandbox`。
2. 使用独立虚拟环境安装固定依赖 `playwright==1.58.2`。该环境仅控制浏览器，不替换 API 或 Worker 的 Python 依赖。
3. 将 `backend/auth_browser/` 放入辅助服务的 Python 模块目录，并设置环境文件；示例单元在 `deploy/systemd/xianyu-saas-browser.service`。单元中的代码、解释器、用户和数据路径应按实际部署核对。
4. `PYTHONPATH` 指向含 `auth_browser` 的目录，`SAAS_AUTH_BROWSER_STATE` 指向仅服务用户可访问的私有状态目录，`SAAS_BROWSER_LOGIN_SOCKET` 在 API 和辅助服务中必须指向同一 socket。目录权限 0700，socket 权限 0600，用户归属需一致。
5. 可设置 `SAAS_AUTH_BROWSER_EXECUTABLE` 指定浏览器绝对路径；未设置时按系统 `google-chrome`、`chromium` 查找。`Xvfb` 和 `xauth` 由系统安装。
6. 辅助服务独立于 API 运行；保留 API 的命名空间和提权限制，只在浏览器辅助进程所需边界配置 Chrome 沙箱。不要把浏览器调试端口、socket 或登录状态目录开放公网。

服务只允许固定官方扫码、明确的保持登录选择和验证图像读取，不提供任意 URL、脚本或命令执行入口。二维码状态检查不少于约五秒，授权完成或过期后关闭浏览器并清理临时 profile。

## Docker 边界

默认镜像不携带 GUI 浏览器或降低容器沙箱限制，继续使用 HTTP 流程。需要普通浏览器验证的部署，应由维护者另外配置受限的辅助进程及私有 socket 挂载，核对服务 UID、数据目录和宿主机 Chrome 沙箱；本版本不自动创建特权浏览器容器，也不承诺任意宿主机已具备该条件。

不要将 Cookie、完整授权响应、验证码、人脸页面、浏览器 profile、业务数据库或签名私钥放入代码目录或分发包。仅本地 UI 的 100% 缩放记录属于浏览器偏好，不应随安装包分发。

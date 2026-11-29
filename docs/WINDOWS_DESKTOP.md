# Windows 本机独立版

Windows 10 / 11 64 位。EXE 内置 API、任务调度与 Worker，业务在本机运行，不依赖云服务器、Docker、WSL、Node 或另外安装 Python。

## 使用

1. 双击 `XianyuSaaS.exe`，程序自动启动本地服务并在默认浏览器打开原工作台。
2. 首次使用时，在页面创建自己的管理员账号，然后扫码接入店铺。
3. 关闭浏览器页面不停止自动客服。程序驻留系统托盘，可从托盘重新打开工作台；选择“退出”才关闭本机服务和 Worker。
4. 同一个数据目录只启动一个实例，再次双击会打开已有工作台。

当前为本机构建预览，尚未作为 GitHub 正式 Windows 安装包发布。EXE 未做 Windows Authenticode 代码签名；网页自动安装更新暂不用于 Windows，更新时退出托盘程序并替换 EXE 即可。

## 数据位置

程序、数据库与个人资料分开放置。EXE 可放在普通可写目录，用户数据默认保存在：

```text
%LOCALAPPDATA%\XianyuSaaS\
  saas.db
  ai-master-key
  preferences.json
  tenants\
  logs\
```

更换 EXE 不会替换该目录。数据迁移时完整保留目录，包括 `ai-master-key`，它用于读取已经保存的加密模型连接。

本地工作台默认使用 `http://127.0.0.1:8097/xianyu-saas/`，端口占用时自动选择可用端口并保存偏好。桌面版使用独立的登录 Cookie，避免与同一浏览器中的云端隧道会话混用。

## 源码构建

在 Windows x64 上使用 Python 3.12：

```powershell
py -3.12 -m venv .venv-windows
.\.venv-windows\Scripts\python.exe -m pip install --require-hashes -r deploy\windows\requirements.lock.txt
.\.venv-windows\Scripts\python.exe scripts\build-windows.py --output dist\windows
```

生成的单文件程序位于 `dist\windows\app\XianyuSaaS.exe`，同目录外的 `build-result.json` 记录构建提交、工作副本状态和文件哈希。源码与图标明确选入，用户数据库、Cookie、库存文件、环境文件和私钥不作为构建输入。

## 验证

```powershell
.\.venv-windows\Scripts\python.exe tests\windows-runtime-contract.py
.\.venv-windows\Scripts\python.exe tests\windows-standalone-contract.py --executable dist\windows\app\XianyuSaaS.exe
.\.venv-windows\Scripts\python.exe tests\windows-standalone-contract.py --executable dist\windows\app\XianyuSaaS.exe --tray
.\dist\windows\app\XianyuSaaS.exe --check-runtime --diagnostics-output runtime-check.json
```

测试使用独立临时目录与合成账号，不复用日常店铺数据。运行依赖检查只导入 Worker、初始化本地 SDK 与二维码渲染，不连接真实闲鱼账户。

## 运行差异

- Windows 使用原生 Job Object 管理进程树与单 Worker 内存上限，使用实际业务进程的创建时刻识别实例。
- 文件保护使用用户目录 DACL，而不是把 POSIX 的 `0600` 当作 Windows 文件权限。
- Linux 保留原来的 `fcntl`、`pidfd`、`/proc` 与服务管理路径。
- 闲鱼登录、自动续期、消息处理、发货与店铺数据隔离沿用原业务代码，不修改平台请求节奏。

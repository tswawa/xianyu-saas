# Windows 本机独立版

支持 Windows 10 / 11 x64。本机运行完整工作台、任务调度和店铺 Worker，不需要 Python、Docker、WSL 或云服务器。

## 启动

1. 下载并解压 `xianyu-saas-0.5.5-windows-x86_64.zip`。
2. 双击 `Start-XianyuSaaS.cmd`，程序自动放入 `%LOCALAPPDATA%\Programs\XianyuSaaS`，创建桌面快捷方式并打开原工作台。
3. 首次使用时创建本机管理员账号，再扫码接入闲鱼店铺。
4. 后续可从桌面的 `XianyuSaaS` 快捷方式启动。

关闭网页不停止客服和发货。程序驻留系统托盘，可重新打开工作台或选择“退出”。同一数据目录只运行一个实例，重复启动会打开已有工作台。

## 数据与更新

本机工作台默认使用 `http://127.0.0.1:8097/xianyu-saas/`，端口占用时自动选择可用端口。业务数据独立保存在：

```text
%LOCALAPPDATA%\XianyuSaaS\
  saas.db
  ai-master-key
  preferences.json
  tenants\
  logs\
```

更换程序不会替换这个目录。更新时从托盘退出，解压新包并再次运行启动脚本。迁移到另一台电脑时完整保留数据目录，包括用于读取已保存模型连接的 `ai-master-key`。

Windows 本机版与云端使用独立会话。本机首次接入店铺需要扫码，不会自动导入云端凭据。

## 源码构建

在 Windows x64 上使用 Python 3.12：

```powershell
py -3.12 -m venv .venv-windows
.\.venv-windows\Scripts\python.exe -m pip install --require-hashes -r deploy\windows\requirements-pinned.txt
.\.venv-windows\Scripts\python.exe scripts\build-windows.py --output dist\windows
```

EXE 位于 `dist\windows\app\XianyuSaaS.exe`。正式 Windows ZIP 同时携带启动脚本、许可与构建元信息，文件哈希由版本签名清单覆盖。Windows Authenticode 代码签名尚未接入。

## 验证

```powershell
.\.venv-windows\Scripts\python.exe tests\windows-runtime-contract.py
.\.venv-windows\Scripts\python.exe tests\windows-standalone-contract.py --executable dist\windows\app\XianyuSaaS.exe
.\dist\windows\app\XianyuSaaS.exe --check-runtime --diagnostics-output runtime-check.json
```

测试使用独立临时目录和合成账号。运行依赖检查只导入 Worker、初始化本地 SDK 与二维码渲染，不连接真实闲鱼账户。

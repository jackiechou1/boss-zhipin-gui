# BOSS 直聘抓取桌面端（PyWebView + Edge WebView2）

基于 `PyWebView` 封装的 Windows 桌面可视化客户端，内置核心 CDP 抓取脚本（`vendor/boss_cdp_raw.py`）、市场分析模块（`vendor/job_summary.py`）与全国 370+ 城市码表，支持 **批量轮询**、**定时任务** 与 **免装 Python 独立打包分发**。

> ⚠️ **免责声明**
> 本项目仅供学习与技术研究参考，旨在探讨 Chrome DevTools Protocol、桌面端封装与数据采集分析技术。请勿用于任何违反 [BOSS 直聘用户协议](https://www.zhipin.com/about/protocol.html) 或相关法律法规的用途，不得用于商业转售、恶意高频爬取或对目标网站造成负担的行为。使用本项目所产生的一切后果由使用者自行承担，作者不对任何滥用行为负责。

## 核心功能

1. **单次可视化抓取**：支持全国 370+ 城市搜索、6 维筛选（薪资/经验/学历/规模/融资/行业）、公司白名单过滤、详情页 JD 抓取、JSON/CSV 导出。
2. **批量轮询队列**：支持「多关键词 × 多城市」一键矩阵展开，支持任务冷却间隔 + 随机防风控抖动、单轮/多轮/无限循环轮询、遇登录失效或平台风控自动中止队列。
3. **持久化定时任务**：支持「每天固定时刻 + 星期筛选」与「每 N 分钟循环」两种模式，可定时执行单任务或整套批量队列、触发前自动唤醒专用浏览器、规则自动持久化与一键试跑。
4. **岗位看板 & 市场分析**：自动读取历史结果、按薪资数值排序、新增 `NEW` / Boss 活跃过滤、预览完整 JD、导出 Excel 友好 UTF-8-SIG CSV，一键生成各维度分布柱状图与求职优化 AI 提示词。

## 运行环境

- **操作系统**：Windows 10 / 11（自带 Edge WebView2）
- **浏览器**：本机需安装 Google Chrome 或 Microsoft Edge
- **源码运行**：Python 3.10+

## 快速开始

### 方式一：直接下载成品运行（无需安装 Python）

前往本仓库的 [Releases](https://github.com/jackiechou1/boss-zhipin-gui/releases) 页面下载打包好的 Windows 成品：

- **单文件版**：`BOSS直聘抓取桌面端.exe`（双击即用）
- **绿色便携版**：`BOSS直聘抓取桌面端_绿色便携版.zip`（解压后启动更快、杀软误报更低）

### 方式二：从源码运行

```powershell
git clone https://github.com/jackiechou1/boss-zhipin-gui.git
cd boss-zhipin-gui

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# 命令行启动
.\.venv\Scripts\python app.py
```

安装依赖后，也可以直接双击根目录下的启动脚本：
- `启动_PyWebView桌面端.vbs`（无控制台窗口静默启动）
- `启动_带调试终端.bat`（带终端日志窗口，便于排错）

## 首次使用说明

1. 启动桌面端后，点击顶部 **「🚀 启动登录」**，在弹出的专用隔离浏览器中登录自己的 BOSS 直聘账号（登录态自动保存在本地 `~/.boss-zhipin-scraper/chrome-profile`）。
2. 软件配置、批量队列与定时规则保存在 `%LOCALAPPDATA%\BossZhipinDesktop`，抓取结果默认保存在 `~/.boss-zhipin-scraper/job-result`，均与程序目录隔离。
3. 将打包后的 `.exe` 发给其他人使用时，**无需复制本机的用户数据目录或历史 JSON**，首次启动会自动初始化。

## 自行打包 Windows EXE

安装打包依赖并执行构建脚本（输出位于 `dist/` 目录）：

```powershell
.\.venv\Scripts\pip install -r requirements-build.txt
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```

可选参数：
- `-OneFileOnly`：仅构建单文件 `.exe`
- `-OneDirOnly`：仅构建绿色便携版 `.zip`

## 致谢与开源协议

- 本项目内置的核心抓取引擎与分析模块（`vendor/boss_cdp_raw.py`、`vendor/job_summary.py`、`vendor/data/city_codes.json`）改编自开源项目 [eatmoreduck/boss-zhipin-scraper](https://github.com/eatmoreduck/boss-zhipin-scraper)（MIT License），原项目许可协议完整保留于 [vendor/LICENSE](vendor/LICENSE)。
- 本项目新增的桌面端界面、批量轮询及定时调度代码基于 [MIT License](LICENSE) 开源。

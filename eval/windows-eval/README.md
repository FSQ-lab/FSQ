# Windows Agent Arena 评测

**看结果直接打开 [output/index.html](output/index.html)。**
不要从预检、缓存或安装验证目录中寻找评分。

## 应用上下文增强（2026-12-01 起）

经用户明确选择，eval 根据原 JSON 的 `related_apps` 生成固定的应用名称前缀，例如：

```text
Target application: Google Chrome.

Can you make my computer bring back the last tab I shut down?
```

原始 case 文件、instruction/config/evaluator 不改，也不卸载其他浏览器或隐藏候选。
但**实际传给 FSQ 的 goal 已增加上下文，不再声称等于原始指令**。这不是核心 API 的
独立应用参数，也不保证模型一定消除歧义。未知应用或多个不同相关应用明确报错，不猜入口。
每 case 的 `goal_context` 同时记录原始 related_apps、规范应用名、原始指令和提交 goal；
基础策略为 `related_apps_context_prefix/v1`；Chrome 的新增 profile 上下文见下节。
应用 HTML/JSON 展示执行口径和两份目标；混合新旧口径不计算整体应用均分。
旧报告保持原始指令口径，不回填或改造历史分数。
恢复标签页 case 的单项实测已验证此前缀可通过该次应用选择阶段，但不代表任务通过。
按用户要求，2026-12-01 的旧 Chrome 批次、诊断和单项验证记录已删除；
Chrome 后续从全新的增强口径批次生成报告，不混入旧分数。

## Chrome case profile 约束（2026-12-02 起）

已检查全部 17 条 Chrome case，在 eval 本地增加任务说明覆盖，不修改 WAA 原始文件、
setup JSON 或评分规则。说明明确使用 setup 已准备的 profile；启动失败时不能通过
新建 profile、Guest 或 Incognito 替代原环境。确需重新启动时保留同一个
`--user-data-dir` 和 `--profile-directory=Default`。

- [逐条修改说明](CASE_ADAPTATIONS.md)：17 个 case ID、任务、修改点和修改原因。
- [本地覆盖清单](chrome_case_overrides.json)：原文件 SHA256、通用英文说明和逐条原因。
- 新策略为 `related_apps_and_chrome_profile_prefix/v1`；
  非 Chrome 的原指令处理方式保持不变。
- runner 预检原始文件哈希；guest 验证指定 profile 与默认 getter 路径指向同一目录。
  实际提交的完整 goal、适配说明及覆盖文件哈希保存在每条 `goal_context`。
- 报告使用每条 case 的实际策略，混合新旧口径不输出完整应用均分。
  这是指令层约束，不是 FSQ 技术层锁定；
  后续用户授权的单条实测结果见 [修改说明](CASE_ADAPTATIONS.md)。

## case 启动参数传递

Chrome case 的目标 `launch.parameters.command` 由 [launch_context.py](launch_context.py)
读取，并与 native setup 共用同一个参数规范化函数。只提取 Chrome 的启动，
不混入独立 socat 命令。原始 token 顺序和重复参数保留，现有 guest profile 参数
同时用于 setup 与 FSQ；缺少/多个目标启动或显式 profile 冲突会明确失败，不猜选或覆盖。

Quick Test 通过重复的 `--launch-arg=参数` 接收完整 token 列表，包含原 case 提供的
远程调试、可访问性和按 case 声明的功能参数；不全局硬编码 Cookie flag。
第 5 条的 `--disable-features=LockProfileCookieDatabase` 仅随该条原始配置传入。
其他应用的现有调用保持不变。

每条 `result.json` 的 `launch_context` 记录原 case SHA256、setup 索引、
原始命令、规范化后的 setup 命令和传给 FSQ 的基础参数。该记录证明构造/传递的参数，
不等同于 Chrome 一定识别或启用某个 flag。
录制 YAML 的 `launchApp: {}` 只表示没有本步 `extra_args`，不代表基础启动参数为空；
已有共享 Workspace 的保存默认值也不代表当前 Run 的内存参数。
参数传递修复不改变 Cookies getter 或评分时序，不保证解决 Chrome 文件读取错误。

## 每个应用完成后的简报

按原始 manifest 的应用领域分别汇总（Calc/Writer 分开，不重复计算 related_apps 别名）。
每个应用在本次选取的 case 处理结束后，终端 stderr 自动输出一条简报和该应用的报告 URI；
最终 stdout JSON 格式保持不变。简报包括原始 case 总数、已处理、满分、未满分、
未评分和已评分均值。只执行部分 case 时标记“未完成”，不冒充整个应用结束。

应用报告位于 `output/apps/<应用>/index.html` / `report.json`，结果总览中也提供链接。
当前 [Notepad 应用报告](output/apps/notepad/index.html)：2/2 已处理，2 项满分，
未满分 0、未评分 0，均值 1.0。它基于各 case 最新的独立记录，不代表单次同快照 batch。
未开始的应用只列进度，不生成虚假的已完成报告；未评分不会当作零分或通过。

## 执行能力与基线恢复能力

这两项能力独立检查，不以“支持恢复基线”作为所有调试执行的前提：

| 原始 domain | 调试 / 每 case 新 Sandbox | retained 单 case | 有限基线恢复 |
|---|---|---|---|
| `notepad` / `chrome` / `msedge` | 支持 | 支持 | 支持 |
| `windows_calc` | 支持 | 支持 | 不支持，明确阻塞 |
| `libreoffice_calc` | 不支持 | 支持 | 不支持 |
| `microsoft_paint` | 不支持 | 按规则和任务清理能力检查 | 不支持 |
| 其他 domain | 未适配，明确阻塞 | 不设 domain 白名单，按实际能力检查 | 不支持 |

retained 单 case 对所有 domain 开放准入，不因应用名而返回
`unsupported_execution_domain`。执行前仍检查原 case 身份、setup/getter/metric、
guest 应用安装与唯一可核验的可执行文件、FSQ 发现和窗口绑定能力。
未知规则、缺失应用、歧义安装或核心不支持的窗口绑定会明确阻塞并保留
`score=null`；开放准入不等于宣称所有 case 已可执行或评分通过。
已有的专用应用核验保持不变；其他应用使用安装路径提示或现有 FSQ
公开应用发现接口获取程序文件，再记录版本和哈希。
通用应用只清理本次新建、完整路径/创建时间/WDAG 用户逐 PID 核验通过的进程；
既有应用进程保留并记录在结果中，不终止 Explorer 桌面等既有进程。

`--reset-between-cases` 和 `--verify-session-reuse` 仍要求有限基线契约。
执行能力不足标记 `blocked_execution`，基线能力不足标记 `blocked_reset`；
两者都在 host 创建 Sandbox 前阻塞，不通过增加空白基线契约绕过保护。

Windows 计算器仅核验 guest 的 `%SystemRoot%\System32\calc.exe`，
及当前用户注册的 `Microsoft.WindowsCalculator_8wekyb3d8bbwe` 包中清单声明的
`Calculator.exe` / `CalculatorApp.exe`；包必须位于 `%ProgramFiles%\WindowsApps`，
拒绝不明路径、重解析路径、歧义注册、缺失文件或查询失败，不自动安装或猜路径。
启动前若已有计算器或 Notepad，直接阻塞且不关闭旧窗口；
原 case 需要把结果保存为文本，因此仅允许额外清理本次新建的 System32 Notepad。
收尾仍逐 PID 核验路径、创建时间和 WDAG 用户，不终止共享的 ApplicationFrameHost。
程序版本和文件哈希进入应用诊断。能力支持不代表模型任务或原评分通过；
本次验证包含 mock 回归和当前 guest 程序文件的只读检查，已核实 `calc.exe` 文件，
但没有启动计算器 GUI、运行真实 case 或关闭保留的 Sandbox。

### Windows 计算器自动准备

`windows_calc` 在原始 setup 和任何模型调用前，都会经过
[calculator_setup.py](calculator_setup.py)：

1. 拒绝已有计算器、Notepad 或自动化进程，不关闭旧窗口。
2. 检查当前用户的官方 Calculator 包及 `ms-calculator:` 协议。包已注册则复用；
   有已安装的官方包但未注册时，用 `Add-AppxPackage -Register` 为 guest 当前用户注册。
3. 无可用包时，只使用明确提供、哈希固定的微软官方 Appx/MSIX 主包及其声明依赖。
   缺包、权限不足、签名/版本不符均明确阻塞，不用 `calc.exe` 文件存在冒充应用就绪。
4. 实际打开一次计算器，按 FSQ 使用的标题/Window/可见/可用条件验证唯一 UIA 窗口；
   窗口允许由 UWP frame host 承载，不以窗口 PID 等于启动器 PID 为前提。
5. 按路径、创建时间、用户和 PID 再核验后关闭探测进程，再执行不变的原始 case。
   准备失败不启动 case、不调用模型、不伪造评分。清理不能确认时明确报告失败。

准备结果写入 `calculator-preparation.json`，并随最终结果和紧凑报告保留
`calculator_preparation`。安装/注册只在 Sandbox 的 WDAG 登录用户下进行，
不以 System 用户代替注册，不强制关闭其他应用或覆盖不同的已装版本。

**普通运行**：在已有完整的 `run.py --execute --domain windows_calc ...` 命令后，
追加 `--download-calculator`，显式允许宿主机通过 WinGet 从微软 Store 下载
产品 `9WZDNCRFHVN5`（x64），但不在宿主机安装。也可用
`--calculator-artifact <缓存目录>` 复用已核验制品；两个选项互斥。
制品包含实际版本、所有选中包的 SHA256、发布者和递归依赖清单，
存放在忽略的 `.cache/calculator/`，只读共享给 guest。

**只准备离线制品，不运行 case**：

```powershell
$E = 'C:\Users\toyu\code\FSQ\eval\windows-eval'
& "$E\.venv\Scripts\python.exe" "$E\calculator_artifact.py" --download
```

该命令只下载和验证签名，不安装任何宿主应用。微软 Store 要求登录、接受条款或
组织离线许可授权时，命令会明确阻塞；不会自动接受协议、跳过许可、切换第三方源或重试。
明确阅读并同意应用包条款后，可为离线下载命令追加 `--accept-package-agreements`，
或为普通运行追加 `--accept-calculator-package-agreements`（必须同时选择
`--download-calculator`）。默认不接受条款；这些参数不接受新的源条款，
也不代替账户登录、提权或组织许可授权。
若微软离线许可接口拒绝当前 Entra 账号权限，明确返回
`offline_license_privilege_required` 并停止；不会把许可失败留下的下载文件
发布成可安装制品，也不跳过许可继续安装。
主包及依赖先复制到 guest 私有临时目录，再次核验 Microsoft 签名和哈希后安装。

**retained 单 case** 使用相同准备器：host 在既有 owned session 上调用
`calculator_artifact.share_calculator_artifact(session, artifact_directory)`，
将返回值放入新请求的 `calculator_artifact_manifest_sha256`，再保存请求。
该 helper 自动完成固定只读映射及 manifest 哈希绑定，不需要手工指定包名或依赖；
无制品时仍可尝试注册已安装包，否则明确阻塞，不改变原 case 或评分。
本功能的 mock 回归不是实际微软包下载、安装、窗口或评分成功的证据。
现有 guest 的缺包前置阻塞已实测：当前用户和 AllUsers 查询均无 Calculator 包时，
准备器返回 `calculator_install_artifact_required`，不启动原 case、模型或 GUI，
也不下载、安装或重新注册。该负向验证不代表实际安装已经通过。

### Paint retained 能力检查

`microsoft_paint` 通过 retained 入口运行，case UUID 仅用于源文件/请求身份校验，
不参与执行准入。新 ID 或重命名 case 与相同行为的既有 case 使用相同检查。
程序必须来自当前用户注册的 `Microsoft.Paint_8wekyb3d8bbwe` 包，
核验包清单声明的实际 `mspaint.exe` 路径、版本和哈希；
已有或身份不明的 Paint/自动化进程会阻塞，不关闭旧窗口。
只清理本次新建、WDAG 所有、路径和创建时间逐 PID 再核验的进程。
不加入有限基线恢复契约，也不开放普通批次。准入检查实际 setup、postconfig、
getter、metric 的实现情况；未知规则或不支持的命令在模型调用前明确阻塞，
不以“case ID 未登记”拒绝支持的行为。

Python postconfig 使用有限 AST 能力解析：支持字面量参数的保存快捷键、文本输入、
Enter/Esc/Tab、等待、截图、截图保存及截图类型打印；可在末尾带一个字面量强制关闭目标。
原始路径、等待时间、截图变量和目标进程来自 case 数据，不写死输出文件名或整段脚本。
动态代码、未知导入/语句、shell 或不支持的进程命令会阻塞，不执行原始名称终止。
若需要清理，必须使用本次 case 已有 process owner，且目标属于该 owner 的受信应用；
只按已核验的完整路径、创建时间、用户和 PID 终止匹配目标，不影响其他应用或助手，
不构造新 tracker 接管已有进程。运行时再次核验权限，适配记录保留在
`execution_adaptations`。静态能力支持不代表应用、可选依赖或真实评分已通过。
原 getter/metric 仍读取实际输出，画布尺寸规则使用 case 提供的 width/height，
不根据模型自述、窗口尺寸或状态栏猜分；不修改原 JSON、保存路径、图片内容或评分。

保持原始 `open` 路径、任务及评分规则：将当前画布保存到 Downloads 的 `circle.png`，
不额外画圆。原评分只检查文件是否存在，不校验图片中是否有圆；
原 JSON 未提供可恢复的初始画布图片，调试运行不声称还原了 WAA 的原始 VM 快照。
2026-12-03 的单条实测未完成保存：FSQ 因缺少核心 `window_title_re` 配置而失败，
原 evaluator 实际返回 0；随后进程清理异常，本轮最终状态被标为 blocked，
不能确认任务进程已停止的 host controller 兜底关闭了 owned Sandbox。
原始报告保留 `metric_score=0`，但最终 `score=null`，不改写或重跑本次记录。
该历史轮次未通过清理验证，记录不追改；后续执行以各轮独立的窗口和进程清理证据为准。

画布尺寸 case 的 2026-12-03 实测：FSQ exit 0，原始 UIA 记录显示
`800 × 600px`，再次打开 Image Properties 后 Width=800、Height=600、Units=Pixels。
独立评分在读取原 postconfig 应保存的 `CanvasSize.png` 时遇到 FileNotFoundError，
所以本轮 `scoring_error`、`score=null`，不是 0 分或已通过。
保留原始保存输入和等待，不补存图片、不重评；逐 PID 清理完成且 Sandbox 保留。

## 目录说明

| 位置 | 用途 |
|---|---|
| [output/index.html](output/index.html) | 结果总览，直接链接评分报告和生成/参考文本 |
| [output/summary.json](output/summary.json) | 每个 case 的最新记录；部分评分不冒充全量通过率 |
| [output/latest.json](output/latest.json) | 最新正式运行的位置 |
| [output/apps/](output/apps/) | 每个应用的简报、完整 case 进度和结果链接 |
| [output/runs/](output/runs/) | 真正执行的结果，目录名包含日期、应用和短 ID |
| [output/archive/](output/archive/) | 历史预检、失败尝试、诊断和部署检查；未删除 |
| `.runtime/` | 已有通用库、VC/MFC DLL、临时 Provider snapshot，不是结果 |
| `.cache/` | 原始 case 素材、pip/uv/Ruff 缓存，不是结果 |
| `.tmp/` | 安装及测试临时文件，不是结果 |
| [apps/notepad/](apps/notepad/) | 固定版本的官方应用制品和清单 |

每个正式 run 内：
- `report.json` 是精简运行报告：评分、退出码、状态及详情入口。
- `manifest.json` 保存完整原始 case 清单、源码指纹和环境元数据。
- `<应用>/<case-id>/result.json` 保存该 case 的完整详情。
- `<应用>/<case-id>/artifacts/` 保存已导出的文本证据。
- 应用识别错误保留至多 8 个候选的名称、Windows candidate ID 和本地 exe 路径；
  不保留任意响应字段、凭据、控制字符、远程地址或非 exe 路径。应用报告直接显示
  这些候选及错误码；旧记录只有数量，不能从数量推断或补造候选名称。
  2026-12-01 复现恢复标签页 case，实际候选确认为 Google Chrome
  (`C:\Program Files\Google\Chrome\Application\chrome.exe`) 和 Microsoft Edge
  (`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`)。
  这只确认该次复现，不追溯断言其余旧记录的候选。standalone Windows Quick Test
  当前没有独立应用参数；当前 eval 采用用户授权的应用名称前缀，不改 FSQ 核心接口。
- 新运行有有效 FSQ Run ID 时，在关闭 guest 前导出 `fsq-report.html` 和
  `fsq-evidence.zip`；总览/应用报告提供链接。导出失败明确记录，不伪装成有截图。

旧运行环境路径在 manifest 中按当时状态保留。整理前后的目录对应关系保存在
[layout-migration.json](output/archive/layout-migration.json)。整理操作不删除数据；
用户后来明确要求删除的旧 Chrome 记录除外。

## 已完成的首批结果

| 原始 Notepad case | FSQ exit | 独立评分 | 实际结果 |
|---|---:|---:|---|
| `366de66e-cbae-4d72-b042-26390db2b145-WOS` | 0 | 1.0 | `This is a draft.`，16 字节 |
| `a7d4b6c5-569b-452e-9e1d-ffdb3d431d15-WOS` | 0 | 1.0 | `22`，2 字节 |

结果与各自原始参考文件字节一致。两项来自分别记录的 run，**不是 154 项全量结果**。
原始 case、instruction、config 和 evaluator 不修改。程序版本固定为 `10.0.26100.8457`。
历史 Notepad 运行没有保留截图；Sandbox 已关闭，旧截图无法补回。

## Edge 首批结果（2026-11-30）

[Microsoft Edge 应用报告](output/apps/msedge/index.html)：13/13 已处理，10 项有有效评分；
6 项满分、4 项零分、3 项未评分。有效评分均值 0.6；由于存在未评分项，
不计算 13 项整体均分，也不把未评分当作零分。guest 实测版本为 `158.0.4370.45`。

两个原始目标未通过 FSQ 意图/应用识别校验；另一个在新版 Edge 偏好字段读取时
发生 KeyError。原始 case 和评分事实保留，没有改写目标或补造分数。
11 个有 Run ID 的 case 已导出 FSQ HTML 和证据包，含 Run 内图片/步骤。
报告链接可访问这些证据；无 Run ID 的两项明确记录为无证据可导出。

## LibreOffice Calc 安装记录（2026-12-03）

已按用户授权下载官方 **LibreOffice 26.8.3 Windows x64**，仅安装到保留的 Sandbox，
未在宿主安装。安装包为 376,311,808 字节，官方 SHA256 校验一致，
Authenticode 签名有效，签名方为 The Document Foundation。
安装器退出码为 0，无需重启；guest 实测 `scalc.exe`、`soffice.exe` 和 `soffice.bin`
的文件/产品版本均为 **26.8.3.1**。

- [安装包来源、哈希和签名记录](.cache/libreoffice-installer/26.8.3/manifest.json)。
- [Sandbox 安装及实际程序版本记录](output/archive/deployment/20261203-013938-libreoffice-26-8-3-7b34ffea/installation-result.json)。
- [安装启动验证](output/archive/deployment/20261203-013938-libreoffice-26-8-3-7b34ffea/calc-installation-smoke.json)：原始第 1 条工作簿可在 Calc 中打开，
  未修改单元格，文件哈希未变，窗口已正常关闭，无残留 Office 进程。
- 第 1 条的原始输入和评分参考工作簿已缓存并记录 SHA256，未将参考答案传给 agent。

**Calc 第 1 条最近一次执行（12:36 轮次）：FSQ 未通过，原评分未完成。** CALC-QT-001 的目录配置与适配已通过本地检查，
核心配置通过 Standard 双向独立审查；这不代表模型任务通过。
内置目录新增 `libreoffice-calc`，使用 `%ProgramFiles%\LibreOffice\program\scalc.exe`
和 `.*LibreOffice Calc`；不修改窗口查找实现，也不使用 eval 目录覆盖核心资源。

仅 `--retained-case` 接受 `libreoffice_calc` 域的原始 `["libreoffice-calc"]` 别名。
执行前核验 ProgramFiles 下三个实际程序文件，记录各自版本和 SHA256，
并将同一程序目录加入 guest PATH，使原始 postconfig 的 `soffice` 可解析。
任何已有 Office 进程会在 case 准备前阻塞，不关闭旧文档；
结束后仅清理本次时间边界之后、WDAG 所有且路径核验通过的 Calc/Office 进程及原有助手，
逐 PID 复核创建时间和可执行文件身份，排除 controller/祖先进程。清理发生在原评分/证据之后，
失败明确阻塞，Sandbox 保留。

文档交接仅接受原 setup 中唯一、先下载后 open 的 Downloads XLSX；
缺失、歧义或无效路径显式阻塞。将同一路径作为本次 Quick Test `launch_args`，
不启动空白工作簿；`goal_context.original_instruction` 原样保留，另记已打开工作簿、
原文件原格式保存的环境说明，不包含参考答案。原 JSON、严格激活/保存/转换 postconfig、
`compare_table` 和 gold 均不改动。此适配不加入有限 reset `CONTRACTS`，
不增加 `run.py` 批次或重置支持。安装与启动验证不计为 case 通过。

较早一轮实机执行记录（2026-12-03 02:30）：
[FSQ 报告](output/archive/debug/20261203-023024-calc-seven-digit-id-ready-f509baf4/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/fsq-report.html)、
[评分工作簿只读核对](output/archive/debug/20261203-023024-calc-seven-digit-id-ready-f509baf4/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/workbook-observation.json)。
首轮仅在 guest 截图就绪检查失败，未启动模型；重连同一 Sandbox 恢复后才执行模型任务。
实际操作定位到原工作簿、C1 的 `Old ID` 和 D1 的 `New 7 Digit ID`，
输入公式并填充 D2:D30，但未完成保存。FSQ exit 为 1；
原评分使用的 XLSX 仍与原输入哈希一致，D2:D30 共 29 个输出单元格为空。
原始保存/转换/评分流程未改，未在评分后补写单元格或改分；
Calc 和本次助手已关闭，Sandbox 保留。

用户再次授权的 10:44 轮次：[FSQ 报告](output/archive/debug/20261203-104444-calc-seven-digit-id-user-resume-b7575b2e/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/fsq-report.html)、
[实际保存文件的只读核对](output/archive/debug/20261203-104444-calc-seven-digit-id-user-resume-b7575b2e/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/saved-workbook-observation.json)。
FSQ exit 0，原 XLSX 已保存；D2:D30 共 29 行以对应 `=C行号` 公式和 `0000000`
数字格式显示七位 ID，其他单元格的数据值未变。这是数字格式补零，不是七位文本值。
原 evaluator 在 postconfig 的严格窗口激活检查处返回
`required_guest_window_not_active`，尚未进入实际比较评分，因此该次为未评分而非 0 或 1。
只读核对在 App 收尾后进行，不替代原 getter/评分，不事后补算；Calc/助手均已关闭。

`activate_window` 后续失败时，`result.json` / `report.json` 的
`errors[].details` 记录请求标题、匹配窗口数、目标窗口和实际前台窗口；
窗口信息包含 HWND、标题、类名、PID 和 owner HWND。没有前台窗口或窗口已消失时
明确记录空句柄/不可用状态，字段读取失败列入 `unavailable_fields`。
前台句柄只在检查时读取一次，诊断沿用该句柄；全部调用均在 guest 内执行。
只增强失败记录，不放宽严格前台判断，不切换额外窗口、不重跑或补算评分，
也不能为旧失败记录补造当时的前台窗口信息。

12:19 轮次已验证上述状态与前台诊断：
[阶段记录](output/archive/debug/20261203-121948-calc-seven-digit-id-status-run-565f5cfe/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/case-status.json)、
[实际结果及前台窗口](output/archive/debug/20261203-121948-calc-seven-digit-id-status-run-565f5cfe/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/result.json)。
setup 返回后，FSQ 无法找到可见 Calc 窗口，未修改工作簿，exit 1。
原 eval 在 postconfig 返回 `required_guest_window_not_found`，匹配窗口数 0，
记录的实际前台为 `Program Manager` / `Progman`（HWND 65750、PID 5604），不是匹配的工作簿窗口。
本次保持未评分；阶段历史完整记录到 cleanup 完成、finished blocked，无状态发布错误，
未自动重跑，Calc/助手已关闭，Sandbox 保留。

12:36 轮次：[FSQ 报告](output/archive/debug/20261203-123645-calc-seven-digit-id-status-rerun-4b503b1a/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/fsq-report.html)、
[保存公式只读诊断](output/archive/debug/20261203-123645-calc-seven-digit-id-status-rerun-4b503b1a/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS/saved-formula-diagnostic.json)。
本轮确实进入工作簿操作，但保存的公式产生 Err:509。记录的输入包含
`=TEXT(C2;"0000000")`，保存文件中抽查 D2/D3/D30 均为缺少括号的
`=textc2,"0000000"`，缓存结果为 `#VALUE!`。
只读源码追踪发现 Windows Driver 的 `typeText` 将文本原样交给
`control.type_keys`，而 pywinauto 会将括号作为按键分组语法解析。
这是核心字面文本输入边界的问题，尚未修改 Driver，需另行 `/spec-driven` 授权修复。
随后 agent 关闭工作簿丢弃未保存的修复尝试，原 eval 找不到目标窗口，
实际前台为 Program Manager，仍保持未评分，不补写单元格、不补算或重跑模型。

原始 Calc case 的 `related_apps` 允许 `libreoffice_calc`、
`libreoffice-calc`、`libreoffice calc` 三种写法；后两种别名仅在 retained
单 case 入口接受，不扩展普通批量运行或 reset 支持，也不修改原始 JSON。

## LibreOffice Calc 第 2 条实机记录（2026-12-03）

原始 `SmallBalanceSheet.xlsx` 年度资产变化率 case 已执行：
[FSQ 报告](output/archive/debug/20261203-131428-calc-annual-asset-changes-single-b69cbcf5/libreoffice_calc/04d9aeaf-7bed-4024-bedb-e10e6f00eb7f-WOS/fsq-report.html)、
[实际评分输入只读诊断](output/archive/debug/20261203-131428-calc-annual-asset-changes-single-b69cbcf5/libreoffice_calc/04d9aeaf-7bed-4024-bedb-e10e6f00eb7f-WOS/scoring-diagnostic.json)。
FSQ exit 0，但原 evaluator 实际比较完成后给 **0 分**，不是未评分。
实际与参考的 Sheet2 均为 5 行、4 列，表头完全一致，B2:D6 保存了百分比格式，
但 15 个资产变化率值均不匹配。记录的输入使用 `(本年-上年)/上年`，
保存公式却丢失括号，例如 `=Sheet1!B3-Sheet1!B2/Sheet1!B2`，运算优先级已改变。
本轮既尝试了多行 `typeText`，也使用 `pressKey` 按键序列发送公式；
后者的括号会被解释为按键语法，不能把提交的公式文本当作实际保存公式已正确的证据。
未修复或绕过核心输入语义，未改 case、gold、原比较精度或评分，
未自动重跑；Calc/助手已关闭，Sandbox 保留。

## Chrome 本轮 17 项调试重跑（2026-12-02）

旧 Chrome 正式、调试、诊断和验证结果文件已按用户要求清除；
被保留 guest 挂载的目录仅留下无结果文件的空目录骨架，详情见新批次 `cleanup.json`。
Edge、Notepad 结果、安装包和依赖未删除。

用户选择复用当前 Sandbox，**不恢复应用状态**，逐条运行 17 项，普通失败或 0 分后继续；
环境、超时或清理故障则暂停并明确报告，不伪造其余项成绩。
此批次可能受前一项或已有调试状态影响，不是可比的隔离正式测评。
每项记录实际 Chrome 版本，使用 `related_apps_and_chrome_profile_prefix/v1`。

[Chrome 实时进度和逐项得分](output/apps/chrome/index.html)、
[当前批次位置](output/chrome-batch-current.json)提供最新进度。
完成数量、已评分数量、未评分数量和累计分来自当前批次，未评分不算 0 分；
不把本轮调试分数混入保留的 Edge/Notepad 正式汇总。
此批次随后按用户要求停止：完成 5/17、已评分 4 条、未评分 1 条、累计 1 分。
第 1 条恢复标签页另行独立重跑后 FSQ 和独立评分均通过（1 分），未覆盖原批次的首次成绩。

### 后续逐条复测汇总（2026-12-03）

用户逐条要求的独立复测已覆盖 17/17：14 条已评分、3 条未评分，
其中满分 8 条、部分得分 1 条、0 分 5 条，累计 **8.899118489350277** 分。
[总结果页](output/index.html) 的应用表和 Chrome 调试专区均包含这一结果，
[逐条结果](output/chrome-single-reruns.html) 保留各 case 最近一次记录及报告链接。
`output/summary.json` 的 `debug_applications` 单列 Chrome；
原有正式结果、均值和 `applications` 不混入调试分数。
重新调用 `output_layout.update_index` 会读取现有逐条复测清单并重建该汇总，
不启动模型、不重跑 case、不修改原始评分。
取消的原批次不重复累加，未评分保持空值；已知适配限制在总结果页单列，
包括重复启动/恢复会话导致的准备页面交接问题。

## Case 阶段状态

后续执行的每条 case 在自己的结果目录实时更新 `case-status.json`，
与 `request.json`、最终的 `result.json` 同目录；retained 单条入口和应用批次入口均支持。
最终结果及压缩后的 `report.json` 另保留 `execution_progress` 快照。

| `phase` | 含义 |
|---|---|
| `preparing` | 当前 case 的输入校验、runtime/Provider 准备 |
| `setup` | 原 case 的 setup 和等待稳定 |
| `fsq` | FSQ Quick Test 执行 |
| `evidence_export` | FSQ 报告及步骤证据导出 |
| `eval` | 原 evaluator，包含原 postconfig 和实际评分 |
| `cleanup` | 关闭本轮核验过的 App/助手并收尾 |
| `finished` | 本次流程已结束，不等于任务通过 |

`phase_status` 为 `running`、`completed`、`failed` 或 `blocked`；
`history` 保存按序号排序的全部阶段变化，另有开始/阶段开始/更新时间、
已用秒数、FSQ exit、eval 状态、实际分数和最终 outcome。
例如 setup 完成、FSQ 退出、进入 eval 会分别写事件；
FSQ exit 非零、执行超时、eval 的 postconfig 阻塞各自记录，未评分保持空值，不记作 0。
状态不含 goal、启动参数、Provider 配置或认证内容。

这是阶段变化记录，**不是 heartbeat**：FSQ 阶段运行很久不代表已卡死，
`updated_at` 仅代表最后一次阶段变化。强行终止控制器可能来不及写最终状态，
此时以宿主取消记录和 `result.json` 为准；旧 case 不回填或伪造历史。
会话级 VM 部署/基线准备仍看 `lifecycle.json`。
状态文件写入失败会明确记录 `publication_errors` 并输出错误日志，
不会跳过 App 收尾，也不会因此改写原评分。此次新增状态支持不自动重跑 case。

## 评测流程和版本控制

原始只读评测集已内置于仓库内 `eval/windows-eval/waa_cases/`（`evaluation_examples_windows/` 与 `assets/history_empty.sqlite`），运行 case 不再依赖外部 WindowsAgentArena 仓库。
默认完整 `test_all.json` + `examples`（154 cases、12 domains）；
`examples_noctxt` 需显式选择。如需覆盖路径，可通过 `--cases-dir` 指定。

默认是调试模式：一次命令中同一应用的 case 复用一个独占 Sandbox，
部署/初始化一次，不重启、不恢复应用文件/profile/偏好。**每条完成评分和证据导出后，
关闭身份核验过的评测 App 及自动化助手，成功、0 分、失败均执行清理。**
只保留 Sandbox、磁盘上的 profile 数据及最后一项的 `.fsq`，不保留应用窗口。
遇到失败（含 FSQ exit 非零或独立评分不足 1）停止后续 case，避免覆盖失败现场。
原始 case setup 仍会执行，可能改变应用内容；保留 Sandbox 不表示跳过 setup，
也不表示保留 App 进程。关闭应用不主动删除或恢复 profile，但应用自身退出行为仍可能修改数据。
调试结果保存在 `output/archive/debug/`，不混入正式评分总表。

下面的开关追加到原有执行命令，三种执行策略与退出关闭策略独立：

| 选项 | 行为 |
|---|---|
| 不加策略选项 | 调试复用，不恢复磁盘数据；每项评分/导出后关闭 App；`per_app_debug_preserve/v1` |
| `--reset-between-cases` | 每项前关闭应用并恢复有限基线；`per_app_explicit_baseline/v1` |
| `--restart-sandbox-per-case` | 每个 case 创建新 Sandbox，前一项结束后关闭；最后一项默认保留 |
| `--close-sandbox` | 正常收尾时显式关闭 owned Sandbox，默认不关闭；身份校验失败不据此关闭 |
| `--retained-sandbox-id <UUID>` | 仅运行一条原 case，使用已准备好的明确 guest；不创建或关闭它 |

恢复基线与逐 case 重启两个开关互斥。保留模式须选择一个 domain
（如 `--domain chrome` 或 `--smoke`）；跨应用运行需显式 `--close-sandbox`
释放独占 slot。默认保留的是本次运行创建的 Sandbox；只有显式选择
`--retained-sandbox-id` 才会连接此前准备好的 guest。
终端和应用级 `lifecycle.json` 给出 Sandbox ID 和准确的 `wsb stop --id ... --raw`
命令；保留时共享目录和 guest-local 凭据也仍存在，应在调试后显式关闭。
关闭不是通用异常处理：ID/nonce/报告不一致、退出码异常、App 清理失败或仅仅“无法确认”
都不自动授权停止 VM。host 先请求停止绑定到本次请求、路径/用户/创建时间/PID 已核验的
CLI 及其已知自动化子进程；只有 guest 明确证实某个已尝试停止的本任务进程仍运行，
且 VM 是本次 host 新建的，才允许紧急关闭，原因记入 `forced_close_reason`。
缺少证明时保留现场、报告未确认状态并阻塞后续 case，需人工检查，不伪报清理成功。
retained 模式视为借用：即使停止失败，也绝不自动获得关闭该 VM 的权限。

新结果通过 `application_lifecycle=close_after_case/v1` 和 `application_cleanup`
记录 App 清理策略及实际结果；旧结果没有该字段，不能仅凭会话模式推断 App 已关闭。
复用已有 guest 的单条测试统一使用固定 host 入口，不再复制旧请求或临时拼装 controller。
在已有完整运行命令（包含 runtime、site-packages、Provider snapshot、baseline 参数）后
追加下面的选项，并只选择一个原 case：

```text
--execute --retained-sandbox-id <当前 UUID> --domain microsoft_paint --case-id 3544ac9a-6aee-4a0b-a203-bc7b59b272b6-WOS
```

该入口需要已准备好的 eval guest，已有 `C:\waa_python`、`C:\waa_eval`、
`C:\fsq_source`、`C:\waa_cases`、site-packages/DLL、Provider snapshot，以及 case 所需的
只读资产映射；它只新建本次独立 exchange 映射，不安装 runtime 或重映射旧输入。
当前 Python、FSQ 源码、Provider 配置哈希不匹配会在执行前阻塞，不猜用旧环境。
`--retained-sandbox-id` 不与 reset、重启、关闭 VM 或 bootstrap 选项组合。

[retained_case.py](retained_case.py) 从当前显式会话、原 case 和当前参数构造新请求；
[case_control.py](case_control.py) 写入每次唯一的 `request_id` 和
`request-binding.json`，绑定当前 Sandbox ID 与请求 SHA256。host 启动前及 guest 执行前
独立校验；不接受从历史结果复制的 ID。guest 内部入口要求独立的 `--sandbox-id`，
缺少绑定的旧命令会被拒绝。终态在 controller 最终写入后再校验，
不因读到中间 `result.json` 就提前判定身份错误。
终止请求也使用独立 nonce 回执；旧回执、复用 PID 或未知 helper 不能授权关闭。
取消标记在 setup、CLI 和评分前检查，避免停止后继续启动模型或进入评分。
入口复用现有应用安装、隔离 FSQ 工作区，并沿用相同的 App 收尾函数；
不隐式重试或重启 VM，不恢复应用基线。底层 Paint 别名 `WinError 1920` 不在本次修复范围。

每项运行不变的原始 setup → FSQ 公共 Quick Test CLI → 独立评分/证据导出。
不执行 WAA Python scorer/server，不以 FSQ 自判成功代替评分。
重置仅支持有限的 Notepad/Chrome/Edge 合同，不是 VM 快照；其他域明确
`blocked_reset`。当前三种模式仍限定 Notepad/Chrome/Edge，不扩展其他九个域。
基线恢复模式中，Edge PWA 安装涉及未覆盖的 OS 注册，执行前阻塞并停止该应用余项。
详见 [重置边界及无 Provider 双 case 验证命令](SESSION_REUSE.md)。
本页已有实测分数均来自旧的每 case Sandbox 模式，不是新复用模式的验证结果。

Notepad 的 exe 和 MUI 在 [固定版本目录](apps/notepad/10.0.26100.8457/)；
manifest 记录微软有效 Catalog 签名的来源证据和 SHA256。
二进制来自本机官方 Windows 组件，被 Git 忽略，不作为项目发布内容。
guest 已有相同版本/哈希则复用；不同版本明确阻塞，不静默覆盖或修改保护资源的 ACL。

Python、依赖和源代码从本机只读共享；执行和自动键鼠动作仅在 guest 内。
按用户要求不恢复、不等待宿主焦点，也不反复请求焦点交接。
不再打开、枚举或重排宿主桌面窗口，也不检查宿主是否锁屏、前台窗口或客户端 HWND。
启动只验证 WSB 返回的 owned ID、独占会话和 guest `ExistingLogin` 可执行命令。
guest runtime 准备完成后，在 guest 内实际捕获 PNG 并查询 UIA 顶层窗口，成功后
才开始应用初始化/模型调用。失败记录 `guest_readiness` 阶段、异常类型和可用系统错误码，
不以宿主状态代替 guest 结果；PNG 保存到当前 case 的 `guest-readiness.png`。
这验证截图/UIA 可访问性，不模拟输入，也不保证后续所有应用动作一定成功。
保留超时、guest-only guard 和 owned-ID cleanup，不停止无关 Sandbox。
修改后已做一次无 Provider/模型、无 benchmark 的真实 Sandbox 探测：
guest 截图为 2018×1041，UIA 枚举到 2 个顶层窗口，随后 owned Sandbox 已停止。
该记录只验证当前 guest 环境，不代表所有锁屏/远程会话组合或 Chrome case 已通过。

Provider config/auth 先复制到 guest-local 可写目录，再调用会写锁的公共配置 API；
只保留 Provider 和空 Workspace registry，避免继承本机 Workspace 路径。
Source snapshot 只允许 `config.yaml` 和 `auth/`，不挂载整个用户 home。
每项使用独立 guest scratch、TEMP、FSQ 工作区和全新 `.fsq`；进入下一项前，
上一项的 `.fsq` 在助手清理后移入该项 guest scratch，不跨项继承 Provider 工作区
registry 或模型状态。调试模式最后一项（含失败项）的 `.fsq` 留在原位便于查看。
应用级 `lifecycle.json` / `baseline.json` / `session-result.json` 与各项独立
`request.json` / `result.json` 记录共享 Sandbox ID、基线身份及重置状态。

## 执行 Notepad 首批测试

应用总览、应用页及 JSON 显示 guest 实际应用版本，并保留每个 case 的版本；
混合版本明确标记，不输出单一版本的整体均分。版本缺失不会用宿主版本补填。

Chrome 使用 Google 官方 Enterprise MSI 制品，固定清单见
`apps/chrome/158.0.8127.89/manifest.json`。exe 版本在 guest 安装后再次核验。
指定 `--chrome-artifact` 后，仅在 guest System 内安装；不在宿主运行安装器。
MSI 先复制到 guest TEMP，安装最多等待 480 秒，准备命令最多 600 秒；
阶段记录在 `chrome-install-stage.json`，仅终止本次启动的 PID。
Chrome 136+ 不允许默认 profile 开启远程调试。测试 guest 使用
`WDAGUtilityAccount\waa-chrome-profile`，将原 getter 的 `User Data` 路径通过 guest
junction 指向它；启动适配仅增加此测试 profile 和关闭首次运行/默认浏览器提示的参数。
原始 case JSON、目标、页面 URL 和评分字段不变；这与原 WAA profile 环境不完全等价。

运行前，将本机 `.fsq/config.yaml` 和必要 `auth/` 私下复制到
`.runtime/provider-snapshot/`；不要打印、提交或发布凭据。完成后清理复制的凭据。

```powershell
$E = 'C:\Users\toyu\code\FSQ\eval\windows-eval'
& "$E\.venv\Scripts\python.exe" "$E\run.py" `
  --execute --confirm-isolated-desktop --smoke `
  --runtime-python 'C:\Users\toyu\.fsq-waa\runtimes\99b2d7e1f99e\venv\Scripts\python.exe' `
  --python-base 'C:\Users\toyu\.fsq-waa\tools\python\cpython-3.12.12-windows-x86_64-none' `
  --site-packages 'C:\Users\toyu\.fsq-waa\runtimes\99b2d7e1f99e\venv\Lib\site-packages' `
  --optional-site-packages "$E\.runtime\waa-site" `
  --fsq-config-snapshot "$E\.runtime\provider-snapshot" `
  --dll-dir "$E\.runtime\vc-dlls" `
  --notepad-artifact "$E\apps\notepad\10.0.26100.8457" `
  --asset-cache "$E\.cache\case-assets" `
  --fsq-timeout 1200 --session-timeout 1800 `
  --baseline-label 'stock Sandbox; pinned official Win32 Notepad 10.0.26100.8457'
```

FSQ 执行超时默认为 **1200 秒（20 分钟）**，整体会话超时默认为 1800 秒。
retained 单 case 新建 `request.json` 时也使用 `"fsq_timeout": 1200`；
复用历史请求时必须显式更新该字段，不能继承旧的 600 秒。
其 host controller 等待预算使用 1800 秒，为准备、证据导出、评分和清理留出余量，
不能继续使用旧的 1050 秒预算。历史请求和结果保留实际执行参数，不追改。

第二项的原始 postconfig 使用 PyAutoGUI；已有 `.runtime/waa-site` 中的
PyAutoGUI 0.9.54 可共享，不重写原命令、不重新安装大依赖树。
原始素材按 SHA256(URL) 命名缓存并记录字节哈希，不改变 expected。
可用 `--case-id ID` 或 `--domain NAME` 选择原始 case；去掉 `--smoke` 才请求全量。

## 验证和维护

保留的 Chrome guest 可用 [inspect_guest_windows.py](inspect_guest_windows.py) 只读枚举
Win32/UIA 顶层窗口，记录标题、HWND、PID、进程路径、类名、可见/最小化状态，
并执行与 FSQ 相同的标题/`Window` 类型 UIA 初筛。它不启动/关闭应用、不激活窗口，
不调用模型，也不读取进程命令行或 Provider 配置。
先将一个新的 eval 输出目录通过 owned-ID `wsb share` 可写映射到
`C:\waa_window_diagnostics`，再以 `ExistingLogin` 执行：

```text
C:\waa_python\python.exe C:\waa_eval\inspect_guest_windows.py --request C:\waa_exchange\request.json
```

使用原 app-session request 中的现有只读依赖路径；结果为映射目录中的
`window-inventory.json`。脚本有 guest-only guard，不能在宿主直接抓窗口。
UIA/进程访问失败明确记录为 partial 和错误项；UIA 初筛命中不等于通过
FSQ 的启动前后 HWND、进程归属及 ready 检查。

```powershell
$E = 'C:\Users\toyu\code\FSQ\eval\windows-eval'
& "$E\.venv\Scripts\python.exe" "$E\run.py"  # 只生成归档预检，不启动 VM/模型
& "$E\.venv\Scripts\python.exe" -m pytest "$E\tests" -q
& "$E\.venv\Scripts\python.exe" -m ruff check --config "$E\pyproject.toml" --cache-dir "$E\.cache\ruff-cache" $E
& "$E\.venv\Scripts\python.exe" -m ruff format --check --config "$E\pyproject.toml" $E
& "$E\.venv\Scripts\python.exe" "$E\organize_output.py"  # 只预览
& "$E\.venv\Scripts\python.exe" "$E\organize_output.py" --apply  # 一次性整理旧目录；需无活动 Sandbox
```

## 未验证和限制

- 其余 152 项尚未执行。静态规则支持 139/154，不代表这些应用/资产已就绪。
- 13 个 infeasible case 缺少 FSQ 对应的 WAA `FAIL` 动作协议；2 个 VLC case 有
  原始裸 `Stop-Process` 的环境兼容缺口。未知规则、缺库和基础设施错误明确 unscored。
- Sandbox image、应用版本和 Docker profile junction 与原 WAA VM 不完全等价。
- 没有自动录像。后续运行尝试通过 FSQ 公共 `runs export` 导出 HTML 和证据包，
  保留 Run 内已有的截图/步骤；无 Run ID 或失败时标明原因。旧 Notepad 仅有文本。
  原 CLI 原文仍留在 guest，报告保存其哈希和受限机器字段。
- Ctrl+C/超时先请求身份绑定的自动化停止；只有证明本次 owned 自动化停止失败时才可能
  关闭本次新建的 VM。借用或身份不明的 guest 保留并报告 blocker。
  强制杀死宿主进程不保证 finally 执行；cleanup 不确定时需人工核查，不自动重试。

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

## 每个应用完成后的简报

按原始 manifest 的应用领域分别汇总（Calc/Writer 分开，不重复计算 related_apps 别名）。
每个应用在本次选取的 case 处理结束后，终端 stderr 自动输出一条简报和该应用的报告 URI；
最终 stdout JSON 格式保持不变。简报包括原始 case 总数、已处理、满分、未满分、
未评分和已评分均值。只执行部分 case 时标记“未完成”，不冒充整个应用结束。

应用报告位于 `output/apps/<应用>/index.html` / `report.json`，结果总览中也提供链接。
当前 [Notepad 应用报告](output/apps/notepad/index.html)：2/2 已处理，2 项满分，
未满分 0、未评分 0，均值 1.0。它基于各 case 最新的独立记录，不代表单次同快照 batch。
未开始的应用只列进度，不生成虚假的已完成报告；未评分不会当作零分或通过。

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

## Chrome 应用上下文增强重测

旧 Chrome 结果已按用户要求清除。全新 17 项批次固定 guest Chrome
`158.0.8127.89`，仅采用 `related_apps_context_prefix/v1`，同时保留原始指令和提交 goal。
[Chrome 应用报告](output/apps/chrome/index.html)：本轮 17/17 已处理，12 项有效评分
（1 项满分、11 项零分），5 项未评分。有效项均值 0.0833，整体均值不计算。
未评分为 2 项意图推理失败、1 项目标充分性校验未通过、1 项 profile 文件不可用、
1 项 Cookies 读取 PermissionError。此次没有 application_ambiguous；
应用识别改善不代表任务执行成功。14 项导出 FSQ HTML/证据包，guest 已关闭。

## 评测流程和版本控制

外部只读输入为
`C:\Users\toyu\code\WindowsAgentArena\src\win-arena-container\client\evaluation_examples_windows`。
默认完整 `test_all.json` + `examples`（154 cases、12 domains）；
`examples_noctxt` 需显式选择。

默认是调试模式：一次命令中同一应用的 case 复用一个独占 Sandbox，
部署/初始化一次，不重启、不恢复应用文件/profile/偏好。运行结束或出错后
保留 Sandbox、应用窗口及最后一项的 `.fsq`，只清理身份核验过的自动化助手。
遇到失败（含 FSQ exit 非零或独立评分不足 1）停止后续 case，避免覆盖失败现场。
原始 case setup 仍会执行，可能改变应用内容；“保留现场”不表示跳过 setup。
调试结果保存在 `output/archive/debug/`，不混入正式评分总表。

下面的开关追加到原有执行命令，三种执行策略与退出关闭策略独立：

| 选项 | 行为 |
|---|---|
| 不加策略选项 | 调试复用，不恢复应用状态；`per_app_debug_preserve/v1` |
| `--reset-between-cases` | 每项前关闭应用并恢复有限基线；`per_app_explicit_baseline/v1` |
| `--restart-sandbox-per-case` | 每个 case 创建新 Sandbox，前一项结束后关闭；最后一项默认保留 |
| `--close-sandbox` | 运行结束或异常时也关闭 owned Sandbox，默认不关闭 |

恢复基线与逐 case 重启两个开关互斥。保留模式须选择一个 domain
（如 `--domain chrome` 或 `--smoke`）；跨应用运行需显式 `--close-sandbox`
释放独占 slot。保留的是本次运行创建的 Sandbox，不会自动接管之前留着的 guest。
终端和应用级 `lifecycle.json` 给出 Sandbox ID 和准确的 `wsb stop --id ... --raw`
命令；保留时共享目录和 guest-local 凭据也仍存在，应在调试后显式关闭。
安全例外：host 等待 controller 超时/中断、controller 异常退出或无法确认自动化助手
已停止时，强制关闭 owned Sandbox，避免模型继续操作；原因记入 `forced_close_reason`。
这不同于已正常返回结果的 case 失败，后者默认保留现场。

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
  --waa-repo 'C:\Users\toyu\code\WindowsAgentArena' `
  --execute --confirm-isolated-desktop --smoke `
  --runtime-python 'C:\Users\toyu\.fsq-waa\runtimes\99b2d7e1f99e\venv\Scripts\python.exe' `
  --python-base 'C:\Users\toyu\.fsq-waa\tools\python\cpython-3.12.12-windows-x86_64-none' `
  --site-packages 'C:\Users\toyu\.fsq-waa\runtimes\99b2d7e1f99e\venv\Lib\site-packages' `
  --optional-site-packages "$E\.runtime\waa-site" `
  --fsq-config-snapshot "$E\.runtime\provider-snapshot" `
  --dll-dir "$E\.runtime\vc-dlls" `
  --notepad-artifact "$E\apps\notepad\10.0.26100.8457" `
  --asset-cache "$E\.cache\case-assets" `
  --fsq-timeout 600 --session-timeout 900 `
  --baseline-label 'stock Sandbox; pinned official Win32 Notepad 10.0.26100.8457'
```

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
- Ctrl+C/超时尝试关闭唯一 owned ID。强制杀死宿主进程不保证 finally 执行；
  cleanup 不确定时应根据 request/lifecycle 中的 ID 核查，不重试或停止其他 ID。

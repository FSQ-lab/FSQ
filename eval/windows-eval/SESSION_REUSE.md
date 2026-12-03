# EVAL-APP-SANDBOX-REUSE-001

授权：用户明确要求 eval-only 实施；写入范围仅 `eval/windows-eval/**`。
没有改 FSQ core/public API、WAA 或原始 JSON，没有安装宿主依赖。
实机验证由父协调者控制；本次修复另获授权最多两次无 Provider Notepad 尝试，
实际失败及停止条件见下文。离线测试不是实机通过证据。

## 默认调试与可选隔离策略

默认 `per_app_debug_preserve/v1`：同一应用的 case 在一次命令内复用 Sandbox；
不捕获或恢复应用基线。每项完成评分、导出证据后关闭身份核验过的目标 App 和
自动化助手；无论通过、0 分或失败都执行收尾。只保留 Sandbox、应用文件/profile/偏好
和最后一项的 `.fsq`，不保留应用进程或窗口。
首个失败（含独立评分不足 1、FSQ exit 非零、超时或 unscored）停止后续 case，
避免原始 setup 覆盖失败现场。原始 setup 本身仍可能改变应用内容。
调试结果只写 `output/archive/debug/`，不参与正式评分总表。

- `--reset-between-cases`：选择下文的有限基线恢复模式。
- `--restart-sandbox-per-case`：每项新建 guest，前一项退出后关闭；
  最后一项仍默认保留。与基线恢复开关互斥，不执行有限 profile reset。
- `--close-sandbox`：运行结束或异常时关闭 owned guest，与上面策略独立；
  未指定则保留。未确认成功创建的异常 startup 仍执行 owned-ID 安全清理。
- 默认须选择一个原始 domain；跨 domain 须显式 `--close-sandbox` 释放独占 slot。
  默认不接管已有 Sandbox；显式 retained 单 case 可借用已准备的 guest，
  不关闭无关 ID，也不把已有 guest 视为本次新建。
- `lifecycle.json` 记录 `retained_owned_sandbox` 或真实关闭结果，
  并提供准确的 `stop_command`。host CLI/controller 退出不等于 VM 已关闭。
  保留时应用级共享和 guest-local Provider 凭据也保留，调试后应显式关闭。
- 安全例外只接受正向证明：host 先尝试停止带本次请求 nonce、路径/用户/创建时间/PID
  均核验过的自动化；只有已尝试停止的同一进程仍运行，且 VM 是本次新建时才允许关闭，
  并记录 `forced_close_reason`。元数据不匹配或状态未知本身不触发关闭，
  而是保留现场、明确阻塞后续 case 并要求人工检查。借用的 VM 永不自动关闭。
- 逐 case 重启模式每项有独立的 `sessions/<case ID>/` 生命周期；
  对外 case 目录只发布声明且路径/哈希核验过的评分/HTML/截图包，
  不复制 guest-private runtime 或凭据。

调试执行与有限基线恢复独立：Notepad/Chrome/Edge 保持原有三种模式；
`windows_calc` 支持不恢复基线的调试及每 case 新 Sandbox，不支持
`--reset-between-cases` 或 `--verify-session-reuse`，这两个开关仍在启动前明确阻塞。
未知 domain 继续拒绝执行，不把所有应用都当作可安全运行。
Windows 计算器及所需文本编辑器的身份和清理边界见 README 的执行能力说明；
已有计算器或 Notepad 必须保留，不能把其进程收入本次任务的清理权限。
Windows 计算器在普通及 retained 入口均先执行自动准备：官方包复用/当前用户注册/
显式离线制品安装 → 真实 UIA 窗口探测 → 身份核验清理探测进程 → 原始 case。
缺包、缺权限或窗口探测失败会在模型调用前阻塞；`calc.exe` 存在不构成就绪。
显式下载开关、离线制品和 retained 只读映射见 README 的自动准备说明。

App 和 Sandbox 生命周期独立：所有 case 收尾均标记
`application_lifecycle=close_after_case/v1`，实际 App 清理结果为
`closed_verified_app_and_helpers` 或明确失败；`--close-sandbox` 只控制 VM。
历史结果没有该字段时不回填成功。单条 retained guest 测试使用固定 host 入口
`run.py --execute --retained-sandbox-id <当前 UUID>`，同时提供原有完整 runtime/provider/
baseline 参数并只选择一个 case；不再复制旧 request 或临时拼装脚本。
host 生成当前 Sandbox ID、唯一 request nonce 和请求哈希绑定，guest 在任何执行前复核；
旧的无绑定 guest 命令不再可用。固定入口只借用已经准备好的映射和应用，
不支持 reset/restart/bootstrap/close 组合，不自动安装或重建环境。
与批次共用 App 收尾函数；旧归档 helper 的 `preserve_apps=True` 仅作历史证据。
清理失败、绑定失败和不可信结果均阻塞后续任务，不伪报清理或评分成功；
不可信的历史结果另存 `untrusted-result.json`，不用于接受本轮成绩。

### Calc 的 retained-only 例外（CALC-QT-001）

原始 Calc 第 1 条的 02:30 轮次未保存修改，FSQ exit 1、原评分 0。
10:44 轮次已保存七位数字显示格式，FSQ exit 0，但原 postconfig 严格窗口激活检查失败，
独立评分仍未完成；不补打分，也不把未评分当作 0。详细证据见 README 的 Calc 执行记录。

`libreoffice_calc` 仅允许单条 retained 入口，兼容原 `["libreoffice-calc"]`，
不属于上述三种批次模式，也不进入 `CONTRACTS` 或有限基线恢复。
准备 case 前若发现任何已有 LibreOffice 进程，直接阻塞且不清理旧进程/文档。
只接收唯一原始下载并打开的 Downloads XLSX，将该路径作为公共 Quick Test 基础 argv；
明确记录工作簿环境说明并保留原 instruction。程序仅取自已核验的
`%ProgramFiles%\LibreOffice\program`，实际版本/文件哈希进入 applications 诊断，
该目录加入 PATH 供不变的 `soffice` 转换步骤使用。
原始评分和证据完成后才清理新建、WDAG 所有、同目录的
`scalc.exe` / `soffice.exe` / `soffice.bin`；排除 controller/祖先进程并逐 PID 再核验。
原有或身份不明的 Office 进程、未确认退出、清理失败均不伪报成功。
本地 mock 回归不代表模型任务、原格式保存或转换评分已经通过。

## 可选基线恢复模式的生命周期及准确边界

- 显式 `--reset-between-cases`，`per_app_explicit_baseline/v1`：每个原始 domain 一个独占 Sandbox，
  固定制品只部署到对应应用的 guest，一次连接、一次兼容路径准备、
  一个长期 guest controller、一次 runtime 初始化、一次用户 bootstrap。
  Chrome/Edge 默认分别使用已有 `bootstrap-chrome-user.ps1` / `bootstrap-edge.ps1`。
  显式自定义 bootstrap 仅允许单 domain，以免跨应用执行错误的脚本。
- bootstrap 后、原始 config 前捕获有限基线；**第一项和每个后续项都恢复**。
  各项原始 JSON 按 SHA256 核验，goal 继续使用 `related_apps_context_prefix/v1`。
  原始 `edge` related_apps 别名保留，仍属于原始 `msedge` domain。
- 单次挂载应用级 `C:\waa_exchange`，不重新绑定；各 case ID 为受约束的子目录，
  独立 request/result、截图、artifacts、FSQ HTML/证据包，相对路径及哈希仍兼容原报告。
  guest scratch 为 `C:\Users\WDAGUtilityAccount\waa_session\<原始 case ID>`。
  各项 TEMP、原生 getter cache、FSQ cwd/workspace 独立，`.fsq` 每项重新建立，
  结束清理进程后整体重命名保留在该项 scratch 内，仅存 guest、不会导出凭据。
- 应用级 `baseline.json` 给出 baseline_id 和精确 roots/registry keys；
  `lifecycle.json` 记录 host WSB 阶段，`session-result.json` 记录应用终止原因。
  每个 result 包含相同 sandbox_id、reset status/baseline_id、独立 scratch 和 PID 清理证据。
- 进程名仅作检查过滤，不是终止依据。终止前重查 PID、创建时间、完整 image、
  WDAGUtilityAccount 所有者；controller 及其祖先进程被排除。
  只允许确定路径的目标 app、guest Python/cmd/PowerShell 和已映射 Playwright node；
  应用级 controller 内的 socat 替代线程显式关闭其 sockets 并 join，不会留到下项。
  对重用 PID 不终止。Chrome MSI 超时也重查启动时间和 image 后才按 owned PID 终止。
  发现新的其他受支持 app、PID 身份改变、无法关闭进程或复制/恢复失败均停止该应用。
- 普通 FSQ exit 1 / 评分 0 可以在下次成功 reset 后继续。
  CLI timeout（不自动杀未核验 PID）、blocked_guest / blocked_fsq、
  reset/cleanup 失败均停止后续项，余项 `pending_session_stopped`、不评分。
  host 等待/连接/关闭异常停止整批并保留已有结果及 pending 原因；
  owned Sandbox 关闭失败必须保持 `uncertain`，不能当作清理成功。
- 不访问宿主 HWND、焦点、桌面或锁屏状态，不提示焦点交接；
  仅使用 owned WSB ID、ExistingLogin、guest screenshot/UIA。
  唯一可写宿主共享是本应用的 eval-owned exchange。

## 文件/偏好重置合同

所有文件 roots 都位于 guest `WDAGUtilityAccount`，不是整个 home/AppData/系统盘：

| 域 | 应用专属文件 | HKCU 专属偏好 |
|---|---|---|
| notepad | 固定 Win32 Notepad，不声称覆盖 UWP Notepad 包状态 | `Software\Microsoft\Notepad` |
| chrome | `waa-chrome-profile` 全部文件，含 Local State、Preferences、History、Cookies、sessions、cache；默认 getter 路径的 junction 只核验，不穿越/重建 | `Software\Google\Chrome` |
| msedge | `AppData\Local\Microsoft\Edge\User Data` 全部文件 | `Software\Microsoft\Edge` |

三个域的有限公共文件 roots：
`Documents`、`Downloads`、`Desktop`、`Pictures`、`Music`、`Videos`、
`AppData\Roaming\Microsoft\Windows\Recent`。
这些显式用户文件目录用于恢复原始任务的文本、PDF、桌面快捷方式及文件对话框最近项，
不表示重置 Windows desktop/session。
公共 HKCU 偏好仅 `Software\Microsoft\Windows\CurrentVersion\Explorer\ComDlg32`；
guest clipboard 在基线建立时清空，并在每项前清空（WSB host clipboard redirection 关闭）。
恢复含新增文件移除、修改文件还原、已删文件重建；恢复后校验文件清单/哈希和 registry 值。
复制、清理前检查祖先和整棵有限树，默认拒绝 reparse/symlink/junction。
唯一 Windows 文件树例外是实机确认的三个标准兼容 junction：
`Documents\My Music` → 同 guest 的 `Music`，
`Documents\My Pictures` → `Pictures`，`Documents\My Videos` → `Videos`。
它们必须是 `0xA0000003` mount-point，原始目标精确匹配上述 guest-local 根，
且目标及祖先不得再是 reparse，目标还必须单独包含在显式 reset roots 中。
将其作为不透明元数据叶节点原地保留，记录并逐次核验原始 target/tag/attributes；
不枚举、不复制、不删除/重建链接，其普通父目录也保留。目标内容只从各自真实根恢复。
基线原本没有的链接不接受后来新增；缺失、改指向、类型/属性改变或任何其他链接均阻塞，
不会泛化忽略 reparse。不递归穿过 host share/兼容 junction，也不 `rmtree` guest home
或广泛恢复 registry。失败报告包含通过 lstat/readlink 获取的精确 path/tag/target，
这些诊断不 resolve 或打开链接目标。
OS 权限/文件错误只报告 errno/winerror、filename/filename2；
文件 restore 和指定 HKCU subtree 的 restore 错误分别标记，不输出原始异常文本，
不自动 chmod、改 ACL 或绕过删除失败。
每项核验已记录应用 exe 的哈希，漂移则阻塞，不静默升级或换版本。

**限制：不是 VM snapshot。** 不恢复任意 Windows 设置、安装注册、其他应用、
远端网站/账户/服务端购物车、Recycle Bin、系统凭据/网络/时间或任意越界写入。
只对当前原始 Notepad 和浏览器的本地 profile/文件/偏好场景提供上述合同，
不承诺修复模型任意系统操作造成的影响。其余九个原始域在任务开始前
`blocked_reset`，不启动 Sandbox，不回退到逐 case 重启。
基线恢复模式中，原始 Edge `b27399ae-e91a-4055-9406-472372e0f5c7-wos`
（`validate_pwa_installed`）修改 OS 应用注册，不在此合同内，
执行前 `blocked_reset` 并停止该应用余项；不会假称删除 profile 已卸载 PWA。
其他 native rule/app/asset 不支持继续使用原有明确 unscored 语义。
混合新复用模式/旧逐 case 模式的历史结果不输出 full_app_mean/full_suite_mean。
原有版本/goal policy 分组口径保留。

## 父协调者实机验证（不要同时执行）

以下命令用于可选基线恢复模式，不需要 Provider，也不调用原始任务、
模型或 scorer：使用两个原始 ID 仅标记各项，实际启动目标应用到空白/探针文件，
在各项写入 Documents 探针和浏览器 Preferences，启动一个 guest Python sleep 助手。
第二项验证 reset 后文件清单精确回到同一基线；各项确认助手/目标 app 的核验清理记录、
guest screenshot/UIA 可用，最后只关闭这一个 owned Sandbox。
输出到 `output/archive/verification/`，不覆盖正式最新评分。
这验证真实应用进程、文件/profile 恢复和同一个 guest controller，
**不验证模型任务成功、真实网站、原始全部 setup/evaluator 或全部 registry 行为**。

从仓库根执行，先由父协调者确认无其他 Sandbox（runner 也会拒绝繁忙/未知 slot）：

```powershell
$E = 'C:\Users\toyu\code\FSQ\eval\windows-eval'
$Common = @(
  '--execute', '--confirm-isolated-desktop', '--reset-between-cases', '--close-sandbox',
  '--runtime-python', 'C:\Users\toyu\.fsq-waa\runtimes\99b2d7e1f99e\venv\Scripts\python.exe',
  '--python-base', 'C:\Users\toyu\.fsq-waa\tools\python\cpython-3.12.12-windows-x86_64-none',
  '--site-packages', 'C:\Users\toyu\.fsq-waa\runtimes\99b2d7e1f99e\venv\Lib\site-packages',
  '--optional-site-packages', "$E\.runtime\waa-site",
  '--dll-dir', "$E\.runtime\vc-dlls",
  '--fsq-timeout', '1200', '--session-timeout', '1800',
  '--baseline-label', 'explicit local app baseline; not a VM snapshot'
)
# 仅此命令先执行：两个 Notepad 原始 ID，一次 guest，不需要 asset/provider。
& "$E\.venv\Scripts\python.exe" "$E\run.py" @Common `
  --verify-session-reuse --smoke `
  --notepad-artifact "$E\apps\notepad\10.0.26100.8457"

# 按需单独验证 Chrome：一次安装/用户 bootstrap，两次恢复。
& "$E\.venv\Scripts\python.exe" "$E\run.py" @Common `
  --verify-session-reuse --domain chrome `
  --case-id 030eeff7-b492-4218-b312-701ec99ee0cc-wos `
  --case-id 2ae9ba84-3a0d-4d4c-8338-3a1478dc5fe3-wos `
  --chrome-artifact "$E\apps\chrome\158.0.8127.89"

# 按需单独验证系统 Edge：保留原始 edge alias。
& "$E\.venv\Scripts\python.exe" "$E\run.py" @Common `
  --verify-session-reuse --domain msedge `
  --case-id 004587f8-6028-4656-94c1-681481abbc9c-wos `
  --case-id 1a1ec621-b675-4099-96a9-f702dc27afb4-wos
```

成功须同时检查退出码 0、两个 `verified_reset`、同一非空 sandbox_id、
同一 reset.baseline_id、不同 scratch/证据路径、每项 `probe_clean_before`/
`probe_mutated`、helper 创建时间匹配清理记录、目标 app 清理记录，
以及 `lifecycle.json` 的 `stopped_owned_sandbox`。只有 marker 或截图不能算通过。
失败、超时、缺依赖或 cleanup uncertain 就停止，不自动重试。

父协调者若另行授权正式 Notepad 双 case（会调用模型），复用 `$Common`：

```powershell
& "$E\.venv\Scripts\python.exe" "$E\run.py" @Common --smoke `
  --fsq-config-snapshot "$E\.runtime\provider-snapshot" `
  --notepad-artifact "$E\apps\notepad\10.0.26100.8457" `
  --asset-cache "$E\.cache\case-assets"
```

此命令故意不带 `--verify-session-reuse`；原始素材、setup/config、
goal context、评分和 FSQ 证据导出均实际执行。只执行这两个 case，
不要去掉选择器重跑全应用/全量。

## 2026-12-01 早期有限修复实机记录

本节保留早期失败证据，不代表后续当前状态。后续 Notepad 双探针已成功，
见 `output/archive/verification/20261201-172906-notepad-e1392498`。
Chrome 后续在 `20261201-173519-chrome-44730464` 的两次 restore 已成功，
但第二次探针读取运行中浏览器 cache 失败；已调整探针哈希时机并通过离线回归，
仍未取得完整 Chrome 实机双探针成功记录，Edge 也未完成该验证。

父方原始失败：`output/archive/verification/20261201-171543-notepad-0a030bf6`，
`reparse_in_reset_tree` 缺少路径；Sandbox 已停止。

父方随后明确授权至多两次无 Provider/模型 Notepad 尝试。本次仅使用上面的
Notepad 命令（baseline label 分别标记 diagnostic attempt 1 / verification attempt 2）：

1. `output/archive/verification/20261201-171849-notepad-c46ae457`，
   owned ID `bad481c2-a5cb-49d5-9131-7efa029f5137`，退出 2。
   新增安全诊断准确列出上述三个 Documents 兼容 junction，
   tag `0xA0000003`、attributes `9238`，均精确指向同 guest 已声明的目标根。
   未枚举目标；capture 明确阻塞。
2. 固定链接保留合同及定向回归通过后，
   `output/archive/verification/20261201-172244-notepad-2c9d562e`，
   owned ID `6bf4629d-a8fd-4400-b3a8-05643bea7ff9`，退出 2。
   `notepad/baseline.json` 确认基线捕获成功并记录三个原地保留的链接，
   baseline ID `f8ad4b67df5f26b71554d4f17e60016be93d8bc473f906ab02973bb726d29e82`。
   **首次 reset 出现 PermissionError**，当时报告未包含 filename/OS code，
   无法在已销毁 guest 中确定精确对象；不能据此认定是某个 desktop.ini 或 registry key。
   第一项 `blocked_reset`，第二项 `pending_session_stopped`，尚未启动探针应用/助手，
   更没有模型、原始任务或评分结果。

上述两轮均先确认 `wsb list=[]`，`lifecycle.json` 均记录一次 owned start/provision/stop，
退出后列表再次为空。在该早期阶段，两次预算已用完，尚未运行后续修复后的验证；
后续结果见本节开头，不将这些失败尝试改写成成功。

第二轮后只补充权限错误的精确安全路径/数字码诊断与离线测试，不猜测性修改权限。
Windows 临时文件测试可复现只读 desktop.ini 删除被拒绝，并验证新诊断报告准确路径、
原文件保持不变；这只是同类错误的本地复现，**不是第二轮 guest 的根因证明**。
恢复条件：父方另行授权新的有界诊断，读取增强后的 file/registry 阶段及 OS 路径/数字码，
确认确切受保护对象后再分配修复；不得绕过该失败继续同 guest 或自动重试。

## 2026-12-01 默认保留生命周期验证

无 Provider、无模型、无 benchmark/scorer 的真实检查：

- `output/archive/verification/20261201-181445-sandbox-debug-retention-05b3b594`：
  内联 PowerShell 探针未生成文件，检查失败；owned Sandbox 已关闭，未算通过。
- `output/archive/verification/20261201-181617-sandbox-debug-retention-2fec64c7`：
  改用共享的 `.ps1` 文件后通过。仅 start 一次；退出 host session context 后，
  CLI list 中仍是同一个 ID，guest 文件状态可在第二次 exec 读取；
  随后显式关闭该 owned ID，并确认列表为空。
  精确断言及阶段见该目录的 `lifecycle-verification.json`。

该实机检查验证“保留 VM/guest 文件及显式关闭”，不是模型端到端、
Chrome 主窗口识别、浏览器 profile reset 或正式评测成功的证明。
原记录的应用进程保留行为已由用户要求修正：现在只保留 Sandbox，
每项 App 和助手清理，以及默认失败即停、逐 case 新建/关闭调度、
证据文件路径/哈希发布，另由离线回归测试覆盖。

## 2026-12-02 只保留 Sandbox 的 App 收尾验证

使用实际 case 收尾共用的 `close_case_processes`，在原 guest 内做无模型验证。
首次检查时 Chrome 已无进程，只能证明重复清理安全，不能证明关闭效果。
随后在同一 profile 中启动空白 Chrome 探针，再执行收尾：
实际 Chrome 进程从 **2 个降为 0 个**，原 `Default/Preferences` 和
`Default/Bookmarks` 文件仍存在；CLI list 中仍保留同一个 Sandbox ID。
没有执行 benchmark、模型或宿主桌面操作。

[本机收尾验证结果](output/archive/debug/20261202-145626-chrome-bookmark-single-retry-84386b05/chrome/7a5a7856-f1b6-42a4-ade9-1ca81ca0f263-wos/application-cleanup-live-verification.json)
仅证明收尾动作、VM 和 profile 文件保留；成功/0 分/异常路径的执行顺序、
清理失败不得伪报成功，以及 retained 单条入口的路径限制由定向测试覆盖。

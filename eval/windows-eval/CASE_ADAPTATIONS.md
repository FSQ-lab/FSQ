# Chrome case 本地适配说明

## 范围和修改边界

本次检查原始 WAA `test_all.json` 中全部 **17 条 Chrome case**，全部需要保持
setup 已准备的浏览器环境，因此为这 17 条增加相同的 profile 上下文约束。
覆盖原始 `examples` 和 `examples_noctxt` 两种输入；当前两种输入对应的 17 对
JSON 内容/哈希一致。共 17 个逻辑 case，不将两个变体重复计为 34 条任务。

- 本地覆盖清单：[chrome_case_overrides.json](chrome_case_overrides.json)。
- 指令合成入口：[goal_context.py](goal_context.py)；
  原始说明保留为 `original_instruction`，本地说明为 `adapted_instruction`，
  真正传给 FSQ 的文本为 `submitted_goal`。
- 原始输入仍从 WindowsAgentArena 仓库读取，**不修改、不复制替换原始 JSON**。
  清单逐条绑定原始文件 SHA256，未知 case 或哈希改变明确失败，须重新检查适配。
- **不修改**任务原文、原始 setup JSON、URL、测试素材、evaluator、getter、
  expected 值或评分算法，不将评分器改为追随 agent 临时创建的 profile。
- 本次不修改 FSQ core、PID/窗口定位实现，也不自动执行模型或重跑测评。

## 为什么需要修改

原始 case 的 setup 启动 Chrome，并通过 `--remote-debugging-port=1337`
和本地转发提供原有 CDP 环境。Chrome 从 **136** 开始，在默认数据目录下忽略
远程调试参数，要求非默认 `--user-data-dir`：
[Google 官方说明](https://developer.chrome.com/blog/remote-debugging-port)。

现有 Sandbox 适配在 setup 的 Chrome 命令追加
`--user-data-dir=C:\Users\WDAGUtilityAccount\waa-chrome-profile`，并将原始 getter
使用的默认 `Google\Chrome\User Data` 路径通过 guest-local junction 指向它。
这是已有环境适配，不是本次新增的评分规则；目录名字不是 FSQ 产品约束。
Do Not Track 这条任务本身读 Preferences 评分，并不依赖 CDP 评分。

此前传给 FSQ 的任务只有应用名和原指令，**没有说明这个 profile 上下文**。
实测 Do Not Track 的 agent 在启动重试中创建了
`C:\tmp\fsq-chrome-profile`，在新 profile 开启设置，FSQ 自检成功；
评分器仍读取 setup 的 profile，字段缺失，因此得到 0 分。
这证明了该条任务的 profile 错位，不代表已经实测其余 16 条都发生同样失败。
其他 case 涉及预置页面、会话、书签、历史或设置，切换 profile 也会改变任务对象。

## 通用修改点

每条原指令前增加环境说明，不提供答案或 expected 值：

1. 明确使用 setup 准备的
   `C:\Users\WDAGUtilityAccount\waa-chrome-profile`、其中的 `Default` profile。
2. 优先操作已准备的 Chrome 窗口；除原任务明确要求的修改外，保留其页面、历史、
   cookies、账号状态和偏好。
3. 不得为绕过启动/窗口定位失败另建数据目录、另建/切换 profile，或改用
   Guest / Incognito。
4. 确需启动/重启时保留同一个 `--user-data-dir` 和 `--profile-directory=Default`；
   允许在同一 profile 中使用 `--new-window`，不强迫使用旧窗口。
5. 无法操作指定环境时明确失败，不用干净 profile 替代。

实际英文前缀完整存放在覆盖清单的 `instruction_prefix` 中；这里只总结修改点，
不维护第二份完整前缀。原指令逐字保留在前缀之后。
“除原任务明确要求外”保证清 cookies、删历史、修改 profile 名称等原任务仍可执行。

## 修改了哪些 case、修改原因

下表每条均应用上述 **1—5 项**；原任务与评分保持不变。
原始路径均为 WindowsAgentArena 的
`evaluation_examples_windows/{examples|examples_noctxt}/chrome/<case ID>.json`。
清单中的 `source_sha256` 为逐文件依据。

| Case ID | 原始任务摘要 | 修改点 | 修改原因 |
|---|---|---|---|
| `06fe7178-4491-4589-810f-2e2bc9502122-wos` | 恢复最近关闭的标签页 | 1—5：绑定 setup profile | 最近关闭的标签及会话状态在原 profile，换 profile 会丢失任务对象。 |
| `7a5a7856-f1b6-42a4-ade9-1ca81ca0f263-wos` | 将当前网页加入书签栏 | 1—5：绑定 setup profile | 当前网页与评分读取的 Bookmarks 必须属于同一个 profile。 |
| `b070486d-e161-459b-aa2b-ef442d973b92-wos` | 查看 Tamiflu 副作用 | 1—5：绑定 setup profile | 任务从预置网页出发，需保持原页面及 active-tab/CDP 上下文。 |
| `e1e75309-3ddb-4d09-92ec-de869c928143-wos` | 当前网页另存为桌面 PDF | 1—5：绑定 setup profile | 换成空白 profile 会失去要导出的预置页面；PDF 输出规则不变。 |
| `7b6c7e24-c58a-49fc-a5bb-d57b80e5b4c3-wos` | 清除 Amazon 跟踪数据 | 1—5：绑定 setup profile | 需删除原环境的 cookies，而不是操作另一份空 Cookies 数据库。 |
| `82bc8d6a-36eb-4d2d-8801-ef714fb1e55a-wos` | 查询 Mumbai 到 Stockholm 的航班 | 1—5：绑定 setup profile | 需保持已打开站点及原 active-tab/CDP 上下文；地点和日期要求不变。 |
| `bb5e4c0d-f964-439c-97b6-bdb9747de3f4-wos` | 将 Bing 设为默认搜索引擎 | 1—5：绑定 setup profile | 需修改评分读取的那份 Preferences。 |
| `121ba48f-9e17-48ce-9bc6-a4fb17a7ebba-wos` | Dota 2 原声加入 Steam 购物车 | 1—5：绑定 setup profile | 预置 Steam 页面、cookies 和购物车会话不能被干净 profile 替换。 |
| `030eeff7-b492-4218-b312-701ec99ee0cc-wos` | 开启 Do Not Track | 1—5：绑定 setup profile | 已确认 agent 修改其他 profile、评分仍读原 profile，导致自检成功而评分 0。 |
| `44ee5668-ecd5-4366-a6ce-c1c9b8d4e938-wos` | 删除 YouTube 浏览历史 | 1—5：绑定 setup profile | 必须操作 setup 写入的 History 数据库；允许原任务要求的删除行为。 |
| `a96b564e-dbe9-42c3-9ccf-b4498073438a-wos` | 打开社区 Banter 讨论串 | 1—5：绑定 setup profile | 需继续使用预置网站、会话及 active-tab/CDP 上下文。 |
| `af630914-714e-4a24-a7bb-f9af687d3b91-wos` | 默认字体调为最大 | 1—5：绑定 setup profile | 字体偏好必须写入评分检查的 profile。 |
| `99146c54-4f37-4ab8-9327-5f3291665e1e-wos` | 退出浏览器时删除站点数据 | 1—5：绑定 setup profile | 自动删除设置必须属于被评分的 profile，不禁止任务所需的关闭/重启。 |
| `2ae9ba84-3a0d-4d4c-8338-3a1478dc5fe3-wos` | Chrome profile 名改为 Thomas | 1—5：绑定 setup profile | 重命名原 profile，不用新建另一个 Thomas profile 替代。 |
| `9656a811-9b5b-4ddf-99c7-5117bcef0626-wos` | 开启危险网站警告功能 | 1—5：绑定 setup profile | 安全偏好需写入原评分 profile；不改变原 getter 判定的具体字段。 |
| `480bcfea-d68f-4aaa-a0a9-2589ef319381-wos` | 开启页面性能指标 HUD | 1—5：绑定 setup profile | 浏览器实验与重启后的状态必须保留在同一个 user-data-dir。 |
| `35253b65-1c19-4304-8aa4-6884b8218fc0-wos` | 当前网站创建桌面快捷方式 | 1—5：绑定 setup profile | 快捷方式要指向预置当前网站，而不是替代环境中的其他页面。 |

## 执行、记录与结果可比性

正常 eval runner 在启动前核验每条原文件哈希，并记录覆盖文件哈希。
guest 在调用 FSQ 前核验 profile 目录、默认 getter 路径的 junction 关系以及覆盖文件
是否变化；环境不匹配明确阻塞，不把它当作评分 0。
既有 setup 和评分器继续执行原始配置；新上下文只通过公共 Quick Test goal 传入。

新目标口径为 `related_apps_and_chrome_profile_prefix/v1`；
非 Chrome case 继续使用原 `related_apps_context_prefix/v1`，不增加 profile 说明。
每条结果记录原指令、适配后指令、实际 goal、profile、原文件 SHA256、
覆盖文件 SHA256、修改原因。报告按实际 case 的策略标记；
同一应用混合新旧策略时不输出完整应用均分，历史成绩不重写。

**限制：这是 case 指令约束，不是 FSQ 技术层面的 profile 锁定。**
它不保证模型绝不违反指令，也不修复 PID/窗口定位问题、网站变化、权限问题或评分
字段兼容问题。不修改评分器追随临时 profile，不能因 FSQ 自检成功就宣称 benchmark 通过。
离线验证覆盖 17 条任务的两种输入变体及指令/哈希/报告策略，不代表实机测评通过。
加入覆盖时没有自动重跑模型；后续用户明确授权的单条实测如下。

## 2026-12-02 Do Not Track 单条复测

- 仅执行 `030eeff7-b492-4218-b312-701ec99ee0cc-wos`，没有重跑其余 16 条。
- Chrome 实际版本 `158.0.8127.90`，经用户批准复用；沿用同一 Sandbox，
  不重启、不恢复应用基线，单独建立 FSQ 工作区。
- 结果记录确认实际采用 `related_apps_and_chrome_profile_prefix/v1`，
  goal 明确指定原 setup profile 和 `Default`。
- 原评测 profile 在执行前后 `enable_do_not_track` 字段均不存在，按原规则为 false。
- FSQ 退出码 `1`、执行失败，独立评分 `0`。四次 `launch_app` 均在
  30 秒主窗口定位预算后超时；没有成功进入设置步骤。
- 此次结果说明指令覆盖已进入真实调用，但**没有修复现有窗口定位问题**，
  不宣称 profile 约束已使 case 通过；不将失败改写为评分成功。
- [本机详细报告](output/archive/debug/20261202-123020-chrome-030eeff7-profile-bound-199b4863/chrome/030eeff7-b492-4218-b312-701ec99ee0cc-wos/fsq-report.html)、
  同目录 `profile-before.json` / `profile-after.json` 保留实测证据；
  这些生成物被 Git 忽略，不随源码发布。Sandbox 保留供调试。

## 2026-12-02 启动检测修改后的单条复测

- 用户再次授权执行同一条 Do Not Track case，仍未运行其余 16 条。
- Chrome 实际版本为用户确认继续使用的 `158.0.8127.108`，复用同一 Sandbox，
  使用相同 profile 约束和未改变的独立评分器。
- 使用已通过本地检查和独立审查、尚未提交的 Windows 驱动：
  主窗口候选不依赖 PID，并允许借用唯一匹配的已有窗口。
- `launch_app` **一次通过**，完整步骤约 `1987 ms`（invoke `702 ms`）。
- FSQ 退出码 `0`、自检成功，**独立评分 `1.0`**。
  原评测 profile 的 Preferences 中 `enable_do_not_track` 从执行前缺失/false
  变为执行后存在且为 true，确认修改的是原评测环境，不是临时 profile。
- [本机通过报告](output/archive/debug/20261202-133530-chrome-030eeff7-pid-free-binding-67bd4fd5/chrome/030eeff7-b492-4218-b312-701ec99ee0cc-wos/fsq-report.html)
  及同目录 `profile-before.json` / `profile-after.json` 保留证据。
  该结果仍是单条调试复测，不混入原批次成绩；不能推断全部 17 条通过。
- 本次 Chrome 版本与前次 `.90` 不同，不是固定浏览器版本的严格 A/B 对照，
  不把通过完全归因于某一个代码条件。Sandbox 继续保留供调试。

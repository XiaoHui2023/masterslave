---
name: localflow-platform
description: Implement, review, test, or document the LocalFlow Ubuntu offline task scheduling platform. Use for task lifecycle, systemd execution, queue mutex keys, config file synchronization, HMAC auth, plugin templates, terminal UI, and release quality work in this repository.
---

# LocalFlow Platform

## Required reading

Read the relevant project sources before changing behavior:

- Product behavior: `../../../docs/requirements.md`
- Ownership and lifecycle: `../../../docs/architecture.md`
- HTTP and realtime behavior: `../../../docs/api.md`
- Config and variables: `../../../docs/configuration.md`
- Plugin model: `../../../docs/plugins.md`
- Access control: `../../../docs/security.md`
- Ubuntu behavior: `../../../docs/operations.md`
- Quality and claims: `../../../docs/quality-metrics.md`
- Research choices: `../../../docs/research.md`

## Invariants

- Keep task processes outside the web server lifecycle.
- Keep administrator-owned configuration, plugins, scripts, cases, and secrets in the configuration root; keep each service instance's database, logs, cache, port, PID, supervisor descriptors, and recovery history in its exclusive state root. Relative task paths remain configuration-root relative.
- Route all lifecycle state changes through one task service.
- Store an immutable resolved snapshot when a task is queued.
- Create the bounded task log at queue acceptance. A start failure must still own a start time, log path, lifecycle context, concrete exception and final state.
- Keep display labels separate from mutex keys.
- Treat loopback binding and random ports as exposure reduction, never authentication.
- Enforce read-only projections on the server for HTTP, SSE, and WebSocket.
- Never place long-lived API keys in browser storage or task environments.
- Preserve source config formatting and reject stale web writes.
- Treat run acceptance as a transaction: immediate pending state, duplicate-submit lock, 202 confirmation, then bind QA to the returned task identity rather than a non-unique name.
- Render tooltips through one portal layer and prove clipping, viewport collision, pixel topness, hover, focus and Escape behavior with the shared browser oracle.
- Make SIGINT the first interrupt stage and test escalation with real processes.
- Protect the controller with caught no-op SIGINT/SIGTERM/SIGHUP handlers so exec'd tasks regain default dispositions; reserve the authenticated settings action and systemd SIGUSR1 for explicit, verified fleet shutdown.
- Treat `config/` and `plugins/` as a versioned resource workspace. Preserve symlink identity for copy/move/delete, follow links only for read/write, and reconcile external targets on a bounded timer because native watchers do not consistently follow them.
- Bound terminal output with one application-level ACK per xterm write; browser WebSocket APIs do not provide sufficient receive-side backpressure by themselves.
- Do not claim Ubuntu production readiness without target systemd evidence.

## Work sequence

1. Map every change to requirement IDs and quality metrics.
2. Update design sources first when behavior or ownership changes.
3. Implement the smallest responsibility owner; do not introduce a second lifecycle writer.
4. Add a passing case and a fault case that proves the oracle detects failure.
5. Run focused tests, then mirror every command in the Release workflow's source-quality step locally, including Ruff, pytest, the traceability checker, frontend build, and npm audit. A partial local gate is not release evidence.
6. Store evidence under `quality/evidence/` and update `quality/traceability.json`.
7. Report platform limits and any autonomous-learning failure explicitly.

## Test routes

- Pure application logic: local Python test environment.
- Browser behavior: built frontend plus browser end-to-end tests.
- Linux process and filesystem behavior: Linux container.
- systemd, PTY signal, owner permissions, restart recovery, and time helper: real Ubuntu systemd target.

No mock-only result can satisfy a target-platform metric.

## Ubuntu deployment route

1. Build `frontend/dist` without CDN dependencies and place the repository or release tree at `/opt/localflow`.
2. Create `/opt/localflow/venv`, install the project, and verify `/opt/localflow/venv/bin/localflow`.
3. Create the dedicated `localflow` system user and enable linger so its user systemd manager survives logouts.
4. Validate and install `deploy/localflow.sudoers`; install the fixed time helper, tmpfiles configuration, and main service unit with the modes in `README.md`.
5. Run tmpfiles, initialize `/var/lib/localflow` as the service user, build or edit the startup-only `/var/lib/localflow/config.yaml`, and start with explicit `--config-root /var/lib/localflow --state-dir /var/lib/localflow/.localflow`.
6. Read the endpoint from the selected state root's `runtime/port`; read `secrets/web-admin-key` from the configuration root only as the service user.
7. Run all `tests_target` under the `localflow` user manager and run `tests_target/deployed_probe.py` before claiming the deployment stable.
8. Run `tools/run_browser_quality.py` against system Edge; preserve explicit `blocked` status if neither that route nor the target route is available, and link exact evidence instead of widening the claim.


## 退出回归要点

- 网页退出必须穿过真实浏览器设置确认，至少覆盖同源7标签，保留页面直到独立确认控制器结束。成功API202或主PID结束不证明任务清空。
- Linux subprocess与停止exec共享任务家族owner；父进程先退出、setsid、暂停、忽略信号、观察器取消、动作超时均须以/proc和进程代次后检。systemd任务cgroup清空不证明独立stop exec已回收。
- 自然公开旧制品反例和修后结果在quality/evidence/shutdown-recovery；Linux源码专项在tests_v2/test_process_owner.py，最终staticx额外走tools/reproduce_shutdown.py五场景。不得以夹具善后清理冒充产品清理。

- 多标签退出复核须覆盖另一标签真实重新登录后原页确认退出。生产页缓存CSRF不等于当前共享cookie；断言202和控制器正常结束，保留401失败不提交与传输异常不重放。测试存在还须检查两套runner实际调用，关闭服务的测试放在全部消费者之后。

## 离线主机重启恢复

- 主机 boot_id 与控制器 PID 是两个代次；跨 boot 旧活动任务标 lost，同 boot 则核对真实 cgroup。首次升级缺少 receipt 不推断已经重启。
- 完成文件不能覆盖仍存活的 owner；命令退出后仍有子进程时继续等待整个任务单元。
- systemctl kill 使用旧版兼容的 --kill-who；collect 与 Type=exec 按本机版本选择。发信号失败记录具体错误并继续升级，最终清空未证实不得宣称结束。
- tools/reproduce_crash_recovery.py 通过真实 HTTP 验证最终制品五场景，CI 覆盖 Ubuntu20.04/22.04/24.04。boot 场景是代次故障注入，不是物理断电证据。

## 冻结长期运行资源

- loader资源由实例cache/bundles租约持有，不能长期依赖系统tmp；初始bootstrap短暂解包与实际服务进程分别验路径。子任务独立loader必须重置PyInstaller环境并拥有独立租约。
- per-loader TMPDIR各不相同，控制socket地址不能由该变量决定；优先/run/user，fallback用用户私有cache IPC，按实例hash隔离并随终态保留清理。
- 冻结入口HTML只有一份有界快照；最终三LTS工具reproduce_runtime_storage.py覆盖入口丢失、assets、revision、新任务、500刷新RSS/FD和4次重启缓存。加速测试不能称物理长期实机测试。

## 终端与控制器环境

- 登录环境是实例级默认能力，与command形态无关；首个任务有界准备、并发共用且缓存，失败不静默回退。无shell_login开关，旧字段仅兼容忽略。直接argv不改，任务source/cwd/交互语义保留。
- 探测独占自己的有限stdin，csh/tcsh原生-l；BSDcsh变量名展开最长20字符。探测子树复用原owner，10秒、1MiB管道捕获及取消清理只用于探测，不修改登录进程全局文件写入限制。
- systemd经私有0600启动快照取得同一环境并消费即删，禁止全局import-environment。冻结loader状态、库路径及用户临时目录仍由task_environment统一恢复。
- reproduce_task_environment.py在最终制品验证双后端、双登录shell、直接argv/字符串、A/B/A、一次缓存、空登录失败不执行用户任务和隐私；CI三LTS必跑。现场EDA/许可证未访问须明确边界。

- 探测目录以boot/PID/出生代次命名，创建和维护复用同一孤儿回收函数；活跃controller/owner受保护，跨boot不能只比PID。探测信封缺失不得回退成用户命令；强杀用真实controller PID，不能用staticx wrapper PID冒充。最终环境工具必须验证异常中断后的目录回收。

- 采集用随机边界包裹NUL环境帧，stdout限内存但保持排空，owner清理时读任务受shield保护；不能用RLIMIT_FSIZE把采集体积限制施加给用户profile的其它文件。最终制品验证profile写2MiB完整保留。

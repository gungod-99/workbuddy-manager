# WB / CA 修改版

本分支已合并 [ithtelab/workbuddy-manager](https://github.com/ithtelab/workbuddy-manager) 的 **v2.12.7**，上游提交为 `772ba1f`。保留原项目的提交历史、MIT 许可和原作者说明。

`wb-ca` 是修改版分支；`main` 保留原仓库代码，供后续比较、移植更新。CA、分组、平台密钥隔离与账号代理功能保留。

## 包含的修改

- WB、CA（华为云 CodeArts）账号与页面分开；创建密钥时选择平台，隔离模型、上游、日志、用量与实时统计。
- WB 账号统一加载到默认池，分组用于限制指定 KEY 的候选账号；未指定分组的 KEY 使用全池，会话、重试、模型目录和工具搜索均遵守分组（Go 补丁 `0081-wb-logical-account-groups.patch`）。
- WB 国际版（`global` realm）支持 `config.json global.proxy` 整域统一出口代理（Go 补丁 `0082-global-realm-proxy.patch`，兼容 `socks5://` 本机 DNS 与 `socks5h://` 远端 DNS），配合 Manager 的 `wb_global_proxy` 订阅管理与自动故障转移（支持按地区或全部地区筛选节点）。
- CA 账号由官方 [codearts2api](https://github.com/zhuweiyou/codearts2api) 管理，Manager 通过受保护的内部 RPC 接入，不复制官方账号业务逻辑。
- CA 账号分组、添加时选择分组、批量移动账号；CA 密钥可限定只使用一个分组，首次选号和失败重试均受限制。
- CA 新会话按允许的账号池轮询，同一会话保持账号；同一密钥的不同会话可以同时推理，每次请求使用独立的上游任务标识。
- Linux 安装脚本自动安装官方 CA 运行环境和分组组件；Compose 自动构建并启动 CA 服务，通过私有连接文件接入 Manager。
- CA 流式请求立即发送响应头并每 15 秒发送 SSE 保活；客户端断开后取消内部转发。CA 推理使用独立等待配置，网络异常保留具体类型。
- CA 授权链接与回调登录、账号启停与续期、积分余额和套餐详情、手动领取，以及官方每日自动领取设置。
- CA 仪表盘展示账号健康、积分与到期、请求与 Token 趋势、成功率、首字耗时、输出速度、模型/密钥排名和最近请求。
- 统计标明来源与时间范围。Manager 请求日志与官方 CA 网关用量分别展示；官方未返回的余额、扣费和容量显示为未知。
- WB 添加账号时先选择直连、默认出口或命名线路；重登沿用账号已绑定的线路。国际版可以选择香港地区，并提示浏览器本身也需对应地区网络。
- HTTP 页面复制增加弹窗内部回退，恢复焦点与选区；复制失败会如实提示。
- 长回调链接在固定宽度弹窗、固定高度输入框中换行/滚动；完整链接原样提交，兼容官方支持的 code 或 secret 回调形式。
- 新增平台边界、旧数据库迁移、积分、回调、登录竞态、仪表盘和剪贴板回归检查。
- 上传前的全量回归补齐了平台拒绝原因的五语言显示、CA 会话权限清单，并让旧测试明确模拟系统 Python / venv 及静态前端导入状态。

## 本地开发和验证

运行环境与原项目一致：Python 3.11+、Node.js 22.19+，Manager 前端使用 npm。Linux 安装脚本会从校验摘要的官方镜像提取 CA 程序和 Node.js，不要求为 CA 安装 Docker、npm 或 pnpm。

```bash
git clone --branch wb-ca https://github.com/gungod-99/workbuddy-manager.git
cd workbuddy-manager
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
cd web
npm ci
npm run build:export
cd ..
python -m pytest -q server/tests
node --experimental-strip-types --test web/lib/codearts-dashboard.test.mjs web/lib/codearts-login.test.mjs web/lib/clipboard.test.mjs
node --test deploy/codearts/account-scope.test.mjs deploy/codearts/account-routing.test.mjs deploy/codearts/sse-keepalive.test.mjs deploy/codearts/adapter-routing.test.mjs
```

前端构建产物、依赖目录、运行日志、账号授权、用户数据库和真实配置均不提交到 Git。已有环境请继续使用原来的数据目录；合并代码前先备份数据库和账号文件。

涉及实际官方运行组件的 Node 集成测试需要将 `WB_CA_TEST_APP` 指向完整、兼容的 codearts2api 安装目录；测试会复制到临时目录后打补丁。未设置时相关测试会跳过，不能据此认定官方组件集成通过。

## CA 服务接入

此分支使用 Manager **v2.12.7 + 本分支**、官方 codearts2api **v0.1.12**。官方 CA 源码版本为 `fe9bf46d2f14b434253d619859149d64af488037`。Linux 安装与 Compose 均包含 CA 运行服务。

### Linux / systemd

新安装：先按原项目说明准备 WB 上游，检出本分支并构建前端，再运行安装脚本。已有 WB 上游时：

```bash
git clone --branch wb-ca https://github.com/gungod-99/workbuddy-manager.git
cd workbuddy-manager
(cd web && npm ci && npm run build:export)
sudo bash deploy/install.sh --skip-upstream
```

脚本现在默认安装 CA。`--skip-upstream` 只跳过 WB 上游；仅需 WB 时可额外指定 `--skip-codearts`。

从 Git 克隆的新安装如需同时准备带 WB 逻辑分组的上游源码，在仓库根目录运行 `python3 deploy/wb/prepare_source.py ./upstream`，再运行 `sudo bash deploy/install.sh`；准备脚本要求 Python 3.11+、Git 和可访问 GitHub，目标目录必须尚不存在。已有原生 WB 请将此命令输出到一个新的暂存目录，编译并备份替换实际运行程序后再重启。已有账号、`config.json` 和状态文件继续使用原路径；不要用新目录覆盖运行数据。

已有 Manager 缺少 CA 时，先将本分支的源码与构建产物更新到原安装目录，再执行：

```bash
sudo python3 /opt/workbuddy-manager/deploy/codearts/install.py
```

安装器支持 Linux glibc amd64/arm64，首次需要连接 GHCR。它会校验固定官方镜像及所有层的 SHA-256，安装 CA 到 `/opt/codearts2api`，使用独立账号 `codearts` 运行，账号状态保存在 `/var/lib/codearts2api`。已有兼容版本会保留账号、管理密钥、网关密钥和 systemd 配置。安装器备份修改文件；激活检查失败时恢复旧程序和 Manager 连接。自定义路径或服务账号使用 `--manager-dir`、`--manager-data`、`--manager-user`，参数见 `--help`。

Manager 默认在 `127.0.0.1:7864`，公网端口可用自己的反向代理提供。当前实例的 8090 入口使用 nginx 转发至 `127.0.0.1:8091`；更新已有实例时保留原端口和配置。

### Docker Compose

```bash
git clone --branch wb-ca https://github.com/gungod-99/workbuddy-manager.git
cd workbuddy-manager
# 保留原来的 .env；按需增加下列两项以直接提供 8090 入口：
printf '\nWB_HTTP_PORT=8090\nWB_BIND_HOST=0.0.0.0\n' >> .env
docker compose up -d --build
```

Compose 同时构建 Manager 与 CA，等待 CA 健康后启动 Manager。默认仍只发布 `127.0.0.1:7864`；上面的变量将其改为 `0.0.0.0:8090`。CA 管理端和内部网关不发布宿主端口。WB 上游仍沿用原部署方式，默认通过 `host.docker.internal:7863` 访问；已有实例请保留原 WB 地址和数据挂载。

新装且需要一起运行 WB 上游时，改用 `docker compose -f docker-compose.full.yml up -d --build`；full 组合从当前代码构建 Manager、CA 和支持账号分组的 WB 网关。WB 构建会验证固定 v2.12.7 源码包的 SHA256，并应用本分支的全部补丁（含 `0081`、`0082`）。首次启动会自动生成上游配置与随机内部密钥，Manager 从共享配置读取该密钥。两个组合的 Manager UID/GID 固定为 10001，与 CA 的私有连接文件权限一致。已有独立 WB 部署不要直接切换 full 的新数据卷。

CA 账号状态保存在 `codearts-data` 命名卷，Manager 私有连接文件保存在 `codearts-connection` 命名卷，Manager 数据库仍使用原来的数据挂载。升级重建时保留这些卷，不要使用 `docker compose down -v`。已有独立 CA 数据不会自动迁移到新卷，应先迁移数据再切换服务。

### 连接与分组

单机接入结构：

```text
浏览器 / API 客户端 → Manager → WB workbuddy2api
                            → CA codearts2api 127.0.0.1:8092
                                              → 官方网关 127.0.0.1:8326
```

安装器写入 `data/codearts-connection.json`，权限为 0600；容器使用只读挂载的 `/run/codearts-connection/connection.json`。Manager 启动时幂等配置 CA 上游和内部管理连接，保留已有上游的启停状态与密钥绑定。地址必须与 `WB_CODEARTS_BASE` 完全一致：原生默认 `http://127.0.0.1:8092`，Compose 自动设为 `http://codearts2api:8092`。无需手动编辑数据库或复制内部密钥。

在 **CA → 账号 → 管理分组** 新建分组，添加账号时选择分组，或在账号表格中单独/批量移动账号。每个账号最多属于一个组；未分组账号仍可被选择“全部 CA 账号”的密钥使用。

在 **密钥 → 平台 CA → 可使用的账号分组** 选择指定分组，保存后立即生效。留为“全部 CA 账号”时使用全部可用 CA 账号作为候选。组内没有可用账号、分组不存在或分组组件未安装时会返回 503，不会退回全部账号池。每组最多支持 200 个同时可用账号。仍绑定账号或密钥的分组不能删除，需先移动账号、修改密钥。

分组存储在 Manager 数据库；网关通过签名的请求范围，在每次选号和失败重试中筛选候选账号。该扩展使用请求独立的上下文，不会通过临时全局停用账号影响其他并发请求。官方 v0.1.12 的依赖版本固定为 `a1bd1124d6a16ef50aa8a3b2ad99e39330beb215`，安装器发现接口或版本不兼容会停止。升级官方 CA 时必须重新验证扩展，不能直接替换后忽略校验。

### WB 账号分组

WB 分组与 CA 使用同一产品语义：账号统一加载到默认 WB 实例，分组用于限定 KEY 可使用的账号。账号放入分组后仍然在全池中；未指定分组的 KEY 可使用全池可用账号，指定分组的 KEY 只能使用该组账号。分组不会新建进程、复制凭据或把账号移动出默认加载目录。

在 **WB → 账号 → 管理分组** 创建组，然后单独或勾选账号分配归属；新账号可在生成登录二维码前选择分组和线路。导入可选择保留原分组、未分组或指定组，重登保留原归属。在 **密钥 → 平台 WB → 可使用的账号分组** 设置限制，留为全部账号时使用默认全池。账号页的组筛选同时约束积分、续期、签到、模型探测及批量重登的操作范围。

组内选号、会话绑定、失败重试、工具搜索和模型目录都由签名范围约束；空组、组失效或分组网关组件缺失返回 503，候选账号耗尽时由网关返回相应错误，均不会扩大到全池。单组最多 200 个账号；绑定账号、KEY 或正在添加账号的分组不能直接删除。分组只适用于默认 WB 运行实例；真正独立的上游实例仍保留原来的路由功能。同地址旧实例别名不能再新增或移动账号，以免出现面板可见而网关未加载的账号。

此功能需要 `0072-wb-logical-account-groups.patch` 配套的实际 WB 程序。只更新 Manager 会使指定分组的 KEY 返回组件未就绪。full Compose、新源码准备脚本和 Windows 安装器构建均会应用本分支补丁；保留独立 WB 的普通 Compose 环境须单独构建并替换 WB。full Compose 中 Manager 的官方基础镜像仅用于取得原有任务脚本与配置模板，实际 WB 服务使用当前分支构建的程序。

### CA 会话轮询与并发

通过 Manager 发起的 CA 推理采用会话绑定：同一密钥下，新会话在允许且可用的账号中按 A → B → C 顺序轮询，当前会话的后续请求继续使用已绑定账号。相同候选账号池共享轮询游标，不同密钥各自保存会话绑定。绑定每次活动后续期 30 分钟；闲置到期或 CA 服务重启后，下一次请求重新选号。

已绑定账号停用、受策略限制、对当前模型限流或推理失败需要换号时，在该密钥允许的候选池中重新选择，成功替代的账号成为后续绑定。指定分组的密钥始终限定在组内；候选池耗尽时返回错误。此调度不会自动启用账号或修改密钥、分组设置。

客户端应为每个新会话生成稳定且不同的 `X-WB-Session-ID`，并在该会话的所有请求中复用，例如：

```bash
curl "$MANAGER_BASE/v1/chat/completions" \
  -H "Authorization: Bearer $CA_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'X-WB-Session-ID: conversation-a' \
  --data-binary @request.json
```

新开另一个会话时将上面的标识改为 `conversation-b`。Manager 优先读取 `X-WB-Session-ID`，也兼容 `X-Conversation-ID`、`X-Session-ID`、请求正文或 `metadata` 中的 `conversation_id` / `conversationId` / `session_id` / `sessionId` / `conversation` / `session`，以及 `prompt_cache_key`。标识经 HMAC 后传给内部网关；固定的 `user` 或 `metadata.user_id` 不作为会话标识。

未提供显式会话标识时，Manager 使用转换后消息中的首条用户文本与图片摘要识别会话，后续追加历史不会改变绑定。因此，相同密钥下两个首条用户消息相同、且都没有显式标识的新会话无法区分；需要分别轮询时应发送不同的 `X-WB-Session-ID`。既没有显式标识、也没有可用首条用户消息时，每次请求均轮询。

同一密钥没有串行推理队列，不同会话可以同时进入上游请求。上游 `Chat-Id` 和提示缓存标识按会话保持稳定，每次请求使用独立的 `Session-Id`，对应队列查询也使用该请求的任务 ID，避免不同请求共用任务标识。同一会话的并发请求仍保持同一账号；实际吞吐仍受华为云账号额度、模型容量、限流和排队影响。

安装补丁版本为 3。所有 CA 推理均携带签名范围，包括未指定分组的密钥；Manager 要求内部能力接口同时返回 `X-WB-CA-Scope: v1` 与 `{ "version": 1, "balancing": 1 }`。缺少新组件、版本不匹配或能力检查失败时返回 503，必须配套更新 Manager 与 CA 扩展后再使用。

Windows 的 Manager 仍需单独提供兼容 CA 服务，推荐使用上述 Compose 组合；原生自动安装器仅支持 Linux/systemd。

CA 自动领取由官方调度器负责。首次部署后在 CA 面板启用，并按需设置北京时间时刻；已验证配置为 **09:00、21:00**。Manager 不会把未知的每账号自动领取状态显示为成功。WB 的任务设置不会替代 CA 的自动领取设置。

CA 密钥只能调用 `codearts/` 前缀模型；WB 密钥使用原有 WB 模型名。`/v1/chat/completions`、`/v2/chat/completions`、`/v1/responses` 与 `/v1/messages` 均校验平台边界。CA 实际可用模型由官方服务实时返回。

CA 推理的读取空闲等待默认是 600 秒，可通过 `WB_CODEARTS_TIMEOUT` 调整；WB 仍使用 `WB_UPSTREAM_TIMEOUT`，默认 120 秒。管理 RPC 和积分查询保持各自的短超时。CA 流式网关在等待模型输出时每 15 秒发送 SSE comment，避免在首包迟缓时被中间层提前截断；保活不改变模型内容，也不缩短上游推理时间。反向代理的读取超时也应容纳 CA 等待时间，当前 8090 实例的 nginx 为 600 秒。客户端自行设置的等待上限仍需匹配实际使用场景。

v2.12.1 的数据帧空闲看门狗也按平台隔离：WB 使用 `WB_STREAM_IDLE_TIMEOUT`（默认 120 秒），CA 使用 `WB_CODEARTS_TIMEOUT`（默认 600 秒）。纯 SSE comment 不计模型首帧或首字，也不重置数据帧空闲计时。`WB_STREAM_IDLE_TIMEOUT=0` 会关闭两平台的数据帧空闲看门狗，但 HTTP 读取超时仍然生效。

## 代理与更新

WB 账号线路来自实例的私有代理配置。这里只提交线路选择和绑定逻辑，不附带任何 VPN 节点、账号或配置文件。服务器选择香港线路不会改变用户浏览器的出口网络。

WB 网关基于原项目配套的 workbuddy2api，包含本分支的签名账号范围扩展；该网关的代理、协议及分组补丁见 `dev/upstream-patches/`。服务器上的提示词策略与清洗规则属于运行配置，应单独备份与配置。

本分支尚未发布独立的 Release 安装包。原作者的在线更新会覆盖此分支的修改，使用修改版时请关闭自动更新，手动比较并合并原作者的新版本。以后发布自己的安装包时，可通过 `WB_MANAGER_REPO=gungod-99/workbuddy-manager` 指定更新仓库；仅创建 Fork 不会自动产生 Release。

## 本次验证范围

2026-11-30 WB 逻辑分组更新：完整后端测试 3861 passed、7 skipped、1385 subtests passed；18 项相关前端 Node 测试、23 项国际化测试（另 2 subtests）及 29 页静态导出通过。Go 18 个包测试、Linux amd64 交叉编译，以及服务器上的实际 Linux 启动、签名分组能力与正常退出检查通过。Windows PowerShell 的真实源码准备步骤已应用并核对全部 72 个补丁，其源码标识与 Linux 部署一致。未执行完整 Docker 镜像或 Windows 安装器构建。

现有 8090 实例已配套部署 Manager 和 WB 程序。“77”旧目录的 6 个账号迁入默认池并保留逻辑归属，WB 实际加载账号从 10 个增至 16 个；原池 4 个禁用账号与迁入的 2 个历史禁用账号均保持禁用。账号凭据字节、文件元数据和代理绑定在移动时校验一致；12 把现有 KEY 的启停、平台、分组及上游配置保留。数据库副本的迁移和撤销演练通过，生产使用原地升级，未替换数据库。Manager、WB、CA 和 nginx 均为 active，CA 进程未重启；公网首页、健康接口与首页引用的 18 个静态资源返回 200。

线上临时对象验收确认：空分组的密钥返回 503，坏签名、过期及空范围头返回 403；合法签名的空账号集合返回空模型目录，聊天请求返回 503，没有回退全池。单个 CN 账号分组返回 48 个 CN 模型，最小真实流式请求返回 200、模型内容和 `[DONE]`；该账号成功计数增加，Go 日志中唯一匹配的完成记录也属于该账号。面板请求日志在 16 秒等待内尚未回填账号，因此验收脚本将精确关联标记为未确定（退出码 31），没有继续第二次推理，也没有据此宣称完成精确 trace 关联或线上多账号并发压测。临时密钥、分组及账号归属均已清理恢复，现有配置与服务进程保持一致；未执行失效账号续期或复活。

2026-11-29 合并 v2.12.1：全量后端测试 3679 passed、7 skipped、1385 subtests passed；44 项前端 Node 测试通过，Next.js 15.5.29 类型检查与静态导出通过。新增的加速时钟路由测试确认 CA 在 185 秒才收到模型事件时能继续完成，WB 的 120 秒限制、CA 的 600 秒限制和全局关闭语义均生效。Docker 组合进行结构检查，未执行完整 Docker 构建运行。

本次合并包含 WB 上游的 0058–0071 补丁，涉及临近到期保活、令牌轮换、代理热重载、当前版本 UA、模型目录、任务与成本统计；部署时须配套更新实际 WB Go 程序，只更新 Manager 不会应用这些变更。新版可降低不必要刷新与误判，已由上游撤销的 refresh token 仍需要用户重新登录，不能通过清空禁用状态恢复。

2026-11-30 已完成现有 8090 实例的 v2.12.1 部署，并同步替换实际 WB Go 程序，应用全部 71 个补丁。部署前备份 Manager 代码、运行数据、WB 目录及 SQLite；生产数据库原地保留，账号禁用、密钥启停、平台、分组和上游配置校验保持一致。Manager、WB、CA 与 nginx 均为 active，公网首页与健康检查返回 200。

WB 构建使用校验摘要的官方 Go 1.27.4；18 个包的 Windows 原生测试全部通过，Linux amd64、CGO 关闭的交叉编译成功，产物已在服务器运行并通过状态检查。未完成 Linux 原生 Go 单元测试。线上 CA 模型目录返回 9 项，最小 Chat Completions 流式请求返回 200，模型事件、结束原因和 `[DONE]` 均完整。该次 WB 推理验收受旧同址实例分离账号目录的问题阻断；本分支已改为上述默认池内逻辑分组，不再要求为账号分组启动独立 WB 实例。

2026-11-26 的 CA 502 修复通过 472 项相关后端检查、73 个子用例（另 1 项按环境跳过），覆盖 CA 独立超时、空异常诊断、四种推理入口的流式/非流式处理、SSE comment 透传、分组隔离、安装回滚和原有协议转换行为。

服务器上的官方编译产物副本通过 11 项 Node 测试，无失败或跳过。测试覆盖真实 AccountPool 的分组与并发隔离、补丁幂等和契约拒绝，以及官方 Gateway 配合延迟模拟模型的保活、正常结束、错误帧、背压和客户端取消。

2026-11-26 的 8090 实例更新已备份并完成原地部署，当时的 12 个 CA 账号、11 把密钥以及分组归属保留。该次通过公网面板入口执行 5 项最小真实模型请求：Chat Completions、v2 Chat、Responses、Anthropic 流式请求及 Chat 非流式请求均返回 200，并校验正文与终止事件。一次 Anthropic 请求等待约 63 秒才收到模型事件，期间每 15 秒保活正常；非流式请求也在约 63 秒后成功完成。这些是此前 CA 修复的验收记录；本轮 v2.12.1 的线上验收范围见上。保活验证不代表上游推理提速或所有上游故障均已消除。

此前分组与部署阶段已完成前端类型检查、静态导出、22 项前端逻辑测试、固定摘要镜像提取和全新临时状态启动，验证凭据生成、管理鉴权、连接文件与分组能力；线上临时分组和密钥测试对象已清理。本轮修改没有浏览器视觉验收，也未在 Docker 中执行完整构建运行测试。

# 研究文献库

文献助手支持自然语言检索、模型筛选和全文下载。

## 首次配置

在项目根目录打开 PowerShell，执行以下命令生成本地配置。

~~~powershell
Copy-Item .env.example .env
Copy-Item config/config.example.json config/config.json
~~~

在 `.env` 中填入 OpenAlex 和百炼密钥，保存后再启动。已有配置时请直接编辑原文件。

## 本地运行

Windows 只需安装 Docker Desktop 并使用 Linux 容器。双击「启动文献库.cmd」会启动 Docker Desktop、等待服务就绪并打开 http://127.0.0.1:8765/ 。首次构建需要联网下载 Python 3.12 镜像及依赖。关闭浏览器后文献库继续在后台运行。双击「停止文献库.cmd」停止服务。

Compose 只向本机发布 8765 端口。容器按北京时间统计每日额度。项目中的 data、config 目录直接挂载到容器，.env 以只读方式挂载。重建镜像会继续使用原有文献、配置和密钥。备份时先停止服务，再复制 data、config 两个目录，另行保管 .env。容器运行期间请避免在宿主机同时运行旧版程序写入同一个 SQLite 库。

### 本机 Docker 代理

本机的 `compose.override.yaml` 让文献助手通过 `http://host.docker.internal:7897` 使用 Windows 上运行的 Clash。启动前确保 Clash 已开启。本地网页和健康检查保持直连。这个配置只影响本项目的运行容器，覆盖下文提到的 PMC 和检索备用代理设置。检索、模型请求、PMC 归档和外部 PDF 链接使用同一代理。

如果主机代理端口改变，可在本项目的 `.env` 中设置 `LIBRARY_DOCKER_PROXY=http://host.docker.internal:新端口`。设置 `LIBRARY_DOCKER_PROXY=` 可停用本项目指定的代理。修改后运行 `docker compose up -d --force-recreate --wait library`。其他主机部署时仅使用 `compose.yaml`。

## 输入需求与下载

在首页输入文献需求，按 Enter 发送。Shift + Enter 可换行。可以写明主题、年份、方法、排除条件和篇数，也可以直接输入 DOI。

### 我的文献库

新下载的正文通过 PDF 校验后写入 `data/literature/pdf/`，SQLite 索引在 `data/literature/library.sqlite`。正文以 SHA-256 分目录保存，重复内容只存一份。索引保留 DOI、来源、入库时间、文件长度、校验值和已有题录字段。按 DOI 关联不同检索中的同一篇论文，缺 DOI 时只按文献 ID 关联。评分、筛选理由和检索历史仍归各自任务。移除检索记录不会移除馆藏。

右上角「文献库」只显示标题和 DOI，也只按这两项检索。部署版的手动上传和新下载的正文都存入本站共享文献库，所有用户都可查看和下载。单篇和批量下载均先在服务器校验、入库，成功后浏览器才从文献库接收 PDF 或 ZIP。入库失败的文件不会交付。其他人检索相同 DOI 时可直接打开、下载或打包。检索词、筛选理由、评分和历史记录按浏览器隔离。旧版私有文件不会自动公开，原有 PMC 公开归档按 DOI 复用的规则不变。Windows 与服务器各自保存数据，发布代码不会同步文件。

点击「上传到共享库」可多选正文。文件名必须是 DOI 加 .pdf，将 DOI 的第一个斜杠写成下划线，例如 10.1021_acs.nanolett.4c02228.pdf。新上传的文献直接用 DOI 作标题，无需手动填写。共享库已有该 DOI 时跳过，个人库中的原文件和标题始终保留。文件名不合规范或文件损坏时跳过该篇，其他文件继续上传。上传期间可以关闭文献库弹窗，请保留网页。仅上传有权共享的文件。旧版私有上传不会自动公开，重新选择文件并共享上传即可贡献给全库。公网服务使用 HTTP，请勿通过它上传敏感资料。

手动上传按文件排队、分块写入，单篇没有固定大小上限。服务保留磁盘总容量的 15%（至少 2 GiB），公网全部会话的手动上传合计不超过所在磁盘容量的 20%。空间不足时停止写入并清理临时文件。原有 pdf_mb 配置仍用于外部来源下载。

文献库只收录正文 PDF。启动时从本实例原始库及有归属的网页历史补导已保存的 PDF，保留旧文件。手动扫描可执行 `docker compose exec library python app.py import-library`。独立批次可另加 `--manifest-dir data/01_top500`，只读取该目录 completion.csv 的 doi 和 main_file 两列，正文文件名须以 `__main.pdf` 结尾。只有 DOI 的记录以 DOI 作标题。旧版附件文件及索引保留在原处，不再导入、展示或提供下载。

### 缓存保留策略

在 `config/config.json` 中设置 `cache.local` 和 `cache.public`。本机 Docker 使用 local，带 `--public-host` 启动的网页服务使用 public。未设置这些字段的实例采用下表默认值。更改配置后重启服务。

| 字段 | 本机 | 公网 |
|---|---:|---:|
| auto_cleanup（后台定时清理） | false | true |
| history_days（检索任务保留天数） | 0，永久 | 30 |
| link_days（开放全文链接有效天数） | 30 | 7 |

天数填 0 表示不设期限。检索、续查、重试和提交下载任务会重置该检索的保留期。浏览历史、导出 CSV 和网页轮询不续期。首次启用时，缺少时间记录的历史任务从首次清理起算。后台清理在启动补导后执行，之后每天一次，遇到检索、下载或后台查找 PDF 时推迟。

到期后一起清除该任务的检索词、题录、AI 评分、检索方案、进度与运行日志。仅处理当前部署模式的网页记录，保留数据库空文件、正式馆藏、旧文件、升级备份和每日 API 用量。旧 PDF 尚未在同一用户馆藏中通过内容核对时，跳过整个任务。清除活动记录不会抹除升级时生成的历史备份。

无论是否开启定时清理，打开检索任务时都会检查链接有效期。过期直链会移除，若没有其他已知下载来源则回到「查找 PDF」。重新提交检索时可以再次检查。已入库正文永久保留。公网浏览器会话的有效期与检索记录保留期相互独立。

本机只读预览可执行 `docker compose exec library python app.py cache-status`。公网实例可在对应服务目录执行 `.runtime/bin/python app.py cache-status --profile public`。预览只检查命令所在实例，不访问外部服务。输出中的 queries、expired、links 和 skipped 分别表示检查的任务数、到期任务数、保留任务中过期的链接字段数和跳过的任务数。

**升级与恢复**  文献库模块位于自动发布已包含的 chemcrow_tools 包中。修改索引结构时在 catalog.py 的 MIGRATIONS 末尾追加 SQL。程序在提供服务前检查 SQLite user_version，升级前将已有索引、usage 和检索数据库在线备份到 `data/backups/`，校验备份后在事务中执行迁移，失败即回滚。备份不含 PDF，仍需定期独立备份完整 data 目录。若需降级到不兼容的版本，先停止服务并保留当前 data 副本，再按原相对路径恢复对应版本的数据库和程序，保留文献文件。单纯更新网页或应用代码无需重复导入批次。

### DOI 精确检索

粘贴 `10.1039/d6sc04912e`、`https://doi.org/10.1039/d6sc04912e` 或输入「帮我查找 DOI 为 10.1039/d6sc04912e 的论文」。多个 DOI 可以用换行、空格、逗号或分号分隔。输入框每次最多接收 4000 个字符。

系统忽略 DOI 大小写并合并重复项，按首次输入顺序展示结果。

1. 每次新检索仅按 DOI 检查当前文献库，跳过所有历史检索题录。馆藏命中且文件完整时直接读取正文，无需联网补查。
2. 将其余 DOI 分批并行提交给已启用的 Europe PMC 和 Semantic Scholar，按固定顺序合并两库的题录和下载信息。
3. 只有前两步都未能精确匹配的 DOI 才提交给 OpenAlex。页面分别显示本地命中数、两个免费库去重后的新增数、需补查的 DOI 数和实际 OpenAlex 请求次数。

只要题录的 DOI 精确匹配，即使没有摘要或 PDF 也视为命中。此模式不调用模型，不做摘要精筛，不受默认篇数和年份限制。未命中和渠道查询失败会分别提示，失败渠道可单独重试。检索不自动下载 PDF。勾选下载时仍按免费优先的原有流程查找全文，必要时会按 DOI 向 OpenAlex 补查。

### 主题检索

- 「给我十篇近五年的光氧化还原催化综述」会逐轮获取 OpenAlex 关键词、语义和 ChemCrow 检索结果，每轮去重后筛选摘要，达到 10 篇合格论文后返回得分最高的 10 篇。
- 「找 50 篇机器学习预测材料性能的文献，最后挑选十篇」会以 50 篇去重候选为上限，筛完整个候选池再取前 10 篇。即使第一轮已找到 10 篇合格论文，也会继续补齐候选池。
- 未指定最终篇数时默认找 10 篇，按相关性排序。检索结果用尽、接口受限、到达最大轮次或请求预算时展示已有结果。符合条件的文献不足时按实际篇数返回。

模型按研究对象匹配度 40 分、问题与方法匹配度 40 分、摘要证据充分性 20 分给出相关性分数。只有纳入判断和原文引文核对通过的论文进入结果。分数相同时优先显示命中渠道更多的论文，再按发表年份排序。旧记录可能没有评分。

点击左上角「文献助手」回到输入框。每次点击「检索文献」或按 Enter 都会新建一条记录，即使输入完全相同且上一次已成功。主题检索重新生成检索式，从第一页查询已启用的渠道，重新去重、评分和排序。新任务不沿用过去的候选、评分、分页或临时链接，每次按实际请求计入调用额度。

右上角「历史记录」可打开最近 30 条记录和原有库。打开历史只查看已有结果。后台补查、「重试失败渠道」和「继续筛选」仅在原任务内使用已保存的进度。

点击历史记录右侧的「删除」并确认，可删除该次检索，停止正在进行的后台补查，同时清除检索词、方案、候选题录、评分、分页、链接和运行日志。删除无法撤销。同名的其他记录、文献库中的 PDF 和每日调用计数保留。原有库不提供删除按钮。如果旧 PDF 尚未确认安全入库，系统会保留整条记录并提示原因。

### PDF 可用性和下载

启用多来源全文查找后，主题检索和 DOI 精确检索都会自动检查最终结果中尚未确认 PDF 且有链接或可查询标识符的论文，覆盖 OpenAlex、Europe PMC、Semantic Scholar、联合命中及本地缓存。先验证已有的开放全文链接，再查其他免费渠道。外部链接需通过公网地址限制及 PDF 文件头检查。免费渠道未确认、且尚无 OpenAlex 收录信息的 DOI 才会分批向 OpenAlex 补查 PDF 标记。页面将全文状态补查与题录补查分开统计。

检查阶段不保存 PDF。标记为可用的来源在实际下载时仍可能失效，下载后会校验完整文件并显示实际来源。未确认来源的论文不可勾选，全选也会跳过。后台确认来源后可勾选，已有的选择会保留。

检索结果在作者信息下方显示完整 DOI，点击可打开论文链接。每篇论文右侧提供单篇操作。

- 「下载 PDF」直接下载一份 PDF，无需勾选。浏览器收到文件后，弹窗会显示文件名和实际下载来源。已有文件从文献库读取，并标明原下载来源。下载失败时可单独重试。
- 「查找 PDF」在新标签页打开 DOI 对应的论文页面，缺少 DOI 时打开数据库记录。此按钮不发起下载，这类论文不能加入批量下载。

点击返回篇数旁的「导出 CSV」，即可单独保存当前检索或历史记录的全部返回结果，无需勾选或下载 PDF。主题检索按页面排名导出。DOI 检索按去重后的输入顺序列出，保留未命中和查询未完成的记录，格式无效的 DOI 附在末尾。表格包含检索内容与统计、题录、摘要、评分与依据、检索来源、PDF 状态及实际下载来源。后台检查尚未结束时，表格记录导出当时的状态。导出只读取本地记录，不调用外部 API。

在结果区勾选论文，点击「批量下载 PDF」。浏览器下载一个 ZIP，解压后同一文件夹内有 PDF 和「文献清单.csv」。单篇和批量下载均将 DOI 中的斜杠等 Windows 不允许的字符替换为下划线，过长时截短，批量重名时追加序号，缺少 DOI 时使用文献 ID。

清单按结果页顺序列出本批勾选的文献，包含完整 DOI、文件名、题录、相关性评分、入选理由、检索来源和实际下载来源。失败项保留原因，文件名留空。CSV 使用带 BOM 的 UTF-8 编码。打包时直接读取文献库 PDF，项目目录不另存导出副本。

## ChemCrow 联合检索

本项目移植了 [ChemCrow 0.3.20](https://pypi.org/project/chemcrow/0.3.20/) 的 LiteratureSearch 文献工具流程和查询提示词，保留上游 MIT 许可。实现位于 chemcrow_tools/。仅使用文献工具，没有运行完整的 LangChain Agent、反应工具或 Python 执行器。原版检索后立即下载并由 PaperQA 回答问题，这里改成先返回题录，接入现有摘要筛选和勾选下载。

ChemCrow 复用 model 段配置，单独生成一条英文查询并计入模型预算。已启用的补充来源共享这条查询，独立翻页，某一路失败时保留其他结果。原有 OpenAlex 布尔和语义检索保留。默认每轮每路最多 10 条，未配置 Semantic Scholar 密钥时合计最多 30 条原始记录，配置后最多 40 条。实际候选数量取决于命中、摘要、年份、去重及用户指定的候选池大小。模型每批筛 5 篇，增加来源会增加精筛调用。

| 检索来源 | 获取方式 |
|---|---|
| Europe PMC | 通过 [REST API](https://europepmc.org/RestfulWebService) 查找有摘要的记录。无需 PMCID、开放获取或 PDF 标记 |
| Semantic Scholar | [Graph API](https://api.semanticscholar.org/api-docs/) 相关性检索。未配置 SEMANTIC_SCHOLAR_API_KEY 时自动跳过该路检索和全文补查，不进行匿名请求或重试 |

候选按来源交替入库，按编号和 DOI 去重，保留命中渠道。预印本与已发表论文的 DOI 可能不同，不按相似标题强行合并。主题检索需要可用摘要才能自动精筛，DOI 精确检索不受此限制。

单篇和批量下载都先复用本地文件，随后优先尝试后台已验证的链接和题录中的开放全文链接（Semantic Scholar、Europe PMC、OpenAlex 主发表位置）。已有链接无需 Semantic Scholar 密钥即可使用。同一篇论文的相同链接在一次检查或下载中只走一遍，临时网络错误仍按重试策略处理。

外部全文链接返回浏览器验证页（响应头 cf-mitigated 为 challenge）时，程序立即切换来源。触发验证的主机暂停访问 5 分钟，若 Retry-After 要求更久则按其等待时间执行。冷却期间直接跳过该主机，不等待倒计时。跳转后只暂停实际触发验证的主机。后台 PDF 检查与单篇、批量下载共享当前进程的冷却状态，不影响题录检索和已入库文件。普通 403 仅跳过该链接。切换来源时页面显示进度，所有可用来源都失败后才在对应论文上显示具体原因。

未取得 PDF 时继续尝试 [PMC 公开归档](https://pmc.ncbi.nlm.nih.gov/tools/pmcaws/)、[bioRxiv 和 medRxiv](https://api.biorxiv.org/) 预印本、Europe PMC 和 [PubMed 开放全文链接](https://www.ncbi.nlm.nih.gov/sites/books/NBK25499/)，必要时再批量向 Semantic Scholar 补查。免费文件校验通过后立即保存，即使 OpenAlex 有正式版也可能优先保存预印本。免费渠道都未取得文件时才使用 OpenAlex 内容接口下载或按 DOI 补查，两种请求均计入 OpenAlex 预算。实际下载来源显示在卡片上。

网页在返回检索结果后继续在后台检查 PDF。此时可以查看摘要、勾选、批量下载或发起下一次检索。确认可用的论文会逐篇更新为「下载 PDF」，尚未确认时可用「查找 PDF」打开论文页面。点击下载时优先尝试已验证的免费直链，失败后继续尝试其他来源。命令行检索仍等待检查完成。

采用自动调用预算时，同一轮的 OpenAlex 关键词和语义检索可与补充来源并行，仍按原顺序合并、去重。摘要精筛最多并行两批，批量下载最多同时处理三篇。配置固定的模型或 OpenAlex 调用上限时，对应阶段按顺序执行，优先保留前面的批次和所选论文。

在本机 .env 设置 Semantic Scholar 的密钥并执行 `docker compose restart library` 即可恢复该渠道。清空密钥并重启可再次暂停。

~~~dotenv
SEMANTIC_SCHOLAR_API_KEY=
~~~

Europe PMC 和 Semantic Scholar 两路检索的连接超时均为 30 秒。Europe PMC 和 PMC 归档的读取超时为 120 秒，Semantic Scholar 为 30 秒。两路先并发检索，遇到连接或传输故障后，本次任务的后续重试和补充检索改为逐路执行。已开始的请求会继续完成。

本机 Docker 默认优先使用 Windows 代理。OpenAlex、Europe PMC、PubMed、Semantic Scholar 等指定数据库遇到超时、断连或 TLS 提前断开时，下一次只读请求可尝试直连该主机，最多保持 120 秒。直连失败则切回代理。证书校验失败不切换线路，不关闭证书验证。模型请求和外部论文链接不使用这种直连回退。要强制使用现有代理，可在本机 .env 设置 LIBRARY_DIRECT_FALLBACK=0 并重新创建容器。其他部署可通过 SEARCH_HTTPS_PROXY 指定补充检索的备用代理。

DOI 批次遇到临时连接故障，重试仍失败时先记录失败的 DOI，继续处理后续批次。连续两批失败、额度用尽、持续限流或证书错误会暂停该来源。Semantic Scholar 的请求会等待前一次响应，遇到 429 至少等待 4 秒。

Semantic Scholar 主题检索和 DOI 检索照常获取题录及开放链接。后台 PDF 检查和实际下载共用这些结果，只对仍缺少有效全文信息的记录按标识符去重补查，每批最多 20 篇。补查仅请求开放链接和外部标识符，核对匹配后写入本地记录。成功查询但没有链接的结果在服务当天内复用，次日仍未取得全文时可以重新补查。超时、接口报错和标识符不匹配不会被补查逻辑缓存为无全文。

百炼 dashscope.aliyuncs.com 的 qwen4-max 默认对主题检索方案使用严格 JSON Schema，摘要精筛继续使用原配置。可用 model.structured_output 显式开启或关闭严格模式。解析时会处理额外的 JSON 包装，仍检查必需的检索字段，遇到歧义时保留一次格式重试。

同一服务进程中的主题检索、DOI 补查、后台 PDF 检查和下载共享请求间隔。不同来源仍可并行。程序默认将 Semantic Scholar 的请求间隔设为至少 1.15 秒，PubMed 为 0.4 秒，Europe PMC 和 PMC 归档分别为 0.35 秒，大模型为 0.6 秒。OpenAlex 的题录和文件请求共用 0.25 秒的间隔，两次语义检索还需间隔至少 1.1 秒。其他 PDF 站点按主机名分别间隔 0.5 秒。这些是本项目的默认值。

收到 HTTP 429 或带 Retry-After 的 503 时，同一来源排队的请求一起等待，至少遵守 Retry-After。请求间隔逐次加倍，最多增至初始值的 8 倍，每连续成功 3 次恢复一级。若需等待超过 60 秒，当前请求提示稍后重试，不会提前向该来源重发。已发出的请求继续完成。此机制在进程内生效，其他服务、单独运行的命令行及共用密钥的其他应用不参与协调。

网页主题检索中，OpenAlex 关键词、OpenAlex 语义、Europe PMC 和 Semantic Scholar 遇到超时、断连或 HTTP 408、429、500、502、503、504 时，先显示其他渠道的筛选结果。后台只补查临时失败的页，最多 3 次，依次等待 3、8、15 秒，服务要求更久时遵守 Retry-After。补查与首次检索共用调用额度。页面自动更新进度、合并去重并重新排名。已提交的下载按原选择完成，后台 PDF 来源检查在补查结束后按最终排名进行。

切换页面不会中止补查，重新提交同一检索会取消旧任务。服务重启后不会自动续跑，可从历史记录手动重试。DOI 精确查询、命令行检索和文件下载仍按原策略最多重试 2 次，默认分别等待 2 秒和 4 秒。HTTP 限流不会触发代理切换。模型请求仅对明确的 429 限流自动进行网络重试，仍计入预算，超时不自动重发。明确的额度不足、权限错误和文件不存在会直接结束该来源的请求。

自动重试仍未成功时，可点某个失败渠道或「全部重试」。每个选中的渠道仅补查失败的那一页，已成功的渠道不会重新检索。继续沿用已有的英文查询和分页位置，按原有候选上限去重，新候选及尚未完成筛选的记录仍需模型精筛。每次 OpenAlex 请求都计入调用预算。下载中断会清理临时文件并重新下载该文件，已完成的文件会保留。

需要代理访问 PMC 归档时，可在本地 .env 配置 PMC_HTTPS_PROXY，普通直连环境留空。该参数只用于 PMC 归档，不能将本机 Docker Desktop 的代理地址复制到服务器。

## 配置与额度

在 config/config.json 修改下列设置。网页从输入提取条件，原有 research 和固定年份用于命令行文献库。每条需求在 data 中独立保存，所有库共享 data/usage.sqlite 的请求计数与检索历史。

| 配置 | 默认值 | 含义 |
|---|---:|---|
| search.default_count | 10 | 网页未指定最终篇数时的目标。用户明确要求的数量优先 |
| search.keyword_limit / search.semantic_limit | 各 10 | 每路每页条数，填 0 可关闭该路 |
| search.batch_size | 5 | 每次交给模型筛选的摘要数 |
| chemcrow.enabled | true | 启用 ChemCrow 联合召回，关闭后保留历史结果和已保存文件 |
| chemcrow.sources | 全部两路 | 可选 europepmc、semantic_scholar，至少保留一项 |
| chemcrow.page_size | 10 | 每个来源每页 1 至 50 篇，小任务自动缩减 |
| chemcrow.max_pages | 5 | 每个补充来源最多 1 至 100 页，仍受总轮次及模型预算限制 |
| fulltext.multi_source | true | 独立控制多来源全文查找，关闭后只下载已有 OpenAlex 路径的文件 |
| limits.max_rounds | auto | 按目标持续翻页，直到达标或可用结果耗尽 |
| limits.openalex_per_run | auto | 按实际检索、补查和下载需要发起请求 |
| limits.model_per_run | auto | 按待筛摘要批次调用，仅在同一任务内保留检索方案和已筛结果 |
| limits.openalex_per_day | auto | 由 OpenAlex 按账号的实际额度和限流规则处理 |
| limits.pdf_per_run / limits.pdf_mb | auto / 60 | 按勾选数量下载，PDF 单文件大小上限为 60 MB |

正式使用时，auto 按任务需求执行，页面显示实际调用次数。系统按目标篇数逐轮补查，指定候选池时先筛完去重候选再排名。当前使用 OpenAlex 页码分页，关键词最多可遍历 10,000 条结果，语义描述最多取 50 条。某一路接口失败或连续返回相同页时，继续使用其他可用检索结果。

如需固定上限，可把单项 auto 改成整数。openalex_per_day 填整数时按北京时间统计本项目当日请求次数。达到用户指定上限或服务端拒绝请求时，已完成的结果会保留。

自动化测试使用临时数据库和模拟接口，禁止外部 HTTP 请求。测试中的小额调用上限只用于验证边界条件。

## 切换模型

本机 .env 保存 OPENALEX_API_KEY 与 DASHSCOPE_API_KEY。进程环境变量优先，修改密钥后在项目目录执行 docker compose up -d --force-recreate --wait。不要分享 .env。默认使用北京百炼兼容接口的 qwen4-max。API 参数见[百炼文档](https://help.aliyun.com/zh/model-studio/qwen4-max)。

其他 OpenAI Chat Completions 兼容服务可在 .env 增加独立变量，例如 OTHER_LLM_KEY，再将 config/config.json 的 model 段改成相应配置，重启服务。base_url 填到版本路径，程序拼接 /chat/completions。模型需能按指令输出 JSON。

~~~json
{
  "base_url": "https://example.org/v1",
  "model": "your-model-id",
  "key_env": "OTHER_LLM_KEY",
  "extra_body": {}
}
~~~

研究条件、代表论文文本和候选论文标题与摘要会发送给配置的模型服务。关键词和语义描述用于 OpenAlex 检索。补充来源收到英文查询和检索条件。下载时会将文献标识符提交给相应的全文服务。

## Docker 命令

在项目目录执行。修改 Python 源码、网页或依赖后，重新构建镜像。下列文献命令操作配置文件中的原有库，网页查询结果可在历史记录中访问。

| 命令 | 功能 |
| --- | --- |
| docker compose up -d --wait | 启动文献库 |
| docker compose up -d --build --wait | 重新构建并启动 |
| docker compose stop | 停止文献库 |
| docker compose ps | 检查服务状态 |
| docker compose logs --tail 50 | 查看最近日志 |
| docker compose exec library python app.py status | 查看本地库和今日使用量 |
| docker compose exec library python app.py plan | 生成或读取检索方案 |
| docker compose exec library python app.py run | 检索并筛选 |
| docker compose exec library python app.py update | 增量更新及补查全文状态 |
| docker compose exec library python app.py resume | 从待筛选队列继续并下载 |
| docker compose exec library python app.py download | 下载和重试 |
| docker compose exec library python app.py refresh | 补查全文状态 |
| docker compose exec library python -m unittest -v | 使用临时库做离线测试 |

启动和健康检查仅访问本地页面。若使用 Windows 任务计划程序，可在项目目录中定期执行 docker compose exec -T library python app.py update，执行时需要容器已启动。

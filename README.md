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

### DOI 精确检索

粘贴 `10.1039/d6sc04912e`、`https://doi.org/10.1039/d6sc04912e` 或输入「帮我查找 DOI 为 10.1039/d6sc04912e 的论文」。多个 DOI 可以用换行、空格、逗号或分号分隔。输入框每次最多接收 4000 个字符。

系统忽略 DOI 大小写并合并重复项，按首次输入顺序展示结果。

1. 先从当前记录和同一用户可见的检索历史中按 DOI 查找本地题录。命中的论文无需联网查询。
2. 将其余 DOI 分批并行提交给已启用的 Europe PMC 和 Semantic Scholar，按固定顺序合并两库的题录和下载信息。
3. 只有前两步都未能精确匹配的 DOI 才提交给 OpenAlex。页面分别显示本地命中数、两个免费库去重后的新增数、需补查的 DOI 数和实际 OpenAlex 请求次数。

只要题录的 DOI 精确匹配，即使没有摘要或 PDF 也视为命中。此模式不调用模型，不做摘要精筛，不受默认篇数和年份限制。未命中和渠道查询失败会分别提示，失败渠道可单独重试。检索不自动下载 PDF。勾选下载时仍按免费优先的原有流程查找全文，必要时会按 DOI 向 OpenAlex 补查。

### 主题检索

- 「给我十篇近五年的光氧化还原催化综述」会逐轮获取 OpenAlex 关键词、语义和 ChemCrow 检索结果，每轮去重后筛选摘要，达到 10 篇合格论文后返回得分最高的 10 篇。
- 「找 50 篇机器学习预测材料性能的文献，最后挑选十篇」会以 50 篇去重候选为上限，筛完整个候选池再取前 10 篇。即使第一轮已找到 10 篇合格论文，也会继续补齐候选池。
- 未指定最终篇数时默认找 10 篇，按相关性排序。检索结果用尽、接口受限、到达最大轮次或请求预算时展示已有结果。符合条件的文献不足时按实际篇数返回。

模型按研究对象匹配度 40 分、问题与方法匹配度 40 分、摘要证据充分性 20 分给出相关性分数。只有纳入判断和原文引文核对通过的论文进入结果。分数相同时优先显示命中渠道更多的论文，再按发表年份排序。旧记录可能没有评分。

点击左上角「文献助手」回到输入框。右上角「历史记录」可打开最近 30 条需求和原有库。相同需求复用已筛选文献，有数量目标的检索可以从记录的页码继续。模型中断后可点击「继续筛选」。

### PDF 可用性和下载

启用多来源全文查找后，主题检索和 DOI 精确检索都会自动检查最终结果中由 Semantic Scholar 命中且尚未确认 PDF 的论文。先检查可用的 PMC 归档、预印本、Semantic Scholar 开放链接、Europe PMC 和 PubMed。外部链接需通过公网地址限制及 PDF 文件头检查。免费渠道未确认、且尚无 OpenAlex 收录信息的 DOI 才会分批向 OpenAlex 补查 PDF 标记。页面将全文状态补查与题录补查分开统计。

检查阶段不保存 PDF。标记为可用的来源在实际下载时仍可能失效，下载后会校验完整文件并显示实际来源。未确认时保留「查找 PDF」和批量下载选项。打开历史记录不会触发外部请求，重新提交原问题可检查旧记录。

检索结果在作者信息下方显示完整 DOI，点击可打开论文链接。每篇论文右侧提供单篇操作。

- 「下载 PDF」直接下载一份 PDF，无需勾选。浏览器收到文件后，弹窗会显示文件名和实际下载来源。已有文件会复用缓存，并标明原下载来源。下载失败时可单独重试。
- 「查找 PDF」在新标签页打开 DOI 对应的论文页面，缺少 DOI 时打开数据库记录。此按钮不发起后台下载。需要自动查找免费全文时仍可勾选后使用批量下载。

在结果区勾选论文，点击「批量下载 PDF」。浏览器下载一个 ZIP，解压后同一文件夹内有 PDF 和「文献清单.csv」。单篇和批量下载均将 DOI 中的斜杠等 Windows 不允许的字符替换为下划线，过长时截短，批量重名时追加序号，缺少 DOI 时使用文献 ID。

清单按结果页顺序列出本批勾选的文献，包含完整 DOI、文件名、题录、相关性评分、入选理由、检索来源和实际下载来源。失败项保留原因，文件名留空。CSV 使用带 BOM 的 UTF-8 编码。打包时复用文献库原有 PDF 缓存，项目目录不另存导出副本。

## ChemCrow 联合检索

本项目移植了 [ChemCrow 0.3.20](https://pypi.org/project/chemcrow/0.3.20/) 的 LiteratureSearch 文献工具流程和查询提示词，保留上游 MIT 许可。实现位于 chemcrow_tools/。仅使用文献工具，没有运行完整的 LangChain Agent、反应工具或 Python 执行器。原版检索后立即下载并由 PaperQA 回答问题，这里改成先返回题录，接入现有摘要筛选和勾选下载。

ChemCrow 复用 model 段配置，单独生成一条英文查询并计入模型预算。已启用的补充来源共享这条查询，独立翻页，某一路失败时保留其他结果。原有 OpenAlex 布尔和语义检索保留。默认每轮每路最多 10 条，未配置 Semantic Scholar 密钥时合计最多 30 条原始记录，配置后最多 40 条。实际候选数量取决于命中、摘要、年份、去重及用户指定的候选池大小。模型每批筛 5 篇，增加来源会增加精筛调用。

| 检索来源 | 获取方式 |
|---|---|
| Europe PMC | 通过 [REST API](https://europepmc.org/RestfulWebService) 查找有摘要的记录。无需 PMCID、开放获取或 PDF 标记 |
| Semantic Scholar | [Graph API](https://api.semanticscholar.org/api-docs/) 相关性检索。未配置 SEMANTIC_SCHOLAR_API_KEY 时自动跳过该路检索和全文补查，不进行匿名请求或重试 |

候选按来源交替入库，按编号和 DOI 去重，保留命中渠道。预印本与已发表论文的 DOI 可能不同，不按相似标题强行合并。可用摘要是自动精筛的必要条件。仅打开历史、检索或查看结果均不会触发全文查找。卡片上的「查找 PDF」可以勾选，表示尚未确认能获取文件。

多来源 PDF 下载按篇优先使用免费渠道。先复用本地文件，再按已有标识符依次尝试 [PMC 公开归档](https://pmc.ncbi.nlm.nih.gov/tools/pmcaws/)、[bioRxiv 和 medRxiv](https://api.biorxiv.org/) 预印本、Europe PMC、[PubMed 开放全文链接](https://www.ncbi.nlm.nih.gov/sites/books/NBK25499/)和 Semantic Scholar。免费文件校验通过后立即保存，即使 OpenAlex 有正式版也可能优先保存预印本。免费渠道都未取得文件时才使用 OpenAlex 下载或按 DOI 补查，两种请求均计入 OpenAlex 预算。实际下载来源显示在卡片上。

网页在返回检索结果后继续在后台检查 PDF。此时可以查看摘要、勾选、批量下载或发起下一次检索。确认可用的论文会逐篇更新为「下载 PDF」，尚未确认时可用「查找 PDF」打开论文页面。点击下载时优先尝试已验证的免费直链，失败后继续尝试其他来源。命令行检索仍等待检查完成。

采用自动调用预算时，同一轮的 OpenAlex 关键词和语义检索可与补充来源并行，仍按原顺序合并、去重。摘要精筛最多并行两批，批量下载最多同时处理三篇。配置固定的模型或 OpenAlex 调用上限时，对应阶段按顺序执行，优先保留前面的批次和所选论文。

在本机 .env 设置 Semantic Scholar 的密钥并执行 `docker compose restart library` 即可恢复该渠道。清空密钥并重启可再次暂停。

~~~dotenv
SEMANTIC_SCHOLAR_API_KEY=
~~~

Europe PMC 和 Semantic Scholar 两路检索的连接超时均为 30 秒。Europe PMC 和 PMC 归档的读取超时为 120 秒，Semantic Scholar 为 30 秒。两路先并发检索，遇到连接或传输故障后，本次任务的后续重试和补充检索改为逐路执行。已开始的请求会继续完成。

本机 .env 的 SEARCH_HTTPS_PROXY 可指定两路检索的备用代理。默认先用常规网络，遇到超时或断连则尝试代理，代理也连接失败时切回常规网络。留空表示只用常规网络。Docker Desktop 本机可设为 http://host.docker.internal:<port>。仅使用可信代理，修改后重启容器。这个设置独立于 PMC 归档、OpenAlex 和模型的网络配置。

遇到超时、断连或 HTTP 408、429、500、502、503、504，最多自动重试 2 次，默认分别等待 2 秒和 4 秒。HTTP 限流不会触发代理切换。服务要求更长的等待时间时按 Retry-After 等待，超过 60 秒则提示稍后重试。明确的额度不足、权限错误和文件不存在会直接结束该来源的请求。

结果页区分历史候选、本次新增候选及实际返回文献中的新入选数量。自动重试仍未成功时，可点某个失败渠道或「全部重试」。每个选中的渠道仅补查失败的那一页，已成功的渠道不会重新检索。继续沿用已有的英文查询和分页位置，按原有候选上限去重，新候选及尚未完成筛选的记录仍需模型精筛。每次 OpenAlex 请求都计入调用预算。下载中断会清理临时文件并重新下载该文件，已完成的文件会保留。

打开历史不会触发检索。对已达标、未限定候选池的旧任务重新提交相同问题，会补查一次此前未运行的 ChemCrow 路径。已完成的联合任务会复用结果。需要代理访问 PMC 归档时，可在本地 .env 配置 PMC_HTTPS_PROXY，普通直连环境留空。该参数只用于 PMC 归档，不能将本机 Docker Desktop 的代理地址复制到服务器。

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
| limits.model_per_run | auto | 按待筛摘要批次调用，复用检索方案和已筛结果 |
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

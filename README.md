# PubMed 检索与 PDF 归档

## Windows 和 Linux 快速启动

程序根据当前 Python 的 `sys.platform` 自动选择文件锁、PDF 归档方式、浏览器默认代理和任务恢复命令。每台机器首次部署时在项目目录创建自己的虚拟环境，pip 会按系统选择依赖。

### Windows（PowerShell）

在项目目录打开 PowerShell，直接调用虚拟环境里的 Python。已配置好 `.venv` 时从第三行开始。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 -m runner --help
.\.venv\Scripts\python.exe -X utf8 -m runner --query 'exercise[Title] AND 2024[dp]' --limit 5 --collect
```

### Linux（Bash）

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m runner --help
```

浏览器补采需要安装 Chrome 并在图形桌面运行。新启动的 Chrome 在 Windows 默认使用 `http://127.0.0.1:7897`，Linux 默认使用 `http://127.0.0.1:7890`。环境变量 `ARTICLE_CHROME_PROXY` 优先于默认值。中断后可在项目目录粘贴程序打印的恢复命令，程序会使用发起任务的 Python 解释器。

下文 Bash 示例中的 `python3` 在 PowerShell 中可替换为 `.\.venv\Scripts\python.exe -X utf8`，多行命令合并成一行并去掉行尾反斜杠。

## 一次运行三个模块

在项目目录使用 `runner --collect` 依次运行题录检索、开放获取 PDF 下载和浏览器补采。可通过环境变量 `OPENALEX_API_KEY` 提高 OpenAlex 的查询额度。[OpenAlex API 认证](https://help.openalex.org/api/authentication/)

```bash
python3 -m runner \
  --query '"exercise"[Title] AND "blood pressure"[Title] AND 2024[dp]' \
  --limit 20 --collect
```

Runner 每次新建任务都会在 `runs/` 下创建一个唯一的任务目录。完整题录 `pubmed_results.csv`、模块 2 的 `download_report.csv` 和模块 3 的 `remaining.csv` 默认保存在同一目录。PDF 和归档索引保存在 `sources/`。`--output` 可指定完整题录的导出位置，`--fetch-batch-size` 控制 EFetch 批大小，`--timeout` 控制模块 2 的 HTTP 超时。PubMed 检索或写入失败时，流程停在第一步。

### 从已有 CSV 开始运行

已有题录时，可以跳过 PubMed 检索。两个 CSV 入口都会运行到模块 3，无需加 `--collect`。默认按站点配置选择机构，可通过 `--institution szu` 限定深圳大学。

```bash
# 模块 2 → 模块 3，省略 --start-module 时也从模块 2 开始
python3 -m runner --start-module 2 --csv "runs/<原任务目录>/pubmed_results.csv"

# 只运行模块 3，直接读取缺件清单
python3 -m runner --start-module 3 --csv "runs/<原任务目录>/download_report.csv" --institution szu
```

输入使用带表头的 UTF-8 CSV，须包含 `title` 列。建议沿用模块 1 或 2 导出的列，特别是 `doi`、`pmcid` 和 `nlm_id`。模块 2 入口缺少 `serial_no` 列时，编排器会在副本中按非空记录从 1 起编号。模块 3 入口要求保留 `serial_no` 列，可使用 `download_report.csv` 或上次的 `remaining.csv`。

每次导入会在新的任务目录中保存输入副本和 `run.json`，原文件保持原样。最终仍缺 PDF 的题录保存在新任务目录的 `remaining.csv`。如需共用已有归档，请传入相同的 `--sources-dir`。只运行模块 2 时可单独使用 `python3 -m oa_download --csv "题录.csv"`。

### 中断后继续下载

新建任务时，Runner 会打印任务目录并在其中写入 `run.json`。按 Ctrl+C 停止后，或进程异常退出后，指定**原任务目录**继续：

```bash
python3 -m runner --resume "runs/<任务目录>"
```

恢复会沿用原题录、序号、归档目录和机构设置。CSV 任务会核对任务目录内的输入副本，从原来的起始模块继续，不重新读取外部 CSV。从模块 3 开始的任务恢复时也不会执行前两个模块。可以调整并发数、超时等运行参数，也可以用 `--collect` 给之前只做开放获取下载的任务增加模块 3。请勿同时启动同一任务的多个副本。修改或移动已记录的原始题录后，Runner 会停止恢复，防止把不同批次的序号混在一起。

- 完整题录已导出时跳过 PubMed 检索。导出中断时用原检索式重新检索。旧任务没有 `run.json` 时，目录中需有完整的 `pubmed_results.csv`，若原先使用自定义归档，第一次恢复时也要传入原来的 `--sources-dir` 和需要的机构参数。
- 模块 2 中断后，从完整题录重新核对归档，只查询和下载仍缺失的论文。若模块 2 已无错误地跑完，Runner 会核对报告和已有 PDF，再决定是否直接进入模块 3。缺件报告缺失、被修改，或原先入库的 PDF 丢失、校验失败时，会重新核对模块 2。
- 模块 3 从原始缺件清单恢复，跳过已经有效入库的文章。权限不足、失败或尚未处理的文章会重新尝试。Chrome 会重新打开，登录和人机验证可能再次出现。中断时尚未下载完的单篇 PDF 会从头下载。
- 单独运行模块 2 或 3 时，重新使用原来的 `--csv` 和 `--sources-dir` 即可按篇恢复。模块 2 的续传缓存放在 `download_report.csv` 同级的 `.oa-partials/` 下。外部 CSV 默认每次都会新建任务目录，若要复用缓存，请同时用 `--output` 指定上次的报告路径。

模块 2 会为中断的 HTTP 下载保留已接收的字节。相同下载地址具有强 ETag 且服务器支持 Range 时，程序用 `If-Range` 核对版本后接续下载。版本变化、无可靠标记或续传范围不符时会从头获取。缓存可以在任务停止后删除，已入库的 PDF 不受影响。

### 指定 PDF 归档目录

编排器、模块 2 和模块 3 都支持 `--sources-dir`。它指定归档根目录，下面直接存放期刊目录和 `.oa-index.sqlite3`。默认使用项目下的 `sources/`。相对路径以运行命令时的工作目录为准，缺少的目录会自动创建。

```bash
python3 -m runner --query 'cancer[Title]' --limit 20 --collect --sources-dir "/data/papers"
```

编排器会把同一路径传给两个下载模块。分开运行时，两次都指定相同目录才能共用索引、跳过已归档的 PDF：

```bash
python3 -m oa_download --csv "runs/<任务目录>/pubmed_results.csv" --sources-dir "/data/papers"
python3 -m oa_collect --csv "runs/<任务目录>/download_report.csv" --sources-dir "/data/papers"
```

切换目录不会迁移旧归档。CSV 报告仍默认保存在任务目录中。模块 3 使用 `--test --sources-dir /data/papers` 时会在该目录下创建独立的 `module3-test-*` 子目录，不读写正式索引。

### 期刊目录和 NLM ID

模块 1 从 PubMed XML 的 `MedlineJournalInfo/NlmUniqueID` 提取 `nlm_id`，按文本保存，保留前导零和字母。模块 2、3 使用同一个归档根目录时，共用 `.oa-index.sqlite3` 中的 `journals` 表。表中每个 `nlm_id` 只对应一个相对目录 `directory`，`title` 记录期刊名称。`papers.nlm_id` 关联这张表。可用下面的查询查看每个目录的论文数：

```sql
SELECT j.nlm_id, j.title, j.directory, COUNT(p.rowid) AS papers
FROM journals AS j LEFT JOIN papers AS p USING (nlm_id)
GROUP BY j.nlm_id ORDER BY j.directory;
```

同一 ID 的全名、简称或不同大小写沿用首次登记的目录。不同 ID 的期刊名相同，或清理禁用字符、截短后重名时，新目录会追加 `[NLM ID]`。没有 NLM ID 的新条目单独放入 `Unassigned/`，不按刊名推断归属。目录名由索引维护，请勿直接在文件管理器中改名。

论文查重优先使用 DOI、PMID、PMCID；题录匹配使用标题、第一作者和期刊标识，有 NLM ID 时使用该 ID，缺失时用来源文本。期刊 ID 相同仅表示属于同一本刊，不能单独作为论文的查重依据。

## 单独抓取 PubMed 论文元数据

需要 Python 3.10 或更新版本，无第三方依赖。在项目目录运行以下命令。

```bash
python3 -m pubmed_fetch \
  --query '"exercise"[Title] AND "blood pressure"[Title] AND 2024[dp]' \
  --limit 20
```

单独检索 PubMed 时，默认在新的任务目录中保存 `pubmed_results.csv`，也可通过 `--output` 指定导出位置。

`--query` 接受 PubMed 检索表达式，支持 `AND`、`OR`、字段标签和日期范围。省略 `--limit` 时会抓取全部命中记录。单次查询最多可取 10,000 条，超出时可通过 `[dp]` 日期范围缩小查询，或用 `--limit` 取前若干条。`--batch-size` 默认每批 200 条。可通过 `--email` 或 `NCBI_EMAIL` 提供联系邮箱。已有 NCBI API Key 时，可通过 `NCBI_API_KEY` 环境变量传入。 [NCBI E-utilities 参数文档](https://www.ncbi.nlm.nih.gov/sites/books/NBK25499/)

输出为 UTF-8 CSV，首行是表头，之后每行是一条文献。首列 `serial_no` 从 1 开始按行编号。后续列为 `pmid`、`title`（标题）、`first_author`（第一作者）、`source`（期刊名或书名）、`publication_year`（发表年份）、`doi`、`pmcid`、`pubmed_url`（PubMed 链接）和 `nlm_id`（NLM 期刊唯一标识）。缺失值留空。零命中时只写表头。批次抓取失败或缺少记录时，程序以非零状态退出并保留已有输出文件。

后续 pipeline 可以直接调用 Python 接口。

```python
from pubmed_fetch import fetch_pubmed, write_csv

result = fetch_pubmed('"blood pressure"[Title] AND 2024[dp]', limit=20)
write_csv(result, 'pubmed_results.csv')
```

## 下载开放获取 PDF

模块 2 使用 `curl_cffi` 查询和流式下载，请求使用 `impersonate="chrome"`，请求头由库生成。OpenAlex 支持无需密钥的基础查询，批量运行时可设置 `OPENALEX_API_KEY`。[OpenAlex API 认证](https://help.openalex.org/api/authentication/)

编排器和模块 2 均可用 `--openalex-api-key` 指定本次运行的密钥。显式参数优先于环境变量 `OPENALEX_API_KEY`。密钥不会写入 `run.json`，用 `--resume` 恢复时若还需查询 OpenAlex，请重新传入或设置环境变量。命令行参数可能出现在进程列表中，定时任务建议使用环境变量。

```bash
python3 -m runner --query 'cancer[Title]' --limit 20 --openalex-api-key "$OPENALEX_API_KEY"
python3 -m oa_download --csv "题录.csv" --openalex-api-key "$OPENALEX_API_KEY"
```

OpenAlex 元数据查询默认直连。需要使用环境中的代理配置时，向 `oa_download` 或 `runner` 传入 `--no-openalex-direct`。PMC 查询和 PDF 下载按环境中的网络配置发起请求。

```bash
python3 -m oa_download --csv "runs/<任务目录>/pubmed_results.csv" --pmc-workers 8 --download-workers 5
```

如果输入是项目中的现有题录，例如 `--csv verification_pubmed.csv`，模块 2 会在 `runs/` 下为它创建新的任务目录。

有 PMCID 时，由 `--pmc-workers` 指定的线程池查询 PMC 云档案并下载开放获取子集内的 PDF，默认 8 个线程。云档案查不到可下载 PDF 的题录加入 OpenAlex 查询队列。有 DOI 就和其他 DOI 一起查，缺 DOI 时用 `ids.pmcid` 另行分批查询。NCBI 已停用旧的 OA Web Service 和 FTP 全文包服务。[PMC 服务迁移公告](https://pmc.ncbi.nlm.nih.gov/about/new-in-pmc/) · [OpenAlex 查询字段](https://help.openalex.org/api/filtering/)

OpenAlex 将无 PMCID 的 DOI 和 PMC 云档案查不到 PDF 的题录一起处理。`/works` 接口每批查询最多 100 条同类型标识符，并设置 `per_page=100`。每批发现的候选交给 `--download-workers` 控制的下载池，默认 5 个线程。自动下载按 `best_oa_location.pdf_url`、`locations` 内其他开放 PDF 直链的顺序尝试，适用的开放状态为 `diamond`、`gold`、`hybrid`、`green` 或 `bronze`。[OpenAlex 开放获取字段](https://help.openalex.org/data/works/open-access/) · [PMC 自动获取接口](https://pmc.ncbi.nlm.nih.gov/tools/developers/)

查询或下载请求遇到 DNS 解析失败、TLS 连接或接收异常、超时（含 HTTP 408、504）时，分别等待 1、2、4 秒，最多重试 3 次。收到 HTTP 403 时，本轮直接将该篇题录保留在未下载清单中，并结束这篇文章的候选链接尝试。

下载结束后，程序校验文件头 `%PDF-` 和末尾 4 KiB 内的 `%%EOF`。通过检查的 PDF 保存在 `sources/<期刊>/<编号>/<serial_no>-<论文标题>.pdf`，编号从 `0` 开始，每个编号目录最多 999 篇。程序使用 `sources/.oa-index.sqlite3` 保存归档索引和来源，再次运行时跳过已有的有效 PDF。模块 2 处理全部去重题录，模块 3 默认处理缺件清单中的全部题录。需要限制检索数量时，在模块 1 或编排器中使用 `--limit`。

任务目录中的 `download_report.csv` 保留仍缺 PDF 的原始题录列、顺序和 `serial_no`，并附加 `open_access` 和 `pdf_url`。有 PMCID 或 OpenAlex 返回 `open_access.is_oa=true` 时标为 `yes`，OpenAlex 明确返回 `false` 时标为 `no`，缺少查询依据时标为 `unknown`。有有效 PMCID 时，`pdf_url` 写为 `https://pmc.ncbi.nlm.nih.gov/articles/<PMCID>/`。否则有有效 DOI 时写为 `https://doi.org/<DOI>`，两个标识符都缺失或无效时留空。清单可以直接再次作为 `--csv` 输入。

## 用 Chrome 补齐剩余 PDF

模块 3 是流水线的最后一步。在可操作 Chrome 的图形桌面中安装 `requirements.txt` 的 Python 依赖后，可以单独运行。

```bash
python3 -m oa_collect --csv "runs/<任务目录>/download_report.csv"
python3 -m oa_collect --csv "runs/<任务目录>/download_report.csv" --workers 3 --page-timeout 180
python3 -m oa_collect --csv "runs/<任务目录>/download_report.csv" --test --serial 34 --serial 295
```

省略 `--csv` 时，模块 3 读取最近生成的 `download_report.csv`。所有有有效 DOI 且仍缺 PDF 的题录按清单顺序进入同一队列，包括开放获取状态为 `yes`、`no`、`unknown` 或缺失的题录。模块先检查出版商页面提供的 PDF，Cell、ScienceDirect、The Lancet 和 Wiley 需要机构权限时进入相应的登录流程。模块 3 只通过 DOI 下载。旧清单中也可从 `pdf_url` 的 DOI 链接提取标识符。没有 DOI 的题录直接跳过，DOI 下载失败的题录保留在缺件清单中。使用 `--workers N` 时，N 个浏览器各自使用独立的临时用户数据目录并发消费同一个队列；完成顺序可能与清单顺序不同，但 `remaining.csv` 仍按输入顺序输出。

DOI 可直接触发浏览器下载，或者跳转到出版商页面。Cell 和 The Lancet 提供 **Download PDF** 时点击该入口。Cell 同时提供标准和扩展版本时选择 **Extended PDF**。Cell 和 The Lancet 的 **Get Access**、ScienceDirect 的 **Access through your organization** 会进入 Elsevier 的机构选择流程。ScienceDirect 使用文章页面的 **View PDF**。遇到 Elsevier 的 Cookie 提示时，依次点击 **Cookie settings** 和 **Confirm my choices**。若 Elsevier 已记住所选机构，则继续使用该机构，否则搜索所选学校的英文名称并核对结果。认证返回后再次核对 DOI。ESMO Open 使用当前文章的正文 PDF。

Wiley 主站及其子站（包括 Pathology 和美国癌症协会期刊）共用 PDF 阅读器流程。需要机构访问时从当前站点通过 Wiley 官方 SSO 转到所选学校的统一身份认证页面，返回后核对 DOI。若 Wiley 仍明确提示无订阅权限或禁用下载，程序会记录并跳过，将题录保留在缺件清单。

Nature 先处理 Cookie 提示，页面提供 **Download PDF** 时直接下载。页面明确提示当前机构无权访问时，跳过并将题录保留在缺件清单。普通订阅提示可通过 **Access through your institution** 选择指定学校，认证返回后核对 DOI 再下载。

Springer Link 处理 Cookie 提示后，点击与当前 DOI 对应的 **Download PDF**。订阅文章通过 **Log in via an institution** 选择指定学校，认证返回后再次检查下载入口。若页面仍提示需要订阅，程序会记录、跳过，并将题录保留在缺件清单。

### 模块 3 的域名和授权账号配额

模块 3 和 Runner 在执行模块 3 时默认读取项目内的 [config/domain_limits.json](config/domain_limits.json)，从其他工作目录启动也生效。`--domain-limits FILE` 可以指定另一份完整策略。续跑优先沿用任务记录中的路径。默认文件缺失或校验失败时停止派发。

每次运行默认启用 4 个浏览器。用 `--workers 2` 启用两个浏览器，谁先空闲就由谁领取下一篇可采集的文章。默认配置列出 36 个出版商站点，`www` 和已确认的下载别名共用规则。多数站点最小间隔 180 秒。Cell 和 AACR 使用文件里的单独限制，Elsevier 旗下站点还遵守组内启动间隔。未列出的 Wiley 和 AACR 期刊子域沿用各自的默认站点限额。DOI 中转、学校认证和 WebVPN 入口不单列为期刊站点。

默认配置中的 `fudan` 和 `szu` 分别引用复旦和深大已有的本机登录配置。内部 ID `fudan-default` 与 `szu-default` 直接使用原学校登录文件，修改别名、更新密码时请保留这两个 ID。每个站点下每个列入的账号按最近 1 小时成功取得 2 篇不同正文 PDF 计量。站点和出版商组的访问限制仍同时生效。

```bash
python3 -m runner --start-module 2 --csv papers.csv --collect-workers 2
python3 -m oa_collect --csv download_report.csv --workers 2
python3 -m runner --resume runs/任务目录
```

- `global`、`groups`、`sites` 分别约束全机、共享出版商和独立站点。`default` 提供站点默认值，`min_gap_seconds` 限制启动间隔。随附配置只用 `per_account.windows` 统计成功下载的篇数。自定义配置仍可显式设置访问窗口。`institutions` 按学校限制机构访问。原浏览器间隔仍生效。
- 窗口默认按最近 `seconds` 秒滚动，范围为 1 至 604800 秒。需要固定窗口时，指定 `"mode": "fixed"`，以 Unix 时间为基准，可加 `offset_seconds`。例如每日北京时间零点重置用 `seconds=86400`、`offset_seconds=57600`。
- `accounts` 中的别名对应稳定的内部 `id` 和学校。仅在明确获准独立使用并允许自动分配的站点填写 `account_order` 和 `per_account`。账号限额按站点、内部 ID 和成功取得的不同论文计算。进入机构访问前预留，正文 PDF 校验通过即结算，归档失败可从任务内的暂存文件恢复。未使用机构账号直接取得的开放 PDF 不占账号配额。失败释放预留，满额才按顺序分配下一账号。验证、限流和权限问题不会触发换号。`--institution` 限定机构，`--account` 固定别名。
- 交互保存命名账号可用 `python3 -m oa_collect --account fudan --save-login`。按账号分别保存，勿将用户名或密码写进配额文件。没有站点账号列表时沿用单机构配置。命名账号须对应独立的真实身份，手工登录时请核对账号。
- `aliases` 只合并明确指定的主机名。`journals` 可填 NLM ID 到主机名的映射，例如 `{"1234567": "example.org"}`。自动学习的期刊落地记录保存 30 天。能预测站点时先检查配额，未知目标可并行打开，落地后按实际站点重新检查。访问窗口已满、成功下载配额已满或剩余名额由在途下载占用时，文章留队等待。下载结算或窗口恢复后重新检查配额。
- `order` 默认为 `ready_first`，也可设为 `strict` 严格按输入启动。等待访问窗口、下载配额、在途结算或验证暂停恢复时，空闲浏览器优先采集其他可运行文章。其他空闲等待受 `max_idle_seconds` 限制，默认 300 秒。显式设为 0 时，全部浏览器空闲后立即保存延期状态。配额等待和人工验证超时可反复排队，实际启动次数仅用于报告，派发前的等待不计次数。人工验证沿用现有等待流程。
- 同一采集进程内，同站点连续 3 次采集失败会触发“连续故障”，暂停向该站点派发新任务 5 分钟。其他进程独立计数，重启后重新计数。
- 本机同一系统用户的账本默认位于 `~/.local/state/article-projects/module3-limits.sqlite3`，遵循 `XDG_STATE_HOME`。独立测试同样占用配额。恢复时沿用 `run.json` 中的策略路径和账号选择。修改策略后先核对，再用 `--resume runs/任务目录 --accept-limit-changes` 按新窗口重算。历史记录保留七天，不能通过更换归档目录重置。
- 任务目录下的 `remaining.csv` 保留全部缺件。`article_report.csv` 按输入顺序记录预测站点、实际站点、进入机构流程时的学校及延期原因。采集失败时，终端和逐篇报告会同时记录异常类型及消息（`error_message`）、当前域名（`current_domain`）和最后操作（`last_action`）。标签页断开时沿用最后观察到的域名，`domain_report.csv` 给出各站点和账号窗口用量。`collection_summary.json` 提供 UTC 时间 `next_at` 和人工处理标志 `needs_attention`。退出码 0 表示调度结束，1 表示错误，2 表示配额延期，130 表示人工中断。有失败时优先返回 1。

### 选择机构登录

新启动的 Chrome 对国内高校（`edu.cn` 及其子域名）、CARSI、企业微信和已接入的出版商独立机构认证域名使用直连。论文页与登录入口共用域名时，该域名沿用浏览器的代理设置。具体域名见 `browser_pdf.py` 的 `INSTITUTION_DIRECT_DOMAINS`。

模块 3 在论文落地后按实际域名和 `nlm_id` 选择账号。顶层 `journals` 只用于预判站点。站点内的 `journals` 用于设置期刊例外（保留 NLM ID 前导零），例如在 `sites["example.org"]` 中添加以下字段：

```json
"journals": {
  "0012345": {"account_order": ["szu", "fudan"]},
  "0012346": {"account_order": []}
}
```

站点配置了期刊例外时，程序等页面落地再选账号。期刊未指定 `account_order` 时沿用该站默认顺序。显式的空数组只尝试公开下载，遇到机构访问提示就标记为 `paid` 并跳过。站点本身也可使用空数组。期刊可以调整账号顺序，下载额度仍按同站同账号合计。

默认按站点的 `account_order` 选择机构。Elsevier 组只用深大，其他站点优先复旦。仅接入复旦 WebVPN 的 AACR、JAMA、AJR 和 JACC 只登记复旦。RSNA（含 Radiology）只尝试直接下载公开 PDF，遇到订阅提示时标记为 `paid` 并跳过，保留在缺件清单。指定 `--institution fudan` 或 `--institution szu` 可限定学校，`--account fudan` 或 `--account szu` 可固定账号。学校也接受中文全名。登录失败、限流、验证和拒绝访问不会触发换号。

```bash
.venv/bin/python -m oa_collect --institution szu --save-login
.venv/bin/python -m oa_collect --institution szu --csv "runs/<任务目录>/download_report.csv"
.venv/bin/python -m oa_collect --institution fudan --save-login
```

保存账号时在本机终端输入学号或工号和两次密码。密码输入时终端不回显。配置以明文 JSON 分校保存到 `~/.config/article-projects/` 下的 `fudan-login.json` 和 `szu-login.json`，Linux 文件权限为 `600`，Windows 继承所在目录的访问权限。设置了 `XDG_CONFIG_HOME` 时使用该目录下的 `article-projects/`。未保存账号时可在 Chrome 手动登录。

程序仅在复旦 `https://id.fudan.edu.cn/ac/` 或深大 `https://authserver.szu.edu.cn/authserver/login` 的对应密码表单自动填写。已保存的账号会直接提交，不会为了让你输入密码而把浏览器切到前台；只有缺少登录配置、密码表单需要验证码或二次验证、自动提交失败，或深大企业微信需要扫码/确认时，才切到对应浏览器等待人工完成。遇到深大企业微信扫码、确认或验证码时，当前浏览器暂停，等待你在 Chrome 内完成认证并返回出版商后继续。各并发浏览器独立认证。认证返回 Elsevier 后，若邮箱提示提供 **Skip**，程序会点击它。

模块 3 为每个工作线程创建独立的临时 Chrome 用户数据目录，每个浏览器复用一个工作标签页，连续文章直接在该标签页导航；只有机构门户或登录流程需要时才额外新建标签页，额外标签页在后台创建，需要人工操作或验证时再切到前台。使用 `--workers 1` 时，连续分配给同一账号的论文会串行复用同一个浏览器，等待配额时也会保留窗口。每篇访问前重新检查授权和配额，已有登录状态下直接下载的 PDF 也会计入账号配额。

任务延期或失败后，工作线程会复用仍连接的浏览器。若 DOI 跳转到另一篇文章，该篇会重新排队重试一次。`open_access=yes` 的文章优先复用当前浏览器直接下载，遇到机构入口时再核对当前账号的授权和配额。需要机构访问时，切换账号或无法确定下一篇的账号会关闭原会话。机构认证后缺少账号标识、浏览器断开连接或成功入库 90 篇 ScienceDirect 论文时也会更换会话。批次退出时清理所有浏览器和临时目录。

模块 3 的文章页和机构访问流程默认每步最多等待 120 秒。`oa_collect` 和 `runner` 均可用 `--page-timeout 180` 改为 180 秒，参数为正整数。执行下一步操作后重新计时，网页自动重定向不会单独重置计时。该参数与模块 2 的 `--timeout` 相互独立。

Chrome 下载等待按传输进度计时，包括 DOI 重定向后直接返回 PDF 附件的情况。每次收到新数据会重新计时，连续 60 秒没有进展才判定超时。

模块 3 的人机验证等待上限为 10 分钟。人工验证超时后，该篇重新排队。遇到“浏览器不支持站点安全验证”时，同篇每轮最多因该原因重新排队 3 次，第 4 次遇到时保留为 `deferred`，本轮不再派发。其他原因的延期单独处理。当前采集进程内的所有浏览器暂停向该站点派发新任务 5 分钟，其他站点继续采集。重启后不继承这次暂停。开放获取状态沿用输入值。遇到 Cloudflare 的 Turnstile 复选框时，会等待 `challenges.cloudflare.com` iframe 和复选框加载完成且可见，再用系统鼠标点击。Linux 图形桌面只使用 XTEST（依赖 `python3-xlib`），XTEST 不可用时直接等待人工；其他平台使用 PyAutoGUI，Windows 下启用按显示器 DPI 感知，并用虚拟桌面范围校验落点。每次人机验证最多自动点击 6 次，每次间隔 8 秒。没有可用的图形连接、未能把目标页面切到前台或点击失败时，会等待人工完成，同样受 10 分钟上限约束。同一系统用户同时运行多个验证窗口或多个模块 3 进程时，点击前会恢复最小化的 Chrome 窗口，把对应标签页切到前台并核对页面可见且有焦点（Windows 下在 CDP 激活后还会通过系统窗口 API 重试前置），然后串行执行窗口切换和点击；浏览器启动、标签页创建/关闭及浏览器关闭也与点击共用同一把交互锁（由进程内锁和状态目录下的文件锁组成），避免其他并发浏览器抢走焦点。

正式运行沿用归档索引并跳过已归档的有效 PDF。新增 PDF 保存到 `sources/<期刊名>/<编号>/<serial_no>-<论文标题>.pdf`，编号目录最多存放 999 篇。最终缺件只写入任务目录的 `remaining.csv`，保留输入表头、序号和行顺序。已有 `open_access` 列时，出版商明确要求付费或订阅且仍缺 PDF 的题录可以标为 `no`。读取已有的 `remaining.csv` 续跑时，用 `--output` 指定另一个输出路径。

`--test` 每次在项目的 `test_downloads/` 下新建独立的 `module3-test-*` 子目录，PDF 和采集报告保存在一起。可用 `--sources-dir` 指定其他测试根目录。测试时跳过正式归档检查，方便重复下载同一篇论文，站点和账号配额仍生效。`--serial` 按输入清单的 `serial_no` 选择论文，可重复传入；省略时处理整份清单。`--port` 指定优先使用的 Chrome 调试端口。默认每个浏览器在连续任务之间独立随机等待 1.2–2.0 秒。`--interval` 可指定固定等待秒数，`--interval-range MIN MAX` 可指定随机等待范围。`--workers` 指定并发浏览器数，默认 4。每个并发浏览器使用独立的临时用户数据目录。使用 Runner 时，在命令中加入 `--collect` 即可连续执行三个模块。可用 `--collect-port`、`--collect-interval` 和 `--collect-workers` 设置模块 3 的端口、固定等待时间和并发浏览器数。Runner 的 `--institution szu` 会启用模块 3 并选择深圳大学。单独传 `--collect` 或不带值的 `--institution` 仍使用复旦大学。

## 按 PMCID 下载单篇 PDF

在有图形桌面的环境中安装 Chrome 和 Python 依赖，然后在项目目录运行。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pmc_collect PMC6248326
```

程序打开 `https://pmc.ncbi.nlm.nih.gov/articles/<PMCID>/`，点击文章页上可见的 PDF 链接，通过同一个 Chrome 标签页下载。如果 PDF 请求跳回文章页，或 12 秒后仍在文章页且下载未开始，程序会再试一次。如果文章页或下载入口出现人机验证，请在 Chrome 里完成验证，程序会自动继续。默认保存为 `sources/pmc/<PMCID>.pdf`，可用 `--output-dir` 指定保存目录。

程序默认连接 Chrome 的 `9222` 调试端口并复用一个已打开的标签页。没有标签页时创建一个，端口上没有可接管的 Chrome 时启动一个。若已有 Chrome 使用其他调试端口，通过 `--port` 指定。 [DrissionPage 浏览器连接文档](https://www.drissionpage.cn/browser_control/connect_browser/)

也可以从 Python 调用，函数成功时返回 PDF 的绝对路径。

```python
from pmc_collect import collect

pdf_path = collect("PMC6248326")
```

## 按 DOI 下载单篇 PDF

安装上述 Python 依赖后，在有图形桌面的环境中运行。

```bash
python -m doi_collect '10.1158/2326-6066.CIR-18-0144' --output-dir sources/doi
```

程序用同一个 Chrome 标签页打开 `https://doi.org/<DOI>`，跟随跳转并下载出版商页面提供的 PDF。遇到 Cloudflare 等人机验证时，在 Chrome 中完成验证，程序会继续。`--port` 默认为 `9222`，连接和标签页复用规则与 PMC 采集相同。

`collect` 接受 DOI 或 `doi.org` 链接，返回下载文件的绝对路径。默认目录为 `sources/doi/`，此示例的文件名为 `10.1158_2326-6066.CIR-18-0144.pdf`。下载取决于当前 Chrome 会话对出版商 PDF 的访问权限。

```python
from doi_collect import collect

pdf_path = collect("10.1158/2326-6066.CIR-18-0144", output_dir="./downloads")
```

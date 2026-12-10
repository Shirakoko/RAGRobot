# 飞书任务答疑 Bot

知识库只索引 `feishu_sources.json` 清单中的飞书普通文档和电子表格。同步在本机运行，正文分块和向量存放在 `chroma_db/feishu/`；问答不实时抓取飞书内容。

## 首次配置

1. 复用 `.env` 里的 `APP_ID` 和 `APP_SECRET`。普通文档需要「查看新版文档」只读权限，Wiki 链接需要「查看知识库」，电子表格需要读取权限（`sheets:spreadsheet:read`）。同时给应用身份授予目标资源的读取权限，例如将应用设为协作者。仅开通 API 权限不保证能读到具体的文档或表格。
2. 在 `.env` 设置 `ALLOWED_CHAT_IDS=oc_xxx,oc_yyy`。只允许指定的群，私聊不开放；未配置白名单时 Bot 不启动。核对清单里的每篇文档都可向这些群的所有成员披露，并允许把命中的正文片段发给 DeepSeek。不会逐人验证飞书文档权限。
3. 将 `feishu_sources.example.json` 复制为 `feishu_sources.json`，在 `urls` 数组内填写真实链接（配置不提交到 Git）：

   ```json
   {
     "urls": [
       "https://example.feishu.cn/docx/DocumentToken",
       "https://example.feishu.cn/wiki/NodeToken",
       "https://example.feishu.cn/sheets/SpreadsheetToken?sheet=TabID"
     ]
   }
   ```

   Wiki 链接可以指向新版普通文档或电子表格，脚本不递归读取子页面，也不展开嵌入的资源。文档索引包含文字、标题、列表和文档内表格文字；不索引多维表格（`/base/`）、图片或附件。

   电子表格链接带 `?sheet=TabID` 时只索引指定工作表；省略时索引所有可见的普通工作表。表格按行索引，使用首个非空行的列名和单元格显示值，公式不单独索引。链接里的单元格选区不会缩小范围，隐藏或筛选的行列也不是权限边界；不应把不能向答疑群披露的数据放在被索引的工作表里。回答引用链接会带上工作表 ID。

### 准备本地向量模型

建库和机器人问答都只从磁盘加载向量模型，不会在运行时访问 Hugging Face。知识库上传不包含模型权重，因此建库机器和运行机器都要能读取完整的模型文件：可以复用各自运行账号的 Hugging Face 缓存，或在 `.env` 中用 `EMBEDDING_MODEL_PATH` 指向已下载的同一模型的目录（包含模型权重、`modules.json`、分词器等文件）。例如，在可联网的机器上用 Hugging Face CLI 下载：

```sh
hf download BAAI/bge-large-zh-v1.5 --local-dir bge-large-zh-v1.5
```

把下载目录复制到目标机器并填写其绝对路径；`EMBEDDING_MODEL` 保持原值，它用于匹配现有索引，不用因为迁移模型文件而重建知识库。飞书和 DeepSeek 的网络访问不受这个离线设置影响。

## 手工更新

1. 停止正在运行的 Bot。按需要修改飞书正文或调整链接清单。
2. 运行 `构建知识库.bat`，或在已安装依赖的环境执行 `python build_knowledge.py`。脚本重新检查链接并取正文，未变更的正文复用向量；可用 `--force` 强制重算。同步不使用 DeepSeek。
3. 查看新增、更新、移除、跳过摘要，按需用 `python check_knowledge.py` 检查本地索引，再运行 `启动机器人.bat`。如果索引与当前清单不匹配，Bot 拒绝启动。

退出码 `0` 表示成功，`2` 表示已发布但有文档跳过，`1` 表示未发布。单篇读取失败时，其旧正文不会纳入新版本；全局故障时保留上次版本。若这次更新目的是删除或撤回文档，构建失败后先不要启动 Bot；应确认新索引发布成功。若需清空知识库，显式保存 `{"urls": []}` 并构建。不要同时运行多个构建进程，也不要在 Bot 运行时构建。

### 上传到轻量应用服务器

首次部署到 `/opt/sptaskrobot` 并配置好 `sptaskrobot.service` 后，日常更新仍然双击 `构建知识库.bat`。建库发布后会询问是否上传到云服务器：按 `N` 只更新本机；按 `Y` 后使用 `local_state/knowledge_upload_server.txt` 中的 SSH 目标。该文件只有一行：`user@host`，也可只填公网 IP（默认用户为 `ubuntu`）。没有配置时才询问，上传并切换成功后会记住目标；更换服务器时编辑此文件。该文件只保存在本机，不提交到 Git。

若有来源跳过，确认摘要再决定是否上传；建库失败不会询问。首次 SSH 连接请核对服务器指纹；使用密码时，上传和服务器检查可能各询问一次。上传未确认时批处理返回 `3`，不会影响本机已发布的知识库。

脚本只传 `feishu_sources.json` 和完整的 `chroma_db/feishu/`，不会同步 `.env`、`local_state/` 或源代码，也不会在云上重算向量。传完才短暂停服务，检查新索引通过后再启动；切换失败会恢复原文件，只有原本在运行的服务才会尝试恢复启动。成功的旧版本保存在 `/opt/sptaskrobot/.knowledge-backups/`，不会自动删除。SSH 登录用户需要有权写入部署目录并免输 sudo 密码管理该服务。上传完成后，用一条能命中新内容的飞书问题验证。

如果本次更新是撤回不能继续显示的资料，先在云端手动停 `sptaskrobot` 再上传，确认失败时旧索引也不会上线。

### 快速上传 Python 代码

等当前白名单操作回执发完、停止云端机器人，然后在 Windows 双击 `上传机器人代码.bat`。脚本复用 `local_state/knowledge_upload_server.txt` 的 SSH 目标；上传成功后，按原来的方式在 Ubuntu 启动机器人。代码上传不依赖 `sptaskrobot.service`，也不会自动停机或开机。

脚本打包本机工作区里的 `bot.py`、`config.py`、`build_knowledge.py`、`check_knowledge.py`，以及 `rag/`、`utils/`、`document_actions/` 下未被 Git 忽略的新增 Python 文件和已跟踪的 Python 文件。**不用先提交**；同名云端文件不同就会被本机版本覆盖。上传前后都检查 Python 语法，替换前把旧文件备份到云端 `/opt/sptaskrobot/.python-code-backups/`。本机删除的源码不会自动从云端删除；如有文件改名或删除，需要另外处理旧文件。

此脚本不上传知识库、`.env`、`local_state/`、`.venv` 或 `requirements.txt`，也不安装依赖。不要在上传期间手工启动机器人。只想本机校验、不连接服务器时，在项目目录运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deploy\upload_python.ps1 -CheckOnly`。

## 任务检查白名单

被 `@` 的负责人或指定维护者可以直接回复飞书里的 TaskTool「任务检查告警」原卡片。回复同时含有「白名单」和「加」时触发加入，同时含有「白名单」和「去」时触发去除，关键词不分先后（如「白名单麻烦加一下」「请把这个任务从白名单中去掉」）。同时含有「加」和「去」时不执行白名单操作。指令前可 `@` 本机器人。

原告警有多条规则时，两种卡片都可勾选一条或多条规则，再点「确认加入」或「确认去除」一次提交。也可在回复末尾用空格分隔并指定一条规则，如「帮我去除白名单 NoSavepointStepInterval」。Bot 只处理原告警里的这一个任务和选中的规则，跳过无需改动的记录，不会去除全规则白名单，并把结果汇总回复原告警。去除时删除匹配记录所在的整行，并调整规则列的合并范围；不要在同一工作表右侧并排放置其他数据。批量操作逐条写入，遇到错误时停止，已确认的写入保留。成功同步在线表后，TaskTool 才会使用更新后的白名单。

1. 在 `.env` 设置在线表的 `CHECK_WHITELIST_WIKI_URL` 和「白名单」子表的 `CHECK_WHITELIST_SHEET_ID`，重启 Bot。直接复用 `ALLOWED_CHAT_IDS`；不再需要单独的开关或共享密钥。代办人可选填 `CHECK_WHITELIST_MAINTAINER_OPEN_IDS`。
2. RAGRobot 和 TaskTool 推送使用同一个飞书应用。应用需要能读取原告警、发送回复并编辑目标表。Bot 只识别本应用在同群发送的标准原卡，并对照本机已有 TaskTool 规则及负责人映射核验；转发、普通问答、纯文本告警回退或仅 @ 兜底通知人的告警不写表。不需要改 Jenkins 或重发旧卡。TaskTool 若不在默认 SilverDev 路径，可填 `CHECK_WHITELIST_TASKTOOL_SCRIPT_DIR` 指向其 `TaskDataCheck/Script` 目录。
3. 如需点选确认，在飞书开发者后台「事件与回调 → 回调配置」用长连接订阅并发布 `card.action.trigger`。若群只订阅了 `@` 机器人的消息，回复时需 `@` Bot。先在测试群和表副本验证真实卡片读取、加入/去除和人员引用写入。

`CHECK_WHITELIST_DB` 默认是 `local_state/check_whitelist.sqlite3`，包含审计、去重和故障恢复状态，以及去除前的单条记录，不要提交或在运行时删除。每个目标表只启动一个写入实例；维护者需要手动修改这个工作表或其结构时，先停 Bot 写入。遇到未确认的写入不会自动重试。停 Bot 后运行 `python -m document_actions.check_whitelist` 查看暂停记录，对照目标行修复并确认表格，再执行 `python -m document_actions.check_whitelist --release-after-repair <暂停记录中的ID>` 并重启。释放不会重放失败操作；如仍需处理，请在表格修复后发一条新回复。

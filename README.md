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

## 手工更新

1. 停止正在运行的 Bot。按需要修改飞书正文或调整链接清单。
2. 运行 `构建知识库.bat`，或在已安装依赖的环境执行 `python build_knowledge.py`。脚本重新检查链接并取正文，未变更的正文复用向量；可用 `--force` 强制重算。同步不使用 DeepSeek。
3. 查看新增、更新、移除、跳过摘要，按需用 `python check_knowledge.py` 检查本地索引，再运行 `启动机器人.bat`。如果索引与当前清单不匹配，Bot 拒绝启动。

退出码 `0` 表示成功，`2` 表示已发布但有文档跳过，`1` 表示未发布。单篇读取失败时，其旧正文不会纳入新版本；全局故障时保留上次版本。若这次更新目的是删除或撤回文档，构建失败后先不要启动 Bot；应确认新索引发布成功。若需清空知识库，显式保存 `{"urls": []}` 并构建。不要同时运行多个构建进程，也不要在 Bot 运行时构建。

"""DeepSeek proposes what to look up; the lookup code owns the facts."""

import re
import unicodedata
from dataclasses import dataclass


KNOWLEDGE_SCHEMA = ('"search_query":"","intent":{"mode":"fact","rule_scope":"","name_list":"",'
                    '"detailed":false,"prefer_images":false,"action":null}')
KNOWLEDGE_GUIDE = """知识库分支的 intent：
- mode: fact（事实/规则要求）、why（原因/触发条件）、fix（修复/下一步）。detailed 仅在要求展开时为 true。
- rule_scope: rule（直接询问某条任务检查规则）、incident（询问具体任务告警或承接上文排查）、空串（无关）。不要把普通工具问题当任务检查告警。不要编造规则名。
- name_list: 日志、文件、工具（仅询问名称清单时），否则空串。问题需要看文档原图时 prefer_images 为 true。正文已经能引用时仍用正文，这个标记不替换正文答案。
- 直接查询 Action 表单元格时填写 action：{"ids":["47","105"],"sides":["客户端"],"fields":["能否配存档"],"columns":[],"sheet":"","row":null}；解释原理、流程或问如何配置时用 null。
  只提取所问的 ActionID，不选任务编号、Step 或工作表行号；最多写 11 个不同 ID。当前问题优先，只在它明确承接上文时才从引用补齐。
  sides 只填客户端或服务端，未指定留空。明确问列号时填 columns（例如 ["G"]）；问已知字段时使用 action_fields 中的原名，未知字段保留用户的名称，不猜近似字段。未指定字段或列时使用默认功能描述。sheet 和 row 只在明确指定工作表名或行号时填写。
- search_query 只在补全指代或改写能显著改善检索时填写，保留原有标识符与编号，不增加事实。"""
DIAGNOSTIC_SCHEMA = '"diagnostic":{"mode":"explain","build":"","use_quote":false}'
DIAGNOSTIC_GUIDE = """任务编辑器运行异常、Python 调用栈诊断或该编辑器的发布/同步记录查询用 diagnostics；
翻译日志、询问普通图标、任务数据检查告警等不走源码诊断。带归一化诊断签名的引用只在当前问题承接该诊断时才用。
diagnostic.mode：查发布包、升级步骤、同步目录或发布说明用 release，其余诊断用 explain。
diagnostic.build 逐字抄录问题或相关引用中明确的构建号，不要从异常值推断；确实承接引用时 diagnostic.use_quote 为 true。"""

_ID = re.compile(r"(?<![0-9])(?<![0-9]\.)[0-9]{1,20}(?![0-9]|\.[0-9])")
_COLUMN = re.compile(r"[A-Z]{1,3}")


@dataclass(frozen=True)
class ActionLookup:
    ids: tuple[str, ...] = ()
    sides: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    sheet: str = ""
    row: int | None = None


@dataclass(frozen=True)
class KnowledgeIntent:
    mode: str = "fact"
    rule_scope: str = ""
    name_list: str = ""
    detailed: bool = False
    prefer_images: bool = False
    action: ActionLookup | None = None


@dataclass(frozen=True)
class DiagnosticIntent:
    mode: str = "explain"
    build: str = ""
    use_quote: bool = False


def text_field(data: dict, key: str, limit: int) -> str:
    value = data.get(key)
    return value.strip()[:limit] if isinstance(value, str) else ""


def _choice(data: dict, key: str, options: tuple[str, ...], default: str = "") -> str:
    value = data.get(key)
    return value if isinstance(value, str) and value in options else default


def _strings(data: dict, key: str, limit: int, width: int) -> tuple[str, ...]:
    values = data.get(key)
    if not isinstance(values, list):
        return ()
    return tuple(dict.fromkeys(v.strip() for v in values[:limit]
                              if isinstance(v, str) and 0 < len(v.strip()) <= width))


def read_knowledge(data: dict, question: str, quoted: str = "") -> KnowledgeIntent:
    raw = data.get("intent")
    if not isinstance(raw, dict):
        return KnowledgeIntent()
    lookup = None
    if isinstance(action := raw.get("action"), dict):
        mentioned = set(_ID.findall(unicodedata.normalize("NFKC", question + "\n" + quoted)))
        proposed_ids = (unicodedata.normalize("NFKC", key) for key in _strings(action, "ids", 11, 20))
        ids = tuple(dict.fromkeys(key for key in proposed_ids if key in mentioned))
        sides = tuple(side for side in _strings(action, "sides", 2, 4) if side in ("客户端", "服务端"))
        columns = tuple(dict.fromkeys(col.upper() for col in _strings(action, "columns", 10, 3)
                                      if _COLUMN.fullmatch(col.upper())))
        row = action.get("row")
        if type(row) is not int or not 0 < row <= 9999999 or str(row) not in mentioned:
            row = None
        lookup = ActionLookup(ids, sides, _strings(action, "fields", 10, 160), columns,
                              text_field(action, "sheet", 160), row)
    mode = _choice(raw, "mode", ("fact", "why", "fix"), "fact")
    return KnowledgeIntent(mode, _choice(raw, "rule_scope", ("rule", "incident")),
                           _choice(raw, "name_list", ("日志", "文件", "工具")) if mode == "fact" else "",
                           raw.get("detailed") is True, raw.get("prefer_images") is True, lookup)


def read_diagnostic(data: dict) -> DiagnosticIntent:
    raw = data.get("diagnostic")
    if not isinstance(raw, dict):
        return DiagnosticIntent()
    return DiagnosticIntent(_choice(raw, "mode", ("explain", "release"), "explain"),
                            text_field(raw, "build", 65), raw.get("use_quote") is True)

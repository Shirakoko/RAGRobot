"""Read TaskTool's existing rule and owner policy; parse only its normal alert card."""

import ast
from dataclasses import dataclass
import json
from pathlib import Path
import re

import yaml

from .protocol import ALL_RULES, OPEN_ID, RULE, Alert, Rejected


DEFAULT_SCRIPT_DIR = Path(r"S:\SilverDev\Project\Tool\TaskTool\TaskDataCheck\Script")
_TYPES = {"QuestMain": 1, "POIQuest": 2, "Wanted": 3, "DailyTask": 4}
_TITLE = re.compile(r"^任务检查告警 \[(QuestMain|POIQuest|Wanted|DailyTask) ([1-9][0-9]{0,19})\](?:\s|$)")
_OWNER = "- **负责人**："
_AT = re.compile(r'(?:<at id=(?:"(ou_[A-Za-z0-9_-]+)"|(ou_[A-Za-z0-9_-]+))></at>|(@_user_[0-9]+))\s*$')
_COUNT = re.compile(r"- \*\*问题数\*\*：([1-9][0-9]{0,2})(?:\s|$)")
_FAILURE = re.compile(r"^\*\*([1-9][0-9]{0,2})\. 【(?:错误配置|建议配置|检查异常)】\*\* "
                      rf"(?:\[({RULE.pattern})\]\(https?://[^\s)]+\)|({RULE.pattern})) "
                      r"\*\*(?:P[0-3]|\?) ")
_INVALID_CARD = "无法确认原消息是标准的任务检查告警卡片，未改动白名单。请直接回复原告警。"


def _registered_rules(source: str) -> frozenset[str]:
    """Read the literal registry without executing or importing TaskTool code."""
    assignments = {node.targets[0].id: node.value for node in ast.parse(source).body
                   if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)}
    registry = assignments.get("RuleDict")
    if not isinstance(registry, ast.Dict):
        raise ValueError("missing RuleDict")
    rules = set()
    for key, entry in zip(registry.keys, registry.values):
        if isinstance(key, ast.Name):
            key = assignments.get(key.id)
        if (not isinstance(key, ast.Constant) or not isinstance(key.value, str)
                or not RULE.fullmatch(key.value) or not isinstance(entry, ast.Dict)):
            raise ValueError("invalid registry entry")
        # The normal checker files rules by class path. Standalone reports and
        # the global exemption marker aren't rules this card may change.
        fields = {k.value: v for k, v in zip(entry.keys, entry.values) if isinstance(k, ast.Constant)}
        if "class_path" in fields and key.value != ALL_RULES:
            rules.add(key.value)
    if not rules:
        raise ValueError("no task check rules")
    return frozenset(rules)


@dataclass(frozen=True)
class TaskToolPolicy:
    rules: frozenset[str]
    owners: dict[str, str]

    @classmethod
    def read(cls, script_dir: Path):
        try:
            rules = _registered_rules((script_dir / "check_rule_list.py").read_text(encoding="utf-8-sig"))
            config = yaml.safe_load((script_dir / "config.yaml").read_text(encoding="utf-8-sig"))
            owners = config["feishu"]["notify"]["owner_user_map"]
            if not isinstance(owners, dict):
                raise ValueError("missing owner map")
            return cls(rules, {alias: identity for alias, identity in owners.items()
                               if isinstance(alias, str) and isinstance(identity, str) and OPEN_ID.fullmatch(identity)})
        except (OSError, UnicodeError, SyntaxError, yaml.YAMLError, KeyError, TypeError, ValueError):
            raise Rejected("无法读取本机 TaskTool 的规则和负责人配置，未改动白名单；请联系维护者。") from None


def parse_alert(content, chat, mentions, policy: TaskToolPolicy) -> Alert:
    try:
        card = json.loads(content)
        title = card["header"]["title"]
        elements = card["elements"]
        if title["tag"] != "plain_text" or not isinstance(elements, list) or not elements:
            raise ValueError
        first, *notes = elements
        if first["tag"] != "markdown" or any(element["tag"] != "note" for element in notes):
            raise ValueError
        task_match = _TITLE.match(title["content"])
        if not task_match or not 0 < (task_id := int(task_match[2])) < 2**64:
            raise ValueError
        lines = first["content"].splitlines()
        if lines and lines[0].startswith("- **CL号**："):
            lines = lines[1:]
        if len(lines) < 4 or not lines[0].startswith(_OWNER) or not lines[2].startswith("- **配置类型**："):
            raise ValueError
        count = _COUNT.match(lines[1])
        failures = [match for line in lines[3:] if (match := _FAILURE.match(line))]
        if (not count or not 1 <= int(count[1]) <= 100 or len(failures) != int(count[1])
                or any(int(match[1]) != i for i, match in enumerate(failures, 1))):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Rejected(_INVALID_CARD) from None

    tagged_owner = lines[0][len(_OWNER):]
    mention = _AT.search(tagged_owner)
    owner = None
    if mention:
        owner = mention[1] or mention[2]
        if mention[3]:
            matches = [entry.get("id") for entry in mentions
                       if entry.get("key") == mention[3] and entry.get("id_type") == "open_id"]
            owner = matches[0] if len(matches) == 1 else None
    # Card data includes the real mention plus TaskTool's owner alias. Check both
    # so default notifications or markup embedded in task data aren't owners.
    if not owner or policy.owners.get(tagged_owner[:mention.start()].strip()) != owner:
        raise Rejected("原告警没有可确认的 @ 负责人（包括仅 @ 兜底通知人），未改动白名单。")
    rules = tuple(dict.fromkeys(code for match in failures if (code := match[2] or match[3]) in policy.rules))
    if not rules:
        raise Rejected("原告警没有可以通过任务白名单豁免的规则，未改动白名单。")
    return Alert(chat, _TYPES[task_match[1]], task_id, owner, rules)

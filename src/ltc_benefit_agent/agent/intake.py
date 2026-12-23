"""跨輪保留使用者明確提供的必要欄位，並守住工具執行順序。

這個 middleware 只用保守的 literal parser（見 literal_facts.py）保存計算必要
欄位，不推論資格、CMS 或金額；看不懂的說法一律交給模型。模型填的值要在使用者的話裡
找得到根據才採用，資格、試算、建稿、發布也只會依目前已知的資料依序執行。
模型若在已有多個明確欄位時仍漏掉第一個資格工具，最多只會被要求重試一次。
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, NotRequired
from uuid import uuid4

from langchain.agents.middleware.types import AgentState
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.types import Command

from ltc_benefit_agent.tools.eligibility import (
    EligibilityInput,
    ResidenceStatus,
    assess_eligibility,
)
from ltc_benefit_agent.tools.rules import RuleVersion

from .aids import allowance_answer, quota_answer
from .literal_facts import (
    ALLOWANCE_ASKED,
    LEGACY_QUOTA_ASKED,
    QUOTA_ASKED,
    CAREGIVER_FIELD,
    CMS_FIELD,
    COPAY_FACT_FIELDS,
    SPEND_FIELD,
    WELFARE_FIELD,
    CaseFacts,
    asked_fields,
    read_message,
    read_messages,
    read_reply,
)


_ELIGIBILITY_FIELDS = (
    "age",
    "indigenous",
    "has_disability_certificate",
    "has_dementia_diagnosis",
    "is_pac_case",
    "has_functional_impairment",
    "impairment_duration_months",
    "residence_status",
    "official_cms_level",
    "rule_version",
)

_FIELD_LABELS = {
    "age": "實際年齡（幾歲）",
    "indigenous": "是否為原住民",
    "has_disability_certificate": "是否領有身心障礙證明",
    "has_dementia_diagnosis": "是否經醫師確診失智",
    "is_pac_case": "是否為 PAC（急性後期照護）個案",
    "has_functional_impairment": "洗澡、穿衣、吃飯、起身走動或如廁是否需要他人協助",
    "impairment_duration_months": "上述失能或需要協助已持續幾個月",
    "residence_status": "目前住家裡、團體家屋或住宿式機構",
    "official_cms_level": "是否已有照管中心正式核定的長照需要等級（CMS 第 2–8 級；不知道可直接回答不知道）",
}

# 只用來列出還缺哪些項目；和上面的問句不同字，下一輪才不會把單獨的「沒有」當成在回答整份清單。
_MISSING_NAMES = {
    "age": "年齡",
    "indigenous": "原住民身分",
    "has_disability_certificate": "身心障礙證明",
    "has_dementia_diagnosis": "失智診斷",
    "is_pac_case": "PAC（急性後期照護）",
    "has_functional_impairment": "日常生活需不需要協助",
    "impairment_duration_months": "需要協助多久了",
    "residence_status": "目前住處",
    WELFARE_FIELD: "福利身分類別",
    CAREGIVER_FIELD: "外籍看護、外籍幫傭或特別照顧津貼",
    SPEND_FIELD: "每月預計服務費",
}

_WORKFLOW_TOOLS = frozenset(
    {"eligibility_check", "copay_estimate", "build_report_draft", "publish_report"}
)
_BLOCKED_STATUS = "BLOCKED_UNTIL_ELIGIBILITY_COMPLETE"
_INITIAL_RETRY_MARKER = "INITIAL_ELIGIBILITY_TOOL_RETRY"
_TOOL_CALL_CODE_FENCE = re.compile(
    r"^\s*```(?:tool_call|json)\s*(\{.*\})\s*```\s*$", re.DOTALL
)
# 規則版本只看明確的「舊制／現制」；單獨出現的「2022 年」多半是發病年份。
_LEGACY_VERSION_PATTERN = re.compile(
    r"LEGACY_2022"
    r"|(?<!勞保)(?<!勞退)(?<!領)(?<!用過)舊制"
    r"(?!的?(?:身障|身心|殘障|手冊|證明|勞保|勞退|退休|年金|居家|服務))"
    r"|2022\s*年?\s*的?\s*(?:版|規則|規定|制度|標準|辦法|算法)"
)
_CURRENT_VERSION_PATTERN = re.compile(
    r"CURRENT_2026_07|現制|現行(?:規|制|標|辦)"
    r"|新制(?!的?(?:身障|身心|殘障|手冊|證明|勞保|勞退|退休))"
    r"|新的?(?:規定|規則|標準|辦法|制度)|(?<![\d.])(?:長照\s?)?3\.0(?![\d.])|(?:現在|目前)的?(?:規定|制度|規則|標準|辦法|算法)|(?<!費)[改用回]2026(?!\d|\s*[元塊])"
    r"|2026\s*年?\s*(?:7\s*月)?\s*的?\s*(?:版|規則|規定|制度|標準|辦法|算法)"
)
_NOW_RULES = r"(?:現在|目前|現行)的?(?:規定|制度|規則|標準|辦法|算法)"
_NEW_RULES = r"新的?(?:規定|規則|標準|辦法|制度)|(?<![\d.])(?:長照\s?)?3\.0(?![\d.])"
_CURRENT_NAMES = rf"現制|新制|2026|{_NOW_RULES}|{_NEW_RULES}"
# 「現在的規定太嚴，改用2022年的舊制」只是提到現制；「改回現在的規定」才是要換。
_MENTIONS_NOW = re.compile(rf"(?<![用回看照到成選])(?<!按照)(?:{_NOW_RULES}|{_NEW_RULES})")
# 看過舊制之後的短句：「那現在的呢」「改用新的」「回到現行的」。
_BACK_TO_CURRENT = re.compile(
    r"(?!(?:今年|最新|新|原本)的$)(?:我想(?:知道|看)|想問|那|還是|就|請)*(?:用|照|看|算|改用|改成|改回|換成|換回|回到)?"
    r"(?:(?:現在|目前|現行|今年|最新|新|原本|2026年?(?:7月)?)的(?:規定|制度|規則)?(?:算|呢|好了|吧|[?？。])*|(?:現在|目前|今年|2026年?)(?:的話)?(?:呢|(?:實際|到底|總共)?(?:是|要|可以|能)?(?:領|付|用|拿|補助|自付)?多少(?:錢|元|額度)?|怎麼算)[?？。]*|改回來|換回來|改回原本的?|(?:我要|改)?看現在的|我要(?:今年|現在)的|(?:換|改|回)[回到](?:今年|現在)|現在的版本)"
)
_DECLINED_VERSION_PATTERN = re.compile(
    r"(?:不要|不用|不看|不必|別用|別管|不想|不需要|不是|沒有要|取消)[^，,。；;\n]{0,4}"
    rf"(舊制|2022|{_CURRENT_NAMES})"
    rf"|(舊制|2022|{_CURRENT_NAMES})[^，,。；;\n]{{0,4}}(?:不用|不要|不看|不必|不需要|取消|算了)"
)
_NO_COMPARISON_PATTERN = re.compile(
    r"(?:不要|不用|不必|不需要|別|不想|取消)[^，,。；;\n]{0,4}(?:比較|並列|對照|舊制|2022)"
    r"|(?:舊制|2022)[^，,。；;\n]{0,4}(?:不用|不要|不看|不必|不需要|取消|算了)"
    r"|(?:只(?:要|看|用)|就用)[^，,。；;\n]{0,3}(?:現制|新制)|(?:現制|新制)就(?:好|可以)"
)
# UI 只用此指令表示「現制主報告另附歷史快照比較」。字串刻意不含
# LEGACY_2022／2022／舊制，避免將比較意圖誤判為切換主規則版本。
CURRENT_WITH_HISTORICAL_COMPARISON_DIRECTIVE = (
    "[INTERFACE_COMPARE_HISTORICAL_SNAPSHOT=true; "
    "PRIMARY_RULE=CURRENT_2026_07]"
)
_COMPARE_PATTERN = re.compile(r"比較|並列|對照|差異|差別|差多少|不同")

# 模型自己寫的金額或比例，沒有經過工具驗證，不能給使用者看。
UNVERIFIED_AMOUNT_PATTERN = re.compile(
    r"(?:NT\s*\$|新臺幣|\d[\d,]*(?:\.\d+)?\s*元|\d+(?:\.\d+)?\s*%)",
    re.IGNORECASE,
)

_FOLLOWUP_PREFIX = "請先補充："
# 使用者在反問，不是在回答。
_ASKS_BACK_PATTERN = re.compile(
    r"[?？嗎]|什麼|甚麼|怎麼|如何|為何|多少|哪|意思|解釋|說明"
)
# 資料還不齊時，模型的說明不能帶著金額、另一組問題，或這個人符不符合的結論。
_QUESTION_SENTENCE = re.compile(r"[?？]|請(?:先|再)?(?:問|提供|補充|告訴|回答)")
_CONCLUSION_SENTENCE = re.compile(r"符合|資格|條件|(?:可以?|能|無法)申請")
_CONDITIONAL_SENTENCE = re.compile(r"是否|影響|會不會|能不能")
_COPAY_UNSURE_HELP = {
    WELFARE_FIELD: (
        "不確定福利身分的話：有低收入戶或中低收入戶證明，是第一類；沒有這兩種證明，但領有或符合領取"
        "身心障礙者生活補助的資格，是第二類；領中低收入老人生活津貼的，金額較高的那一級是第一類，較低的是第二類；"
        "都沒有就是第三類（一般戶）。可以向戶籍地公所或 1966 長照專線確認；想先看一般戶的結果，"
        "請回答「先用一般戶算」。"
    ),
    CAREGIVER_FIELD: (
        "有沒有聘請外籍看護或外籍幫傭，或家人因照顧長輩而領中低收入老人特別照顧津貼，會影響可用額度；確認後，"
        "有任何一項請回答「有」，都沒有請回答「沒有」。"
    ),
}
_ALLOWANCE_CONFIRM = (
    "目前有沒有領「中低收入老人生活津貼」或「身心障礙者生活補助」，或已確認符合資格？有的話請回答"
    "「有領」，都沒有請回答「沒有領」；不確定的話，可以回答「先用一般戶算」。"
)
_ALLOWANCE_FOLLOWUP = (
    "有領生活津貼、生活補助或特別照顧津貼，就不會是第三類（一般戶）。有低收入戶或中低收入戶證明，或"
    "領的老人生活津貼是金額較高的那一級，請回答「第一類」；都不是的話，請回答「第二類」。"
    "其實沒有領、也不符合資格的話，請回答「沒有領」。"
)
_CLASS_CONFLICT = (
    "你說的類別和身分對不起來：低收入戶、中低收入戶都是第一類，不是第二或第三類。有低收入戶或中低收入戶"
    "證明，或領的中低收入老人生活津貼是金額較高的那一級，請回答「第一類」；是「長照中低收入戶」、領金額"
    "較低那一級的老人生活津貼，或符合身心障礙者生活補助的資格，請回答「第二類」；以上都不是，請回答"
    "「第三類」。"
)
_LEGACY_CAREGIVER_QUESTION = (
    "有沒有聘請外籍家庭看護工，或家人因照顧長輩而領有相同性質的補助（例如中低收入老人特別照顧津貼）？2022 舊制下，只聘"
    "外籍幫傭不算；"
    "有請回答「有」，都沒有請回答「沒有」。"
)
_COPAY_FOLLOWUP_LABELS = {
    WELFARE_FIELD: (
        "福利身分是第一類（低收入戶、中低收入戶）、第二類（沒有前面的證明，但領有或符合領取身心障礙者生活補助的資格）"
        "還是第三類（一般戶）？有領中低收入老人生活津貼的話，請一起說。"
    ),
    CAREGIVER_FIELD: (
        "有沒有聘請外籍看護或外籍幫傭，或家人因照顧長輩而領中低收入老人特別照顧津貼？有任何一項請回答「有」。"
    ),
    SPEND_FIELD: "每月預計的服務費總共是多少元？",
}


# 問過哪一題，才知道單獨的「有」「沒有」在回答什麼。
_QUESTION_MARKS = {
    _ALLOWANCE_CONFIRM: ALLOWANCE_ASKED,
    _COPAY_FOLLOWUP_LABELS[CAREGIVER_FIELD]: QUOTA_ASKED,
    _COPAY_UNSURE_HELP[CAREGIVER_FIELD]: QUOTA_ASKED,
    _LEGACY_CAREGIVER_QUESTION: LEGACY_QUOTA_ASKED,
}


class CaseIntakeState(AgentState):
    """跨模型／工具節點保留使用者明確寫出的計算必要欄位。"""

    case_explicit_eligibility_facts: NotRequired[dict[str, Any]]
    case_explicit_copay_facts: NotRequired[dict[str, Any]]


def _message_text(message: BaseMessage | None) -> str:
    if message is None:
        return ""
    if isinstance(message.content, str):
        return message.content
    parts: list[str] = []
    for block in message.content_blocks:
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "".join(parts)


def _messages_from_state(state: Any) -> list[BaseMessage]:
    if not isinstance(state, dict):
        return []
    messages = state.get("messages", [])
    return [message for message in messages if isinstance(message, BaseMessage)]


def _current_turn(messages: list[BaseMessage]) -> list[BaseMessage]:
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], HumanMessage):
            return messages[index:]
    return messages


def _is_missing(name: str, value: Any) -> bool:
    return value is None or (name == "residence_status" and value == "UNKNOWN")


@dataclass(slots=True)
class _CaseView:
    """依序讀完整段對話後，目前對這位家人知道什麼。"""

    facts: CaseFacts = field(default_factory=CaseFacts)
    # 使用者說過的值，加上模型填寫且有根據的值；使用者更正後即移除。
    known: dict[str, Any] = field(default_factory=dict)
    # 使用者談過內容的欄位；不在這裡的欄位，模型填什麼都不採用。
    evidence: set[str] = field(default_factory=set)
    unsure: set[str] = field(default_factory=set)
    # 使用者說過不對的值；模型再填同一個值也不採用。
    rejected: dict[str, Any] = field(default_factory=dict)
    rule_version: str = "CURRENT_2026_07"
    # 使用者說過，但後來的話可能改了它，模型的判斷也不同：要再問。
    conflicts: set[str] = field(default_factory=set)

    @property
    def values(self) -> dict[str, Any]:
        values = {**self.known, **self.facts.certain}
        return {name: value for name, value in values.items() if name not in self.conflicts}

    @property
    def cms_is_unknown(self) -> bool:
        return self.values.get(CMS_FIELD, 0) is None

    def _is_unsettled(self, name: str) -> bool:
        """領津貼的人是第一或第二類、幫傭是不是外籍，都要使用者回答，不能由模型決定。"""

        if name == CAREGIVER_FIELD:
            return quota_answer(self.facts.aids) is None
        return name == WELFARE_FIELD and (
            bool({"class", "recheck"} & self.facts.aids.keys())
            or allowance_answer(self.facts.aids) is not False
        )

    def accept(self, incoming: dict[str, Any]) -> None:
        """採用模型填的值；沒有根據的不收，使用者明確說過的不改。"""

        for name in (*_ELIGIBILITY_FIELDS, *COPAY_FACT_FIELDS):
            value = incoming.get(name)
            if name in self.facts.supposed:
                continue
            if name in self.facts.doubted and not _is_missing(name, value):
                if incoming.get("rule_version") == "LEGACY_2022" and self.facts.aids.get("helper"):
                    continue  # 舊制不看幫傭，那時的「沒有」不能和現在比
                if value == self.facts.certain.get(name):
                    self.conflicts.discard(name)
                    self.facts = replace(self.facts, doubted=self.facts.doubted - {name})
                else:
                    self.conflicts.add(name)
                    self.known.pop(name, None)
                continue
            if (
                name in self.evidence
                and name not in self.facts.certain
                and not _is_missing(name, value)
                and not self._is_unsettled(name)
                and (name not in self.rejected or self.rejected[name] != value)
            ):
                self.known[name] = value

    def eligibility_args(self) -> dict[str, Any]:
        values = self.values
        args = {name: values[name] for name in _ELIGIBILITY_FIELDS if name in values}
        return {**args, "rule_version": self.rule_version}

    def missing_for_copay(self) -> list[str]:
        """試算前還要問的欄位；服務費可以不給，但提過金額就要弄清楚是多少。"""

        values = self.values
        return [
            name
            for name in COPAY_FACT_FIELDS
            if values.get(name) is None
            and (name != SPEND_FIELD or name in self.evidence)
        ]

    def copay_args(self, cms_level: Any) -> dict[str, Any]:
        values = self.values
        args = {name: values[name] for name in COPAY_FACT_FIELDS if name in values}
        args.setdefault(SPEND_FIELD, None)
        return {**args, "cms_level": cms_level, "rule_version": self.rule_version}


def _review_case(messages: list[BaseMessage], state: Any = None) -> _CaseView:
    """從頭讀一遍對話；換人、更正、不知道都依先後順序處理。"""

    view = _CaseView()
    question = ""
    for message in messages:
        text = _message_text(message)
        if isinstance(message, HumanMessage):
            asked = asked_fields(question, _FIELD_LABELS)
            view.facts = read_message(
                view.facts,
                text,
                asked=asked | {mark for text_, mark in _QUESTION_MARKS.items() if text_ in question},
            )
            if view.facts.switched_person:
                view.known.clear()
                view.evidence.clear()
                view.unsure.clear()
                view.rejected.clear()
            if view.facts.pending is not None:
                question = ""
                continue  # 還不知道在說誰，先不採用這一則
            # 只看在說這位家人的部分，不把照顧者或別人的資料當根據。
            answered, unsure = read_reply(view.facts.heard, asked)
            answered |= view.facts.stated.keys()
            view.conflicts = set(view.facts.supposed)
            view.unsure = (view.unsure - answered) | unsure
            view.evidence = (view.evidence | answered) - unsure
            if SPEND_FIELD in asked - answered:
                view.evidence.discard(SPEND_FIELD)  # 問過了沒答，就當作沒有金額
            for name in answered - view.facts.withdrawn.keys():
                view.rejected.pop(name, None)
            level = view.rejected.get(CMS_FIELD)
            if level is not None and "不是" not in text and re.search(rf"{level}\s*級", text):
                view.rejected.pop(CMS_FIELD)  # 「改回4級」
            for name, value in view.facts.withdrawn.items():
                previous = view.known.pop(name, None)
                if name in view.facts.retracted and (value, previous) != (None, None):
                    view.rejected[name] = previous if value is None else value
            for name in {WELFARE_FIELD, CAREGIVER_FIELD} & unsure - view.facts.certain.keys():
                view.known.pop(name, None)  # 這一則說不確定，先前的答案也不能直接用
            view.known.update(view.facts.stated)
            for name in (WELFARE_FIELD, CAREGIVER_FIELD):
                if name in view.known and view._is_unsettled(name) and name not in view.facts.certain:
                    view.known.pop(name)
            if CMS_FIELD not in view.facts.stated:
                if CMS_FIELD in answered and view.cms_is_unknown:
                    view.known.pop(CMS_FIELD)  # 先前說不知道，這次說了等級
            elif view.facts.stated[CMS_FIELD] is None:
                view.evidence.discard(CMS_FIELD)  # 說了不知道，就不收模型猜的
            question = ""
        elif isinstance(message, AIMessage):
            for call in message.tool_calls:
                args = call.get("args")
                if call.get("name") in {"eligibility_check", "copay_estimate"} and (
                    isinstance(args, dict)
                ):
                    view.accept(args)
            question = text or question
    view.rule_version = _desired_rule_version(messages)

    # before_model 已看過該輪最新 HumanMessage；節點看到的訊息較少時以它為準。
    state = state if isinstance(state, dict) else {}
    remembered: dict[str, Any] = {}
    for key in ("case_explicit_copay_facts", "case_explicit_eligibility_facts"):
        facts = state.get(key)
        remembered.update(facts if isinstance(facts, dict) else {})
    view.rule_version = remembered.pop("rule_version", view.rule_version)
    remembered.pop("cms_level", None)
    if remembered:
        view.facts = replace(
            view.facts, certain={**view.facts.certain, **remembered}
        )
    _apply_legacy_quota(view)
    return view


def _apply_legacy_quota(view: _CaseView) -> None:
    """舊制第 10 條沒有列外籍幫傭，只看外籍家庭看護工和特別照顧津貼。"""

    aids = view.facts.aids
    if view.rule_version != "LEGACY_2022" or aids.get("caregiver") or aids.get("special"):
        return
    certain = dict(view.facts.certain)
    if aids.get("any"):
        # 先前只回答「有」，不知道是看護還是幫傭；舊制要分清楚。
        certain.pop(CAREGIVER_FIELD, None)
        view.known.pop(CAREGIVER_FIELD, None)
        view.facts = replace(view.facts, certain=certain, aids={**aids, "any": None})
    elif "helper" in aids and aids.get("caregiver", False) is None:
        # 不確定先前說的看護是不是就是這位幫傭：舊制要問清楚。
        rest = {name: value for name, value in aids.items() if name != "helper"}
        certain.pop(CAREGIVER_FIELD, None)
        view.known.pop(CAREGIVER_FIELD, None)
        view.facts = replace(view.facts, certain=certain, aids=rest)
    elif "helper" in aids and aids.get("special", False) is False:
        certain[CAREGIVER_FIELD] = False
        rest = {name: value for name, value in aids.items() if name != "helper"}
        doubted = view.facts.doubted
        if aids["helper"]:
            doubted -= {CAREGIVER_FIELD}  # 模型可能仍把幫傭當成有
        view.facts = replace(view.facts, certain=certain, aids=rest, doubted=doubted)


def _desired_rule_version(messages: list[BaseMessage]) -> str:
    """只有使用者明確提到舊制時才離開現制預設。"""

    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            version = _rule_version_intent(_message_text(message))
            if version is not None:
                return version
    return "CURRENT_2026_07"


def _rule_version_intent(text: str) -> str | None:
    text = re.sub(r"\s+", " ", text)  # 一長串空白會讓下面的規則變慢
    declined = _DECLINED_VERSION_PATTERN.search(text)
    text = _DECLINED_VERSION_PATTERN.sub("", text)
    legacy = bool(_LEGACY_VERSION_PATTERN.search(text))
    if declined is not None and (declined[1] or declined[2]) in {
        "舊制", "2022"
    } and not legacy:
        return "CURRENT_2026_07"
    if legacy and not _COMPARE_PATTERN.search(text):
        text = _MENTIONS_NOW.sub("", text)
    if _BACK_TO_CURRENT.fullmatch(re.sub(r"^(?:(?:好[的了]?|謝謝|OK|所以|這樣|請問|那|如果(?:是)?|若是)[，,。 ]*)+", "", text.strip())) or _CURRENT_VERSION_PATTERN.search(text) or (
        legacy
        and _COMPARE_PATTERN.search(text)
        and not _NO_COMPARISON_PATTERN.search(text)
    ):
        # 同時提到兩者，或說要比較時，主報告用現制，舊制另外並列。
        return "CURRENT_2026_07"
    return "LEGACY_2022" if legacy else None


def asks_legacy_comparison(text: str) -> bool | None:
    """使用者要不要把舊制和現制放在一起看；沒有提到時回傳 None。"""

    if _NO_COMPARISON_PATTERN.search(text):
        return False
    asks = _LEGACY_VERSION_PATTERN.search(text) and (
        _COMPARE_PATTERN.search(text) or _CURRENT_VERSION_PATTERN.search(text)
    )
    return True if asks else None


def legacy_comparison_intent(messages: list[BaseMessage]) -> bool | None:
    """介面的勾選只看最新一則；打字要求的，到使用者說不用為止都有效。"""

    texts = [
        _message_text(message)
        for message in messages
        if isinstance(message, HumanMessage)
    ]
    if texts and CURRENT_WITH_HISTORICAL_COMPARISON_DIRECTIVE in texts[-1]:
        return True
    intents = [asks_legacy_comparison(text) for text in texts]
    return next((intent for intent in reversed(intents) if intent is not None), None)


def explicit_cms_intent(messages: list[BaseMessage]) -> tuple[bool, int | None]:
    """回傳使用者最新的正式 CMS 意圖；參考範圍不視為個人等級。

    第一個布林值表示使用者是否明確談到自己的 CMS 狀態；第二個值為
    正式等級，或在明確表示尚未評估／不知道時為 ``None``。單純要求
    「CMS 2 至 8 級參考表」會回傳 ``(False, None)``。
    """

    facts = _review_case(messages).facts.certain
    return CMS_FIELD in facts, facts.get(CMS_FIELD)


def _eligibility_view(facts: dict[str, Any]) -> dict[str, Any]:
    return {name: facts[name] for name in _ELIGIBILITY_FIELDS if name in facts}


def _copay_view(facts: dict[str, Any]) -> dict[str, Any]:
    view = {name: facts[name] for name in COPAY_FACT_FIELDS if name in facts}
    if CMS_FIELD in facts:
        view["cms_level"] = facts[CMS_FIELD]
    return view


def merge_explicit_case_facts(
    text: str,
    *,
    previous_eligibility: dict[str, Any] | None = None,
    previous_copay: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把單一已遮蔽 user turn 合併成不含原文的跨輪必要欄位。"""

    previous = {**(previous_copay or {}), **(previous_eligibility or {})}
    previous.pop("cms_level", None)
    known_version = previous.pop("rule_version", "CURRENT_2026_07")
    facts = read_messages([text], start=previous).certain
    version = _rule_version_intent(text) or known_version
    eligibility = {**_eligibility_view(facts), "rule_version": version}
    copay = {**_copay_view(facts), "rule_version": version}
    return eligibility, copay


def _tool_payload(message: ToolMessage | None) -> dict[str, Any] | None:
    if message is None or not isinstance(message.content, str):
        return None
    try:
        payload = json.loads(message.content)
    except (TypeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _latest_tool_message(
    messages: list[BaseMessage], name: str
) -> tuple[int, ToolMessage] | None:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            isinstance(message, ToolMessage)
            and message.name == name
            and getattr(message, "status", "success") != "error"
        ):
            return index, message
    return None


def _checked_args(message: ToolMessage) -> dict[str, Any] | None:
    """工具實際執行時用的參數（由 _attach_validated_arguments 留下）。"""

    artifact = message.artifact
    args = artifact.get("validated_arguments") if isinstance(artifact, dict) else None
    return args if isinstance(args, dict) else None


def _same_case(checked: dict[str, Any] | None, current: dict[str, Any]) -> bool:
    """先前工具用的資料，和目前已知的是否相同。"""

    def comparable(args: dict[str, Any]) -> dict[str, Any]:
        return {name: value for name, value in args.items() if not _is_missing(name, value)}

    return checked is None or comparable(checked) == comparable(current)


def _eligibility_ready(
    messages: list[BaseMessage], view: _CaseView
) -> tuple[bool, dict[str, Any] | None]:
    """資格資料已齊全，而且檢查之後使用者沒有再更正。"""

    latest = _latest_tool_message(messages, "eligibility_check")
    payload = _tool_payload(latest[1]) if latest is not None else None
    ready = (
        latest is not None
        and payload is not None
        and payload.get("status") != "INSUFFICIENT_INFORMATION"
        and _same_case(_checked_args(latest[1]), view.eligibility_args())
    )
    return ready, payload


def _copay_ready(messages: list[BaseMessage], view: _CaseView, cms_level: Any) -> bool:
    eligibility = _latest_tool_message(messages, "eligibility_check")
    copay = _latest_tool_message(messages, "copay_estimate")
    return (
        eligibility is not None
        and copay is not None
        and copay[0] > eligibility[0]
        and _same_case(_checked_args(copay[1]), view.copay_args(cms_level))
    )


def _exact_publication_args(messages: list[BaseMessage]) -> dict[str, str] | None:
    """從這一輪的確定性 draft tool result 取回 HITL 必須展示的原文。"""

    turn = _current_turn(messages)
    latest = _latest_tool_message(turn, "build_report_draft")
    payload = _tool_payload(latest[1]) if latest is not None else None
    if latest is None or payload is None:
        return None
    for name in ("eligibility_check", "copay_estimate"):
        step = _latest_tool_message(turn, name)
        if step is not None and step[0] > latest[0]:
            return None  # 草稿之後又重查過，內容可能已經不同
    report_id = payload.get("report_id")
    markdown = payload.get("markdown")
    if not isinstance(report_id, str) or not isinstance(markdown, str):
        return None
    return {"report_id": report_id, "report_markdown": markdown}


def _draft_was_declined(messages: list[BaseMessage]) -> bool:
    """草稿已被退回；使用者說明要改什麼之前，不再產生同一份。"""

    for message in reversed(messages):
        if isinstance(message, ToolMessage) and message.name == "publish_report":
            return message.status == "error"
        if isinstance(message, HumanMessage) and not _is_only_thanks(
            _message_text(message)
        ):
            return False
    return False


def _is_only_thanks(text: str) -> bool:
    """「謝謝」「好的」沒有要更正，也沒有要再產生一次。"""

    return bool(re.fullmatch(r"(?:好|好的|謝謝你?|感謝|了解|知道了|不用了?|[，,。!！~\s])+", text))


def _plan_tool_call(
    name: str, args: dict[str, Any], messages: list[BaseMessage], view: _CaseView
) -> tuple[str, dict[str, Any]] | None:
    """把模型要求的工具換成目前真正輪到的那一步；要先問使用者時回傳 None。

    順序固定是資格檢查、試算（有正式 CMS 才做）、建稿、發布。同一輪已用相同資料
    做完的步驟不重做，避免模型反覆呼叫同一個工具直到碰上限。
    """

    if name not in _WORKFLOW_TOOLS:
        return name, args
    if view.facts.question:
        return None  # 先問清楚在說哪一位家人
    if _draft_was_declined(messages):
        return None
    if name == "eligibility_check":
        view.accept(args)
    elif name == "copay_estimate":
        view.accept({key: args.get(key) for key in COPAY_FACT_FIELDS})
    elif name == "build_report_draft":
        view.accept({key: args.get(key) for key in view.facts.doubted})  # 只用來核對

    turn = _current_turn(messages)
    ready, payload = _eligibility_ready(messages, view)
    checked_now = _latest_tool_message(turn, "eligibility_check") is not None
    if not ready or payload is None or (name == "eligibility_check" and not checked_now):
        eligibility_args = view.eligibility_args()
        if _repeats_incomplete_check(messages, eligibility_args):
            # 模型填的值若沒有根據，它會一直重查；直接問使用者缺的那一項。
            return None
        return "eligibility_check", eligibility_args

    cms_level = payload.get(CMS_FIELD)
    if cms_level is not None and not _copay_ready(messages, view, cms_level):
        if view.missing_for_copay():
            return None
        return "copay_estimate", view.copay_args(cms_level)

    publication = _exact_publication_args(messages)
    if publication is not None and _latest_tool_message(turn, "publish_report") is None:
        # HITL 必須展示確定性草稿的原始 ID 與 Markdown，不用模型重寫的版本。
        return "publish_report", publication
    # 沒有正式 CMS 時不試算，改做參考報告；內容由 tool guard 從工具結果填入。
    keep = {"compare_legacy": args["compare_legacy"]} if "compare_legacy" in args else {}
    return "build_report_draft", keep


def _blocked_message(request: ToolCallRequest, reason: str) -> ToolMessage:
    return ToolMessage(
        content=json.dumps(
            {"status": _BLOCKED_STATUS, "reason": reason},
            ensure_ascii=False,
            sort_keys=True,
        ),
        name=request.tool_call["name"],
        tool_call_id=request.tool_call["id"],
        status="error",
    )


def _guard_tool_call(request: ToolCallRequest) -> ToolCallRequest | ToolMessage:
    """執行前的最後一道檢查：參數只取使用者說過或工具驗證過的值。"""

    messages = _messages_from_state(request.state)
    view = _review_case(messages, request.state)
    name = request.tool_call["name"]
    args = request.tool_call.get("args", {})
    args = dict(args) if isinstance(args, dict) else {}
    if view.facts.question and name in _WORKFLOW_TOOLS:
        return _blocked_message(request, view.facts.question)

    if name == "eligibility_check":
        view.accept(args)
        return request.override(
            tool_call={**request.tool_call, "args": view.eligibility_args()}
        )

    if name == "copay_estimate":
        ready, payload = _eligibility_ready(messages, view)
        if view.cms_is_unknown or (
            ready and payload is not None and payload.get(CMS_FIELD) is None
        ):
            return _blocked_message(
                request,
                "使用者沒有提供正式 CMS；不得猜測個人等級或呼叫 copay_estimate。"
                "請改建立 CMS 未知參考報告。",
            )
        if not ready or payload is None:
            return _blocked_message(
                request,
                "資格資料尚未完整。請先依所有使用者訊息重新呼叫 eligibility_check；"
                "不得直接試算金額。",
            )
        view.accept({key: args.get(key) for key in COPAY_FACT_FIELDS})
        return request.override(
            tool_call={
                **request.tool_call,
                "args": view.copay_args(payload[CMS_FIELD]),
            }
        )

    if name == "build_report_draft":
        view.accept({key: args.get(key) for key in view.facts.doubted})
        ready, payload = _eligibility_ready(messages, view)
        if not ready or payload is None:
            return _blocked_message(
                request,
                "資格資料尚未完整。請先完成 eligibility_check，再建立報告草稿。",
            )
        cms_level = payload.get(CMS_FIELD)
        if cms_level is not None and not _copay_ready(messages, view, cms_level):
            return _blocked_message(
                request,
                "已有正式 CMS，但尚未完成對應的 copay_estimate；不得跳過金額工具建稿。",
            )
        eligibility = _latest_tool_message(messages, "eligibility_check")
        checked = (_checked_args(eligibility[1]) if eligibility else None) or (
            view.eligibility_args()
        )
        # 模型自己填進建稿參數的值一律不用。
        report_args = {key: checked.get(key) for key in _ELIGIBILITY_FIELDS}
        report_args["residence_status"] = checked.get("residence_status") or "UNKNOWN"
        report_args[CMS_FIELD] = cms_level
        report_args["rule_version"] = view.rule_version
        if cms_level is not None:
            copay = _latest_tool_message(messages, "copay_estimate")
            estimated = (_checked_args(copay[1]) if copay else None) or (
                view.copay_args(cms_level)
            )
            report_args.update(
                {key: estimated[key] for key in COPAY_FACT_FIELDS if key in estimated}
            )
        wanted = legacy_comparison_intent(messages)
        report_args["compare_legacy"] = (
            args.get("compare_legacy") is True if wanted is None else wanted
        )
        return request.override(tool_call={**request.tool_call, "args": report_args})

    return request


def _guard_model_response(
    request: ModelRequest, response: ModelResponse[Any]
) -> ModelResponse[Any]:
    """在 tool node 建立前，把模型的工具呼叫換成目前真正輪到的那一步。"""

    messages = request.messages
    changed = False
    result: list[BaseMessage] = []
    for message in response.result:
        if not isinstance(message, AIMessage):
            result.append(message)
            continue
        view = _review_case(messages, request.state)
        if not message.tool_calls:
            reminded = bool((request.state or {}).get("workflow_guard_last_stage"))
            replacement = _guard_text_reply(messages, view, message, reminded)
            changed = changed or replacement is not message
            result.append(replacement)
            continue
        tool_calls: list[dict[str, Any]] = []
        needs_answer = False
        for tool_call in message.tool_calls:
            raw_args = tool_call.get("args")
            args = dict(raw_args) if isinstance(raw_args, dict) else {}
            planned = _plan_tool_call(tool_call["name"], args, messages, view)
            if planned is None:
                needs_answer = True
                continue
            name, args = planned
            if any(
                call["name"] == name and call["args"] == args for call in tool_calls
            ):
                continue  # 同一則回應裡的兩個呼叫可能都換成同一步
            tool_calls.append({**tool_call, "name": name, "args": args})
        if tool_calls == message.tool_calls:
            result.append(message)
            continue
        changed = True
        if tool_calls or not needs_answer:
            result.append(message.model_copy(update={"tool_calls": tool_calls}))
        else:
            result.append(_as_text(message, _next_question(messages, view)))
    if not changed:
        return response
    return ModelResponse(result=result, structured_response=response.structured_response)


def _as_text(message: AIMessage, text: str) -> AIMessage:
    return message.model_copy(
        update={
            "content": text,
            "tool_calls": [],
            # Gemini 會從這裡重送原本的呼叫，不清掉下一輪就會出錯。
            "additional_kwargs": {},
        }
    )


def _as_tool_call(message: AIMessage, name: str, args: dict[str, Any]) -> AIMessage:
    call_id = f"intake-{uuid4().hex}"
    return message.model_copy(
        update={
            "content": "",
            "tool_calls": [
                {"name": name, "args": args, "id": call_id, "type": "tool_call"}
            ],
        }
    )


def _guard_text_reply(
    messages: list[BaseMessage], view: _CaseView, message: AIMessage, reminded: bool
) -> AIMessage:
    """模型只回文字時：該重查就重查，資料不齊就固定追問缺的那一組。"""

    if view.facts.question:
        return _as_text(message, view.facts.question)
    latest = _latest_tool_message(messages, "eligibility_check")
    payload = _tool_payload(latest[1]) if latest is not None else None
    args = view.eligibility_args()
    if latest is None or payload is None:
        reply = _message_text(message)
        claims = any(
            re.search(r"符合|(?:可以|無法|不能)申請", sentence)
            and not _CONDITIONAL_SENTENCE.search(sentence)
            for sentence in re.findall(r"[^。！？!?\n]+", reply)
        )
        # 還沒檢查就說這個人符不符合：先照規則查。
        if claims and len(args) > 1:
            return _as_tool_call(message, "eligibility_check", args)
        return message
    incomplete = payload.get("status") == "INSUFFICIENT_INFORMATION"
    # 檢查之後使用者又補充、更正或換了一位家人，模型卻只用文字帶過。
    is_stale = not _same_case(_checked_args(latest[1]), args)
    asks_something = bool(re.search("[?？]", _message_text(message)))
    if is_stale and (incomplete or not asks_something):
        return _as_tool_call(message, "eligibility_check", args)
    if incomplete:
        followup = _ask_for_missing(messages, payload, view)
    else:
        cms_level = payload.get(CMS_FIELD)
        if (
            cms_level is None
            or not reminded
            or asks_something
            or _draft_was_declined(messages)
            or _copay_ready(messages, view, cms_level)
        ):
            return message
        # 只差試算，提醒過模型卻還停著：資料齊了就算，不齊就說清楚缺哪一項。
        if not view.missing_for_copay():
            return _as_tool_call(message, "copay_estimate", view.copay_args(cms_level))
        followup = _next_question(messages, view)
    explanation = _explanation(messages, _message_text(message))
    return message.model_copy(
        update={"content": f"{explanation}\n\n{followup}" if explanation else followup}
    )


def _explanation(messages: list[BaseMessage], reply: str) -> str:
    """使用者反問「PAC 是什麼？」時，保留模型的說明，但去掉結論、金額和別的問題。"""

    if not _ASKS_BACK_PATTERN.search(_latest_human_text(messages)):
        return ""
    kept = [
        sentence.strip()
        for sentence in re.findall(r"[^。！？!?\n]+[。！？!?]?", reply)
        if not _QUESTION_SENTENCE.search(sentence)
        and not UNVERIFIED_AMOUNT_PATTERN.search(sentence)
        and (
            not _CONCLUSION_SENTENCE.search(sentence)
            or _CONDITIONAL_SENTENCE.search(sentence)
        )
    ]
    return "".join(kept)


def _copay_question(name: str, view: _CaseView, allowance: bool | None) -> str:
    if name == WELFARE_FIELD and "class" in view.facts.aids:
        return _CLASS_CONFLICT
    if name == WELFARE_FIELD and allowance is not False:
        return _ALLOWANCE_FOLLOWUP if allowance else _ALLOWANCE_CONFIRM
    if name == CAREGIVER_FIELD and view.rule_version == "LEGACY_2022":
        return _LEGACY_CAREGIVER_QUESTION
    if name in view.unsure:
        return _COPAY_UNSURE_HELP.get(name, _COPAY_FOLLOWUP_LABELS[name])
    return _COPAY_FOLLOWUP_LABELS[name]


def _next_question(messages: list[BaseMessage], view: _CaseView) -> str:
    """工具還不能執行時，要問使用者的下一件事。"""

    if view.facts.question:
        return view.facts.question
    if _draft_was_declined(messages):
        return "這份草稿沒有發布。請告訴我哪一項資料要更正，我會重新檢查後再產生草稿。"
    ready, payload = _eligibility_ready(messages, view)
    if not ready:
        return _ask_for_missing(messages, payload or {}, view)
    return f"資格初篩已完成。{_ask_for_copay(view)}"


def _ask_for_copay(view: _CaseView) -> str:
    missing = view.missing_for_copay()
    allowance = allowance_answer(view.facts.aids)
    if WELFARE_FIELD in missing and allowance is None and "class" not in view.facts.aids:
        missing = [WELFARE_FIELD]  # 這題只問有沒有，單獨問才分得清「沒有」在答哪一題
    questions = "".join(_copay_question(name, view, allowance) for name in missing)
    if SPEND_FIELD not in missing and view.values.get(SPEND_FIELD) is None:
        questions += "如果知道每月預計的服務費，也請一起說。"
    return f"要試算部分負擔，還需要知道：{questions}"


def _repeats_incomplete_check(
    messages: list[BaseMessage], args: dict[str, Any]
) -> bool:
    """同一輪已用相同資料查過且仍缺欄位；再查一次，結果也不會變。"""

    latest = _latest_tool_message(_current_turn(messages), "eligibility_check")
    payload = _tool_payload(latest[1]) if latest is not None else None
    return (
        latest is not None
        and (payload or {}).get("status") == "INSUFFICIENT_INFORMATION"
        and _same_case(_checked_args(latest[1]), args)
    )


def _close_abandoned_tool_calls(request: ModelRequest) -> ModelRequest:
    """替沒有結果的工具呼叫補上說明。

    草稿等候核准時，使用者可能直接打字更正；那次發布呼叫就不會有結果，而雲端
    模型不接受只有呼叫、沒有結果的歷史。這裡只改送給模型的內容，不改對話紀錄。
    """

    answered = {
        message.tool_call_id
        for message in request.messages
        if isinstance(message, ToolMessage)
    }
    messages: list[BaseMessage] = []
    for message in request.messages:
        messages.append(message)
        if not isinstance(message, AIMessage):
            continue
        messages.extend(
            ToolMessage(
                content="使用者沒有核准這份草稿，改為繼續補充或更正資料。",
                name=call["name"],
                tool_call_id=call["id"],
                status="error",
            )
            for call in message.tool_calls
            if call["id"] not in answered
        )
    if len(messages) == len(request.messages):
        return request
    return request.override(messages=messages)


def _response_has_tool_calls(response: ModelResponse[Any]) -> bool:
    return any(
        isinstance(message, AIMessage) and bool(message.tool_calls)
        for message in response.result
    )


def _normalize_explicit_tool_call_content(
    response: ModelResponse[Any], *, allowed_tools: set[str]
) -> ModelResponse[Any]:
    """把相容 adapter 明確輸出的單一 JSON tool call 正規化。

    只接受完整 code fence、已註冊工具名稱與 dict arguments；不從一般文字猜測
    意圖，也不補任何參數。後續仍會經 `_guard_model_response` 與 tool middleware。
    """

    changed = False
    normalized: list[BaseMessage] = []
    for message in response.result:
        if not isinstance(message, AIMessage) or message.tool_calls:
            normalized.append(message)
            continue
        match = _TOOL_CALL_CODE_FENCE.fullmatch(_message_text(message))
        if match is None:
            normalized.append(message)
            continue
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            normalized.append(message)
            continue
        name = payload.get("name") if isinstance(payload, dict) else None
        arguments = payload.get("arguments") if isinstance(payload, dict) else None
        if name not in allowed_tools or not isinstance(arguments, dict):
            normalized.append(message)
            continue
        normalized.append(
            message.model_copy(
                update={
                    "content": "",
                    "tool_calls": [
                        {
                            "name": name,
                            "args": arguments,
                            "id": f"adapter-normalized-{uuid4().hex}",
                            "type": "tool_call",
                        }
                    ],
                }
            )
        )
        changed = True
    if not changed:
        return response
    return ModelResponse(
        result=normalized, structured_response=response.structured_response
    )


def _initial_eligibility_retry_prompt(request: ModelRequest) -> str | None:
    """資料已具體但模型只回文字時，產生一次有界重試提示。

    至少要有兩個非空的明確欄位，避免一般 FAQ 或只提到一個年齡數字時被
    強制切入個案初篩。這裡只要求模型重新選工具，不合成或執行 tool call。
    """

    if _latest_tool_message(request.messages, "eligibility_check") is not None:
        return None
    facts = _review_case(request.messages, request.state).eligibility_args()
    visible = {
        name: value
        for name, value in facts.items()
        if name != "rule_version" and not _is_missing(name, value)
    }
    if len(visible) < 2:
        return None
    return "\n".join(
        [
            f"{_INITIAL_RETRY_MARKER}（本模型節點只允許重試一次）：",
            "上一個回應沒有呼叫任何工具，但使用者已明確提供多個資格初篩欄位。",
            "現在不要輸出說明、不要重問已提供的欄位，也不要自行判斷資格或計算金額。",
            "請立刻由你產生一個 eligibility_check tool call；帶入下列明確值，",
            "其餘未明確提供的欄位維持 null／UNKNOWN：",
            json.dumps(visible, ensure_ascii=False, sort_keys=True),
            f"rule_version 必須是 {facts['rule_version']}。",
        ]
    )


def _request_with_added_system_prompt(request: ModelRequest, prompt: str) -> ModelRequest:
    existing = request.system_message
    base = _message_text(existing)
    guarded = SystemMessage(content=f"{base}\n\n{prompt}" if base else prompt)
    return request.override(system_message=guarded)


def _initial_retry_request(request: ModelRequest, prompt: str) -> ModelRequest:
    """重試時只暴露已註冊的 eligibility tool，降低相容 adapter 負擔。"""

    guarded = _request_with_added_system_prompt(request, prompt)
    eligibility_tools = [
        tool
        for tool in request.tools
        if getattr(tool, "name", None) == "eligibility_check"
        or (isinstance(tool, dict) and tool.get("name") == "eligibility_check")
    ]
    if not eligibility_tools:  # pragma: no cover - create_agent 註冊契約破壞時保守回退
        return guarded
    return guarded.override(
        # 不把可能含提示注入或不必要 PII 的原始對話再次送入 retry；system prompt
        # 已只有 PII 後、literal parser 明確抽出的必要欄位。
        messages=[
            HumanMessage(
                content=(
                    "請依 system 提供的結構化欄位，立即呼叫唯一的 "
                    "eligibility_check 工具；不要輸出其他文字。"
                )
            )
        ],
        tools=eligibility_tools,
        # 支援 tool_choice 的 provider 會直接強制；目前 Ollama connector 會忽略，
        # 但仍只看得到上方唯一一個已註冊工具。
        tool_choice="eligibility_check",
    )


def _attach_validated_arguments(
    request: ToolCallRequest, result: ToolMessage | Command[Any]
) -> ToolMessage | Command[Any]:
    """把實際執行參數留在不送給模型的 artifact，供後段 renderer 使用。"""

    if not isinstance(result, ToolMessage):
        return result
    args = request.tool_call.get("args")
    if not isinstance(args, dict):
        return result
    artifact = dict(result.artifact) if isinstance(result.artifact, dict) else {}
    artifact["validated_arguments"] = dict(args)
    return result.model_copy(update={"artifact": artifact})


def _latest_human_text(messages: list[BaseMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return _message_text(message)
    return ""


def _previous_reply(messages: list[BaseMessage]) -> str:
    """最新一則使用者訊息之前，系統最後說的話。"""

    seen_human = False
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            if seen_human:
                return ""
            seen_human = True
        elif seen_human and isinstance(message, AIMessage) and _message_text(message):
            return _message_text(message)
    return ""


def _intake_prompt(messages: list[BaseMessage], state: Any) -> str | None:
    view = _review_case(messages, state)
    latest = _latest_tool_message(messages, "eligibility_check")
    payload = _tool_payload(latest[1]) if latest is not None else None
    visible_facts = {
        name: value
        for name, value in view.eligibility_args().items()
        if not _is_missing(name, value)
    }
    lines = [
        "跨輪資料蒐集保護（不是資格或金額結論）：",
        "使用者說過、或先前已送進資格工具的非空欄位如下："
        + json.dumps(visible_facts, ensure_ascii=False, sort_keys=True),
        f"本次必須使用的規則版本：{view.rule_version}。",
    ]
    if view.cms_is_unknown:
        lines.append(
            "使用者已明確表示尚未取得正式 CMS；official_cms_level 必須維持 null，"
            "不得呼叫 copay_estimate、不得從 CMS 2 至 8 級參考範圍猜個人等級。"
        )
    if payload and payload.get("status") == "INSUFFICIENT_INFORMATION":
        missing = [
            _FIELD_LABELS.get(str(field), str(field))
            for field in payload.get("missing_fields", [])
        ]
        lines.extend(
            [
                "上一次 eligibility_check 仍缺少：" + "、".join(missing) + "。",
                "若最新使用者訊息補了其中任何欄位，必須先重新呼叫 eligibility_check，"
                "並同時帶上先前非空欄位；不得先呼叫 copay_estimate 或 build_report_draft。",
                "若仍缺資料，只追問尚未提供的欄位。",
            ]
        )
    return "\n".join(lines)


def _missing_followup(
    messages: list[BaseMessage],
    payload: dict[str, Any],
    *,
    explicit_eligibility: dict[str, Any] | None = None,
    explicit_copay: dict[str, Any] | None = None,
) -> str:
    state = {
        "case_explicit_eligibility_facts": explicit_eligibility,
        "case_explicit_copay_facts": explicit_copay,
    }
    return _ask_for_missing(messages, payload, _review_case(messages, state))


def _ask_for_missing(
    messages: list[BaseMessage], payload: dict[str, Any], view: _CaseView
) -> str:
    missing_fields = [str(name) for name in payload.get("missing_fields", [])]
    if not missing_fields:
        return "請補充尚未提供的資格初篩資料。"

    # 工具回傳的 missing_fields 可能仍含使用者之後補上的欄位，不再列入問題。
    values = view.values
    unanswered = [name for name in missing_fields if name not in values]
    if not unanswered:
        return "我已記下這些資料，正在重新檢查資格初篩條件。"

    # 一次只追問一組相近資訊，避免把整張表單反覆丟回給使用者。
    question_groups = (
        ("age",),
        ("has_functional_impairment", "impairment_duration_months"),
        ("residence_status",),
        (
            "indigenous",
            "has_disability_certificate",
            "has_dementia_diagnosis",
            "is_pac_case",
        ),
        ("official_cms_level",),
    )
    # 已經說不知道的項目不重問；其他都問完後，說明要去哪裡確認。
    selected: list[str] = []
    for group in question_groups:
        selected = [
            name for name in group if name in unanswered and name not in view.unsure
        ]
        if selected:
            break
    if not selected:
        labels = "；".join(_FIELD_LABELS.get(name, name) for name in unanswered)
        return (
            f"還缺這些會影響資格初篩的資料：{labels}。不確定的話，這裡沒辦法再往下判斷；"
            "可以先撥打 1966 長照專線，請照管中心協助確認，查到後再回來補充。"
        )

    missing = [_FIELD_LABELS.get(name, name) for name in selected]
    followup = (
        _FOLLOWUP_PREFIX + "；".join(missing) + "。"
        "先回答這一組即可；不知道的項目可直接說不知道。"
    )
    latest = _latest_human_text(messages)
    if followup in _previous_reply(messages) and not _ASKS_BACK_PATTERN.search(latest):
        return (
            "剛才的回答我還沒辦法判斷，麻煩直接用「是」「不是」、數字或住處回答。"
            + followup
        )
    return followup


class CaseIntakeMiddleware(AgentMiddleware):
    """保留已抽取欄位、強制現制預設，並阻止跨階段工具跳躍。"""

    state_schema = CaseIntakeState

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """在工具節點前保存該輪明確事實，避免不同節點的訊息視圖不一致。"""

        del runtime
        messages = _messages_from_state(state)
        if not messages:
            return None
        view = _review_case(messages)
        facts = view.facts.certain
        return {
            "case_explicit_eligibility_facts": {
                **_eligibility_view(facts),
                "rule_version": view.rule_version,
            },
            "case_explicit_copay_facts": {
                **_copay_view(facts),
                "rule_version": view.rule_version,
            },
        }

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Any]) -> Any:
        request = _close_abandoned_tool_calls(request)
        prompt = _intake_prompt(request.messages, request.state)
        guarded_request = request
        if prompt:
            guarded_request = _request_with_added_system_prompt(request, prompt)
        response = handler(guarded_request)
        retry_prompt = (
            None
            if _response_has_tool_calls(response)
            else _initial_eligibility_retry_prompt(guarded_request)
        )
        if retry_prompt is not None:
            retry_request = _initial_retry_request(guarded_request, retry_prompt)
            response = handler(retry_request)
            response = _normalize_explicit_tool_call_content(
                response, allowed_tools={"eligibility_check"}
            )
        return _guard_model_response(request, response)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[Any]],
    ) -> Any:
        request = _close_abandoned_tool_calls(request)
        prompt = _intake_prompt(request.messages, request.state)
        guarded_request = request
        if prompt:
            guarded_request = _request_with_added_system_prompt(request, prompt)
        response = await handler(guarded_request)
        retry_prompt = (
            None
            if _response_has_tool_calls(response)
            else _initial_eligibility_retry_prompt(guarded_request)
        )
        if retry_prompt is not None:
            retry_request = _initial_retry_request(guarded_request, retry_prompt)
            response = await handler(retry_request)
            response = _normalize_explicit_tool_call_content(
                response, allowed_tools={"eligibility_check"}
            )
        return _guard_model_response(request, response)

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        guarded = _guard_tool_call(request)
        if isinstance(guarded, ToolMessage):
            return guarded
        return _attach_validated_arguments(guarded, handler(guarded))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        guarded = _guard_tool_call(request)
        if isinstance(guarded, ToolMessage):
            return guarded
        return _attach_validated_arguments(guarded, await handler(guarded))

    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        del runtime
        messages = _messages_from_state(state)
        if not messages or not isinstance(messages[-1], AIMessage):
            return None
        latest_response = messages[-1]
        if latest_response.tool_calls or _message_text(latest_response).strip():
            return None

        followup = missing_information_followup(state)
        return {"messages": [AIMessage(content=followup)]} if followup else None


def missing_information_followup(state: Any) -> str | None:
    """這一輪的資格初篩仍缺資料時，回傳要問使用者的問題。"""

    messages = _messages_from_state(state)
    latest = _latest_tool_message(_current_turn(messages), "eligibility_check")
    payload = _tool_payload(latest[1]) if latest is not None else None
    if not payload or payload.get("status") != "INSUFFICIENT_INFORMATION":
        return None
    return _missing_followup(
        messages,
        payload,
        explicit_eligibility=state.get("case_explicit_eligibility_facts"),
        explicit_copay=state.get("case_explicit_copay_facts"),
    )


def turn_limit_followup(state: Any) -> str | None:
    """這一輪被迫停下時，依目前已知的資料列出還缺的必要項目，並問下一組；不呼叫模型。"""

    messages = _messages_from_state(state)
    view = _review_case(messages, state)
    if view.facts.question or _draft_was_declined(messages):
        return _next_question(messages, view)
    values = {name: view.values.get(name) for name in _ELIGIBILITY_FIELDS}
    try:
        values["residence_status"] = ResidenceStatus(values["residence_status"] or "UNKNOWN")
        values["rule_version"] = RuleVersion(view.rule_version)
        for_eligibility = list(assess_eligibility(EligibilityInput(**values)).missing_fields)
    except (TypeError, ValueError):
        return None  # 模型填了範圍外的值，無法判斷還缺什麼
    for_copay = view.missing_for_copay() if values[CMS_FIELD] is not None else []
    if not for_eligibility and not for_copay:
        return "目前沒有缺少必要資料，請換個說法再送出一次。"
    missing = (*for_eligibility, *for_copay)
    # 使用者談過、但還讀不出確定答案的項目，不能說成沒提供。
    unclear = [_MISSING_NAMES[name] for name in missing if name in view.evidence]
    absent = [_MISSING_NAMES[name] for name in missing if name not in view.evidence]
    listed = f"目前還缺：{'、'.join(absent)}。" if absent else ""
    if unclear:
        listed += f"你提過、但還沒能確認：{'、'.join(unclear)}。"
    question = (
        _ask_for_missing(messages, {"missing_fields": for_eligibility}, view)
        if for_eligibility
        else _ask_for_copay(view)
    )
    return f"{listed}{question}"


__all__ = [
    "CaseIntakeMiddleware",
    "CaseIntakeState",
    "UNVERIFIED_AMOUNT_PATTERN",
    "CURRENT_WITH_HISTORICAL_COMPARISON_DIRECTIVE",
    "asks_legacy_comparison",
    "legacy_comparison_intent",
    "explicit_cms_intent",
    "merge_explicit_case_facts",
    "missing_information_followup",
    "turn_limit_followup",
]

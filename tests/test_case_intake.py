"""使用者說法的判讀：看得懂才採用，看不懂就交給模型，缺資料時直接問。"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from pydantic import Field

from ltc_benefit_agent.agent.config import AgentProvider, AgentSettings
from ltc_benefit_agent.agent.factory import build_agent_runtime
from ltc_benefit_agent.agent.intake import (
    _review_case,
    _rule_version_intent,
    legacy_comparison_intent,
    merge_explicit_case_facts,
)
from ltc_benefit_agent.agent.literal_facts import (
    CaseFacts,
    collect_facts,
    read_message,
    read_messages,
    read_reply,
)
from ltc_benefit_agent.agent.reports import render_report
from ltc_benefit_agent.agent.service import AgentTurnResult, BenefitAgentService
from ltc_benefit_agent.agent.workflow import MAX_MODEL_CALLS_PER_TURN
from ltc_benefit_agent.tools.copay import WelfareCategory
from ltc_benefit_agent.tools.eligibility import EligibilityInput, ResidenceStatus
from ltc_benefit_agent.tools.rules import RuleVersion

AGE = "age"
INDIGENOUS = "indigenous"
DISABILITY = "has_disability_certificate"
DEMENTIA = "has_dementia_diagnosis"
PAC = "is_pac_case"
NEED = "has_functional_impairment"
MONTHS = "impairment_duration_months"
HOME = "residence_status"
CMS = "official_cms_level"
WELFARE = "welfare_category"
CAREGIVER = "has_foreign_caregiver"
SPEND = "planned_spend"

BASE_TURN = "爸爸 60 歲，洗澡需要協助，已持續 8 個月，住家裡"
BASE_FACTS = {AGE: 60, NEED: True, MONTHS: 8, HOME: "COMMUNITY"}
NO_IDENTITY = {INDIGENOUS: False, DISABILITY: False, DEMENTIA: False, PAC: False}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (BASE_TURN, BASE_FACTS),
        ("有身障證明，沒有失智", {DISABILITY: True, DEMENTIA: False}),
        ("確診失智，沒有身障證明", {DISABILITY: False, DEMENTIA: True}),
        ("不是原住民、沒有身障證明、是 PAC 個案", {INDIGENOUS: False, DISABILITY: False, PAC: True}),
        ("原住民、身障、失智、PAC 都沒有", NO_IDENTITY),
        ("原住民：無、身障證明：無、失智：無、PAC：無", NO_IDENTITY),
        ("沒有原住民身分", {INDIGENOUS: False}),
        ("洗澡和穿衣需要他人協助", {NEED: True}),
        ("失能 1 年 6 個月", {NEED: True, MONTHS: 18}),
        ("住在家裡，沒有住在住宿式機構", {HOME: "COMMUNITY"}),
        ("和家人同住", {HOME: "COMMUNITY"}),
        ("住在住宿式機構", {HOME: "RESIDENTIAL_INSTITUTION"}),
        ("照管中心已核定 CMS 第 4 級", {CMS: 4}),
        ("ＣＭＳ ４ 級", {CMS: 4}),
        ("還沒接受 CMS 評估", {CMS: None}),
        ("一般戶，不是低收入戶", {WELFARE: "THIRD"}),
        ("中低收入戶", {WELFARE: "SECOND"}),
        ("屬一般戶", {WELFARE: "THIRD"}),
        ("沒有聘僱外籍看護", {CAREGIVER: False}),
        ("每月預計服務費 12,000 元", {SPEND: 12_000}),
        ("第三類，沒有外籍看護，預計 12,000 元", {WELFARE: "THIRD", CAREGIVER: False, SPEND: 12_000}),
        # 開場白、分隔和順序都不影響後面的資料
        ("想幫媽媽申請長照，她 82 歲，跟我住", {AGE: 82, HOME: "COMMUNITY"}),
        ("家人 70 歲，走路可能不方便", {AGE: 70}),
        ("CMS 4，82 歲", {CMS: 4, AGE: 82}),
        ("沒有身障證明、58 歲原住民", {DISABILITY: False, AGE: 58, INDIGENOUS: True}),
        (
            "不是原住民 沒有身障 確診失智 不是PAC",
            {INDIGENOUS: False, DISABILITY: False, DEMENTIA: True, PAC: False},
        ),
        ("原住民 無 身障 無", {INDIGENOUS: False, DISABILITY: False}),
        ("年齡打錯了，是 62 歲", {AGE: 62}),
    ],
)
def test_understood_statements_are_taken_literally(
    text: str, expected: dict[str, Any]
) -> None:
    facts = collect_facts([text])

    assert {field: facts.get(field, "沒有採用") for field in expected} == expected


@pytest.mark.parametrize(
    ("text", "field"),
    [
        # 疑問、假設、還沒發生的事
        ("是不是原住民會有差嗎？", INDIGENOUS),
        ("要醫師確診失智才能申請嗎？", DEMENTIA),
        ("什麼是 PAC 個案？", PAC),
        ("如果 CMS 4 可以補助多少", CMS),
        ("有外籍看護的話額度會變少嗎", CAREGIVER),
        ("之後打算送住宿式機構", HOME),
        ("65 歲以上才能申請嗎？", AGE),
        ("我需要協助申請長照", NEED),
        # 不確定、過去、別人的情況
        ("不確定有沒有身障證明", DISABILITY),
        ("醫師懷疑是失智，還在等報告", DEMENTIA),
        ("之前有外籍看護，現在沒有了", CAREGIVER),
        ("以前是低收入戶，現在是一般", WELFARE),
        ("鄰居 CMS 5，我媽還沒評估", CMS),
        ("爸爸 85 歲，媽媽 62 歲", AGE),
        # 同一個詞、不同意思
        ("身障證明是第一類", WELFARE),
        ("健保是第一類被保險人", WELFARE),
        ("大約 3 月開始需要協助", MONTHS),
        ("媽媽發燒持續 3 天剛出院", MONTHS),
        ("每週需要協助 3 天", MONTHS),
        ("CMS 5 月底才會評", CMS),
        ("CMS 2 或 3", CMS),
        ("服務費 1 萬 5 千元", SPEND),
        ("服務費 5000~8000 元", SPEND),
        ("居服一週 3 次，每次服務費 520 元", SPEND),
        ("服務費 1,5000 元", SPEND),
        ("服務費 99999999999999999999 元", SPEND),
        ("CMS 6 - 82 歲", AGE),
        # 後半句改變了前半句的意思
        ("70 歲，不對，是 75", AGE),
        ("65 歲，下個月才滿", AGE),
        ("服務費 520 元，一週三次", SPEND),
        ("CMS 6，是我自己用網路量表算的", CMS),
        ("有外籍看護，申請中", CAREGIVER),
        ("有身障證明，但去年過期了", DISABILITY),
        ("有身障證明，還在評估", DISABILITY),
        ("不需要協助，我只是想問額度", NEED),
        ("CMS 5 級，可以多領多少？", CMS),
        ("需要協助 6 個月，才能申請嗎？", MONTHS),
        ("低收入戶沒有", WELFARE),
        ("不需要協助，謝謝", NEED),
        ("自己住在養護機構的套房", HOME),
        # 「有身障」不等於領有證明；證明也有「第幾類」
        ("有身障", DISABILITY),
        ("有身障證明，中度，第一類", WELFARE),
        ("82 歲 第 2 類", WELFARE),
    ],
)
def test_unclear_statements_are_left_to_the_model(text: str, field: str) -> None:
    assert field not in collect_facts([text])


@pytest.mark.parametrize(
    ("texts", "field", "expected"),
    [
        (["還不知道 CMS 等級", "查到了，是 CMS 第 4 級"], CMS, 4),
        (["CMS 4", "CMS 第 6 級"], CMS, 6),
        (["低收入戶", "一般戶"], WELFARE, "THIRD"),
        (["服務費 10000 元", "服務費 15000 元"], SPEND, 15_000),
        (["沒有外籍看護", "上個月請了一位印尼看護"], CAREGIVER, True),
        (["CMS 4", "不對，我媽還沒評估"], CMS, None),
        (["應該是 CMS 4 吧，還沒正式評估"], CMS, None),
    ],
)
def test_later_statement_replaces_earlier_value(
    texts: list[str], field: str, expected: Any
) -> None:
    assert collect_facts(texts)[field] == expected


@pytest.mark.parametrize(
    ("texts", "field"),
    [
        (["爸爸 75 歲", "剛剛年齡打錯了，應該是 57"], AGE),
        (["CMS 4 級", "其實還沒評，是我自己猜的"], CMS),
        (["住家裡", "她上週已經搬去養護中心了"], HOME),
        (["低收入戶", "更正，不是低收入戶"], WELFARE),
        (["服務費 10000 元", "不要管服務費，用滿額算"], SPEND),
        (["有身障證明", "我看錯了，那張是重大傷病卡"], DISABILITY),
        # 只給新的數字，或換一種說法
        (["爸爸 65 歲", "抱歉按錯，是 56"], AGE),
        (["CMS 4", "是 5"], CMS),
        (["CMS 4", "複評結果出來變 6 了"], CMS),
        (["服務費 10000 元", "那如果是 20000 元呢"], SPEND),
        (["住在住宿式機構", "已經接回家了"], HOME),
        (["有外籍看護", "她回國了"], CAREGIVER),
        (["沒有失智", "上週確診了"], DEMENTIA),
        (["低收入戶", "資格被取消了"], WELFARE),
    ],
)
def test_unclear_correction_releases_earlier_value(
    texts: list[str], field: str
) -> None:
    assert field in collect_facts(texts[:1])
    assert field not in collect_facts(texts)


def test_questions_do_not_withdraw_values_the_user_already_gave() -> None:
    known = CaseFacts(certain={CMS: 4})

    assert not read_message(known, "那 CMS 5 級可以多領多少？").withdrawn
    assert read_message(known, "不對，我媽還沒評 CMS").certain[CMS] is None


def test_unrelated_talk_keeps_the_other_values() -> None:
    first = "爸爸 82 歲，不是原住民，住家裡，CMS 不知道"
    facts = collect_facts([first, "他走路都要人扶", "請不要推估 CMS，只提供參考表", "謝謝"])

    assert facts == {AGE: 82, INDIGENOUS: False, HOME: "COMMUNITY", CMS: None}


@pytest.mark.parametrize(
    ("reply", "answered", "unsure"),
    [
        ("都沒有", set(NO_IDENTITY), set()),
        ("沒有", set(NO_IDENTITY), set()),
        ("否、否、否、否", set(NO_IDENTITY), set()),
        ("PAC 不知道，其他都沒有", set(NO_IDENTITY) - {PAC}, {PAC}),
        ("不知道", set(), set(NO_IDENTITY)),
        ("不是原住民", {INDIGENOUS}, set()),
        # 不是在回答：模型這時填的「否」不能採用
        ("謝謝", set(), set()),
        ("等一下，我問一下我哥", set(), set()),
        ("為什麼要問這些？", set(), set()),
        ("我不知道要怎麼申請", set(), set()),
        ("都是我在照顧", set(), set()),
        # 四項裡的一個「有」，不知道是哪一項
        ("有", set(), set()),
    ],
)
def test_only_real_answers_count_as_answers(
    reply: str, answered: set[str], unsure: set[str]
) -> None:
    assert read_reply(reply, set(NO_IDENTITY)) == (answered, unsure)


def test_empty_amount_does_not_crash_the_turn() -> None:
    _, copay = merge_explicit_case_facts("我不知道服務費, 可以幫我算嗎")

    assert SPEND not in copay


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("爸爸 2022 年中風後需要協助", "CURRENT_2026_07"),
        ("有舊制的身障手冊", "CURRENT_2026_07"),
        ("請用 2022 舊制看", "LEGACY_2022"),
        ("用 2022 年版規則算", "LEGACY_2022"),
        ("請比較舊制與現制", "CURRENT_2026_07"),
        ("不要用舊制", "CURRENT_2026_07"),
    ],
)
def test_only_an_explicit_request_switches_to_the_old_rules(
    text: str, version: str
) -> None:
    eligibility, copay = merge_explicit_case_facts(text)

    assert eligibility["rule_version"] == version
    assert copay["rule_version"] == version


class CarefulReaderModel(BaseChatModel):
    """讀得懂使用者、也會照流程呼叫工具的假模型；known 是它目前讀到的資料。"""

    known: dict[str, Any] = Field(default_factory=dict)
    reply: str = "請再補充資料。"
    search_forever: bool = False
    call_count: int = 0
    received: list[BaseMessage] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "careful-reader-test-model"

    def bind_tools(
        self, tools: Sequence[BaseTool | dict[str, Any]], **kwargs: Any
    ) -> CarefulReaderModel:
        del tools, kwargs
        return self

    def _tool(self, name: str, args: dict[str, Any]) -> AIMessage:
        # Gemini 套件會把同一個呼叫另存一份在 additional_kwargs。
        return AIMessage(
            content="",
            tool_calls=[{"name": name, "args": args, "id": uuid4().hex}],
            additional_kwargs={
                "function_call": {"name": name, "arguments": json.dumps(args)}
            },
        )

    def _check(self) -> AIMessage:
        fields = (AGE, INDIGENOUS, DISABILITY, DEMENTIA, PAC, NEED, MONTHS, CMS)
        args = {field: self.known.get(field) for field in fields}
        args[HOME] = self.known.get(HOME, "UNKNOWN")
        return self._tool("eligibility_check", args)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        self.call_count += 1
        self.received = list(messages)
        last = messages[-1]
        message = AIMessage(content=self.reply)
        if isinstance(last, HumanMessage):
            message = self._check()
        elif isinstance(last, ToolMessage) and self.search_forever:
            message = self._tool("faq_search", {"query": "申請流程"})
        elif isinstance(last, ToolMessage) and last.name == "eligibility_check":
            missing = json.loads(str(last.content)).get("missing_fields", [])
            # 自己明明填了卻被說缺資料時，會以為漏填而再查一次。
            if any(self.known.get(field) is not None for field in missing):
                message = self._check()
        return ChatResult(generations=[ChatGeneration(message=message)])


class HastyModel(CarefulReaderModel):
    """不照順序、也會自己編資料的假模型：依 script 逐一呼叫工具。"""

    script: list[tuple[str, dict[str, Any]]] = Field(default_factory=list)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        self.call_count += 1
        self.received = list(messages)
        message = AIMessage(content=self.reply)
        if self.script:
            message = self._tool(*self.script.pop(0))
        return ChatResult(generations=[ChatGeneration(message=message)])


class Conversation:
    def __init__(self, model: CarefulReaderModel | None = None, **options: Any) -> None:
        self.model = model or CarefulReaderModel(**options)
        settings = AgentSettings(
            provider=AgentProvider.GEMINI,
            gemini_model="offline-fake-model",
            ollama_f1_model="ltc-f1:q4_k_m",
            ollama_baseline_model="gemma3:12b",
            ollama_base_url="http://127.0.0.1:11434",
            is_space=False,
        )
        self.service = BenefitAgentService(
            build_agent_runtime(settings=settings, model=self.model)
        )

    def say(self, text: str, **known: Any) -> AgentTurnResult:
        self.model.known.update(known)
        self.model.call_count = 0
        return self.service.send_message("thread-intake", text)


def _checked_args(result: AgentTurnResult) -> dict[str, Any]:
    checks = [
        message
        for message in result.state["messages"]
        if isinstance(message, ToolMessage) and message.name == "eligibility_check"
    ]
    return checks[-1].artifact["validated_arguments"]


@pytest.mark.parametrize(
    ("answer", "known"),
    [
        ("都沒有", NO_IDENTITY),
        ("1.否 2.否 3.否 4.否", NO_IDENTITY),
        ("只有身障證明，其他都沒有", {**NO_IDENTITY, DISABILITY: True}),
        ("有失智，其他沒有", {**NO_IDENTITY, DEMENTIA: True}),
        ("原住民的部分沒有，身障也沒有，失智也沒有，PAC沒有", NO_IDENTITY),
    ],
)
def test_short_answer_to_the_identity_question_reaches_the_report(
    answer: str, known: dict[str, bool]
) -> None:
    talk = Conversation()
    asked = talk.say(BASE_TURN, **BASE_FACTS)
    assert "是否為原住民" in asked.latest_text

    result = talk.say(answer, **known)

    assert result.awaiting_approval
    checked = _checked_args(result)
    assert {field: checked[field] for field in known} == known


def test_plain_answers_do_not_exhaust_the_turn_limit() -> None:
    talk = Conversation()
    talk.say(
        "媽媽 82 歲，洗澡需要協助，已持續 8 個月", **{AGE: 82, NEED: True, MONTHS: 8}
    )

    result = talk.say("在家，我照顧", **{HOME: "COMMUNITY"})

    assert result.awaiting_approval
    assert talk.model.call_count < MAX_MODEL_CALLS_PER_TURN


def test_value_without_any_basis_is_asked_instead_of_checked_again() -> None:
    talk = Conversation()

    # 使用者完全沒提到住處；模型自己填的值不能採用，也不該一直重查。
    result = talk.say(
        "媽媽 82 歲，洗澡需要協助，已持續 8 個月",
        **{AGE: 82, NEED: True, MONTHS: 8, HOME: "COMMUNITY"},
    )

    assert not result.awaiting_approval
    assert "目前住家裡、團體家屋或住宿式機構" in result.latest_text
    assert "次數" not in result.latest_text
    assert talk.model.call_count == 2


def test_replaced_check_leaves_no_half_finished_tool_call() -> None:
    talk = Conversation()
    result = talk.say(
        "媽媽 82 歲，洗澡需要協助，已持續 8 個月",
        **{AGE: 82, NEED: True, MONTHS: 8, HOME: "COMMUNITY"},
    )

    reply = result.state["messages"][-1]
    assert reply.tool_calls == []
    assert "function_call" not in reply.additional_kwargs


def test_typing_a_correction_while_a_draft_waits_keeps_history_complete() -> None:
    talk = Conversation()
    draft = talk.say(
        "媽媽 82 歲，洗澡需要協助，已持續 8 個月，住家裡",
        **{AGE: 82, NEED: True, MONTHS: 8, HOME: "COMMUNITY"},
    )
    assert draft.awaiting_approval

    corrected = talk.say("年齡打錯了，是 72 歲", **{AGE: 72})

    assert corrected.awaiting_approval
    assert "- 年齡：72 歲" in (corrected.pending_report_preview or "")
    calls = [
        call["id"]
        for message in talk.model.received
        if isinstance(message, AIMessage)
        for call in message.tool_calls
    ]
    results = [
        message.tool_call_id
        for message in talk.model.received
        if isinstance(message, ToolMessage)
    ]
    assert calls == results


def test_corrected_value_does_not_come_back_from_an_earlier_check() -> None:
    talk = Conversation()
    talk.say(
        "媽媽 82 歲，洗澡需要協助，已持續 8 個月，住家裡，CMS 4",
        **{AGE: 82, NEED: True, MONTHS: 8, HOME: "COMMUNITY", CMS: 4},
    )

    result = talk.say("我記錯了，那是我婆婆的 CMS，我媽還沒評估", **{CMS: None})

    assert _checked_args(result).get(CMS) is None


def test_switching_to_another_person_drops_the_first_persons_data() -> None:
    first = "媽媽 82 歲，住家裡，CMS 4"
    assert collect_facts([first, "換算我爸，他 60 歲"]) == {AGE: 60}
    assert read_messages([first, "換算我爸，他 60 歲"]).switched_person
    # 只是提到照顧的人、或改一項資料，不算換人。
    assert collect_facts([first, "平常是爸爸在照顧"])[CMS] == 4
    assert collect_facts([first, "服務費改成 15000 元，媽媽"])[AGE] == 82


def test_bare_yes_answers_the_item_that_was_not_named() -> None:
    talk = Conversation()
    talk.say("媽媽 82 歲，住家裡", **{AGE: 82, HOME: "COMMUNITY"})

    result = talk.say("需要，兩年", **{NEED: True, MONTHS: 24})

    assert result.awaiting_approval
    assert _checked_args(result)[NEED] is True


def test_unknown_items_are_skipped_and_end_with_where_to_ask() -> None:
    talk = Conversation()
    talk.say(BASE_TURN, **BASE_FACTS)

    partly = talk.say(
        "PAC 不知道，其他都沒有",
        **{INDIGENOUS: False, DISABILITY: False, DEMENTIA: False},
    )

    assert "是否為 PAC" in partly.latest_text
    assert "是否為原住民" not in partly.latest_text
    assert "1966" in partly.latest_text
    assert "請先補充" not in partly.latest_text


def test_explanation_is_kept_when_the_user_asks_back() -> None:
    talk = Conversation(reply="PAC 是出院後的急性後期照護計畫。")
    talk.say(BASE_TURN, **BASE_FACTS)

    result = talk.say("PAC 是什麼？")

    assert "PAC 是出院後的急性後期照護計畫。" in result.latest_text
    assert "請先補充" in result.latest_text


def test_same_question_is_rephrased_when_the_answer_did_not_help() -> None:
    talk = Conversation()
    first = talk.say(BASE_TURN, **BASE_FACTS)

    second = talk.say("嗯")

    assert second.latest_text != first.latest_text
    assert "直接用「是」「不是」" in second.latest_text


def test_turn_limit_message_names_the_missing_item() -> None:
    talk = Conversation(search_forever=True)

    result = talk.say(BASE_TURN, **BASE_FACTS)

    assert talk.model.call_count == MAX_MODEL_CALLS_PER_TURN
    assert "處理次數已到上限" in result.latest_text
    assert "是否為原住民" in result.latest_text


def test_report_lists_the_values_it_used() -> None:
    known = EligibilityInput(
        age=70,
        indigenous=False,
        has_disability_certificate=True,
        has_dementia_diagnosis=None,
        is_pac_case=False,
        has_functional_impairment=True,
        impairment_duration_months=8,
        residence_status=ResidenceStatus.COMMUNITY,
        official_cms_level=4,
        rule_version=RuleVersion.CURRENT_2026_07,
    )

    report = render_report(
        eligibility_input=known,
        welfare_category=WelfareCategory.THIRD,
        has_foreign_caregiver=False,
        planned_spend=18_000,
    )

    section = report.split("## 採用的資料（請核對）")[1].split("\n## ")[0]
    for line in (
        "- 年齡：70 歲",
        "- 原住民：否",
        "- 身心障礙證明：有",
        "- 醫師確診失智：未提供",
        "- 生活需要他人協助：需要",
        "- 需要協助已持續：8 個月",
        "- 住處：住家裡",
        "- 正式 CMS：第 4 級",
        "- 福利類別：第三類（一般戶）",
        "- 外籍家庭看護：沒有",
        "- 每月預計服務費：NT$ 18,000",
    ):
        assert line in section


@pytest.mark.parametrize(
    ("reply", "kept"),
    [
        ("PAC 是急性後期照護。請問他有參加嗎？", True),
        ("PAC 是急性後期照護。您符合申請資格。", True),
        ("您可以申請，每月 10020 元。", False),
    ],
)
def test_explanation_drops_conclusions_amounts_and_other_questions(
    reply: str, kept: bool
) -> None:
    talk = Conversation(reply=reply)
    talk.say(BASE_TURN, **BASE_FACTS)

    text = talk.say("PAC 是什麼？").latest_text

    assert text.startswith("PAC 是急性後期照護。\n\n請先補充" if kept else "請先補充")
    assert "符合申請資格" not in text
    assert "元" not in text


FULL_TURN = "媽媽 82 歲，洗澡需要協助，已持續 8 個月，住家裡"
FULL_CASE = {AGE: 82, NEED: True, MONTHS: 8, HOME: "COMMUNITY"}
COPAY_TURN = f"{FULL_TURN}，CMS 4，一般戶，沒有外籍看護，服務費 10000 元"
COPAY_CASE = {**FULL_CASE, CMS: 4}
COPAY_ARGS = {"cms_level": 4, WELFARE: "THIRD", CAREGIVER: False, SPEND: 10_000}


def _steps(*names: str, **case: Any) -> list[tuple[str, dict[str, Any]]]:
    args = {
        "eligibility_check": {**COPAY_CASE, **case},
        "copay_estimate": COPAY_ARGS,
        "build_report_draft": {**COPAY_CASE, **case},
        "publish_report": {"report_id": "x", "report_markdown": "自己寫的報告"},
    }
    return [(name, args[name]) for name in names]


def _preview(result: AgentTurnResult) -> str:
    assert result.awaiting_approval
    return result.pending_report_preview or ""


@pytest.mark.parametrize(
    "reply", ["謝謝", "等一下，我問一下我哥", "為什麼要問這些？", "不知道，我再問問看"]
)
def test_made_up_answers_are_not_taken_when_the_user_did_not_answer(
    reply: str,
) -> None:
    talk = Conversation()
    talk.say(BASE_TURN, **BASE_FACTS)

    result = talk.say(reply, **NO_IDENTITY)

    assert not result.awaiting_approval
    assert "是否為原住民" in result.latest_text


def test_guessed_cms_is_not_used_even_when_the_user_mentions_an_assessment() -> None:
    model = HastyModel(script=_steps("eligibility_check", "copay_estimate"))

    preview = _preview(Conversation(model).say(f"請幫我評估，{FULL_TURN}，一般戶，沒有外籍看護"))

    assert "- 正式 CMS：未提供" in preview
    assert "CMS 未知：僅提供額度參考" in preview


def test_values_the_model_adds_while_writing_the_report_are_ignored() -> None:
    made_up = {DISABILITY: True, DEMENTIA: True, CMS: None}
    script = _steps("eligibility_check", "build_report_draft", **made_up)

    preview = _preview(Conversation(HastyModel(script=script)).say(FULL_TURN))

    assert "- 身心障礙證明：未提供" in preview
    assert "- 醫師確診失智：未提供" in preview


def test_missing_copay_facts_are_asked_instead_of_assumed() -> None:
    model = HastyModel(script=_steps("eligibility_check", "copay_estimate"))

    result = Conversation(model).say(f"{FULL_TURN}，CMS 4")

    assert not result.awaiting_approval
    assert "第一類（低收入戶）" in result.latest_text
    assert "外籍看護" in result.latest_text


def test_report_written_by_the_model_never_reaches_approval() -> None:
    model = HastyModel(script=_steps("publish_report", "publish_report"))

    preview = _preview(Conversation(model).say(FULL_TURN))

    assert "自己寫的報告" not in preview
    assert "- 年齡：82 歲" in preview


@pytest.mark.parametrize("first_tool", ["copay_estimate", "build_report_draft", "publish_report"])
def test_correction_after_a_draft_redoes_every_step(first_tool: str) -> None:
    model = HastyModel(
        script=_steps("eligibility_check", "copay_estimate", "build_report_draft")
    )
    talk = Conversation(model)
    assert "- 正式 CMS：第 4 級" in _preview(talk.say(COPAY_TURN))

    model.script = _steps(first_tool, first_tool, first_tool)
    preview = _preview(talk.say("我看錯了，CMS 是 5"))

    assert "- 正式 CMS：第 5 級" in preview


def test_repeating_one_tool_still_finishes_the_report() -> None:
    model = HastyModel(script=_steps(*["eligibility_check"] * 8))
    talk = Conversation(model)

    assert "- 正式 CMS：第 4 級" in _preview(talk.say(COPAY_TURN))
    assert model.call_count < MAX_MODEL_CALLS_PER_TURN


def test_declined_draft_is_not_produced_again_until_something_changes() -> None:
    talk = Conversation()
    assert talk.say(FULL_TURN, **FULL_CASE).awaiting_approval

    declined = talk.service.decide("thread-intake", "reject")
    assert not declined.awaiting_approval

    assert "- 年齡：72 歲" in _preview(talk.say("年齡打錯了，是 72 歲", **{AGE: 72}))


def test_old_draft_cannot_be_approved_after_the_user_keeps_talking() -> None:
    talk = Conversation()
    assert talk.say(FULL_TURN, **FULL_CASE).awaiting_approval
    talk.say("年齡打錯了，我再確認一下", **{AGE: None})

    with pytest.raises(ValueError, match="沒有待確認"):
        talk.service.decide("thread-intake", "approve")


@pytest.mark.parametrize("opening", ["換爸爸", "接下來是爸爸", "再幫我算爸爸", "那爸爸呢？他"])
def test_values_of_the_previous_person_are_not_carried_over(opening: str) -> None:
    talk = Conversation()
    talk.say(f"{FULL_TURN}，CMS 4，有身障證明", **COPAY_CASE, **{DISABILITY: True})

    # 模型沿用了媽媽的 CMS 和身障證明。
    result = talk.say(
        f"{opening}，60 歲，洗澡需要協助，已持續 12 個月，住家裡",
        **{AGE: 60, MONTHS: 12},
    )

    assert "是否領有身心障礙證明" in result.latest_text
    checked = _checked_args(result)
    assert checked[AGE] == 60
    assert checked.get(CMS) is None
    assert checked.get(DISABILITY) is None


def test_next_question_is_about_the_new_person() -> None:
    model = HastyModel(script=[("eligibility_check", BASE_FACTS)])
    talk = Conversation(model)
    assert "是否為原住民" in talk.say(BASE_TURN).latest_text

    # 這次模型只回文字、沒有重查；不能接著問爸爸還缺的那幾項。
    result = talk.say("換媽媽，住家裡")

    assert "實際年齡" in result.latest_text


def test_draft_made_before_a_recheck_is_not_published() -> None:
    seen_later = {**FULL_CASE, DEMENTIA: True}
    model = HastyModel(
        script=[
            ("eligibility_check", FULL_CASE),
            ("build_report_draft", {}),
            ("eligibility_check", seen_later),
            ("publish_report", {}),
        ]
    )

    preview = _preview(Conversation(model).say(f"{FULL_TURN}，醫師說是失智沒錯"))

    assert "- 醫師確診失智：是" in preview


def test_cms_found_after_saying_unknown_is_used() -> None:
    talk = Conversation()
    talk.say("媽媽 82 歲，洗澡需要協助，已持續 8 個月，CMS 不知道", **FULL_CASE)

    result = talk.say("住家裡，剛打去問，核定是第 4 級", **{CMS: 4})

    assert _checked_args(result)[CMS] == 4


def test_model_is_no_longer_told_cms_is_unknown_once_it_is_found() -> None:
    model = HastyModel(script=[("eligibility_check", FULL_CASE)])
    talk = Conversation(model)
    talk.say(f"{FULL_TURN}，CMS 不知道")
    assert "尚未取得正式 CMS" in str(model.received[0].content)

    talk.say("剛打去問，核定是第 4 級")

    assert "尚未取得正式 CMS" not in str(model.received[0].content)


def test_request_to_compare_rules_adds_the_old_table_to_the_current_report() -> None:
    model = HastyModel(
        script=_steps("eligibility_check", "copay_estimate", "build_report_draft")
    )

    preview = _preview(Conversation(model).say(f"請比較舊制與現制。{COPAY_TURN}"))

    assert "CURRENT_2026_07" in preview
    assert "LEGACY_2022" in preview


def test_blank_replies_never_show_raw_tool_output() -> None:
    model = HastyModel(script=[("faq_search", {"query": "申請流程"})], reply="")

    result = Conversation(model).say("長照怎麼申請？")

    assert not result.awaiting_approval
    assert "{" not in result.latest_text


def test_model_that_stops_before_the_estimate_does_not_stop_the_report() -> None:
    talk = Conversation()
    first = talk.say(f"{FULL_TURN}，CMS 4", **COPAY_CASE)

    assert "請再補充資料" not in first.latest_text
    assert "第一類（低收入戶）" in first.latest_text
    assert "外籍看護" in first.latest_text

    preview = _preview(talk.say("一般戶，沒有外籍看護，服務費 10000 元"))

    assert "| 合計自付 | NT$ 1,600 |" in preview


def test_amount_the_user_mentioned_is_not_silently_dropped() -> None:
    talk = Conversation()

    asked = talk.say(
        f"{FULL_TURN}，CMS 4，一般戶，沒有外籍看護。居服每次 520 元", **COPAY_CASE
    )
    assert not asked.awaiting_approval
    assert "每月預計的服務費總共是多少元？" in asked.latest_text

    # 只問一次；沒有答案就用額度上限示範，並寫明「未提供」。
    preview = _preview(talk.say("我還沒算過"))
    assert "- 每月預計服務費：未提供" in preview


EXAMPLES = Path(__file__).resolve().parents[1] / "docs" / "examples"
# 每份範例裡，使用者每次說完後，假模型讀到的資料。
EXAMPLE_FACTS: dict[str, list[dict[str, Any]]] = {
    "01-age65-known-cms.md": [
        {AGE: 65},
        {**NO_IDENTITY, NEED: True, MONTHS: 6, HOME: "COMMUNITY", CMS: 4},
        {},
    ],
    "02-indigenous-second-category.md": [
        {AGE: 55, INDIGENOUS: True, CMS: 3},
        {
            **{DISABILITY: False, DEMENTIA: False, PAC: False},
            **{NEED: True, MONTHS: 12, HOME: "COMMUNITY"},
        },
    ],
    "03-dementia-version-unknown-cms.md": [
        {AGE: 49, DEMENTIA: True},
        {
            **{INDIGENOUS: False, DISABILITY: False, PAC: False},
            **{NEED: True, MONTHS: 10, HOME: "COMMUNITY"},
        },
    ],
}


@pytest.mark.parametrize("name", EXAMPLE_FACTS)
def test_documented_examples_match_what_the_program_does(name: str) -> None:
    document = (EXAMPLES / name).read_text(encoding="utf-8")
    said = re.findall(r"^\*\*使用者\*\*：(.+)$", document, re.MULTILINE)
    assert len(said) == len(EXAMPLE_FACTS[name])

    talk = Conversation()
    for text, facts in zip(said, EXAMPLE_FACTS[name], strict=True):
        result = talk.say(text, **facts)
        assert f"**使用者**：{text}\n\n**Agent**：{result.latest_text}\n" in document

    assert f"## 待核准預覽\n\n{_preview(result).strip()}\n\n**使用者（人工確認）**" in document


MOTHER = "我媽媽78歲，住家裡，洗澡需要協助已經持續8個月，CMS 5級，一般戶，沒有外籍看護"


@pytest.mark.parametrize(
    "text",
    [
        "換我婆婆", "我爸爸也想申請", "也幫我爸看一下", "還有我爸爸也要問", "接著問爸爸的",
    ],
)  # fmt: skip
def test_asking_about_another_relative_starts_over(text: str) -> None:
    case = read_message(read_message(CaseFacts(), MOTHER), text)

    assert case.switched_person
    assert case.certain == {}


@pytest.mark.parametrize(
    "text",
    [
        "主要是我弟弟在照顧，他45歲", "我照顧他很吃力，已經60歲了", "平常是爸爸照顧，爸爸 68 歲",
        "照顧她的是我爸，68 歲", "我再問一下我哥哥", "最近換我爸爸照顧她", "換我弟弟付",
        "我爸也80歲了沒辦法顧她", "我先生65歲也快退休了",
    ],
)  # fmt: skip
def test_talking_about_caregivers_keeps_the_case(text: str) -> None:
    before = read_message(CaseFacts(), MOTHER)
    after = read_message(before, text)

    assert not after.switched_person
    assert not after.question
    assert after.certain == before.certain


def test_returning_to_the_first_relative_does_not_reuse_the_second() -> None:
    case = read_message(CaseFacts(), MOTHER)
    case = read_message(case, "換我爸爸，他82歲，CMS 3級")
    case = read_message(case, "回來看媽媽的")

    assert case.person == "媽媽"
    assert case.certain == {}


def test_a_different_age_is_checked_before_it_is_used() -> None:
    before = read_message(CaseFacts(), MOTHER)
    asked = read_message(before, "82歲")

    assert "更正" in asked.question
    assert asked.certain == before.certain
    assert read_message(asked, "更正").certain == {**before.certain, AGE: 82}
    assert read_message(asked, "換人").certain == {AGE: 82}


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("請用 2022 年的規定算", "LEGACY_2022"),
        ("用舊制算", "LEGACY_2022"),
        ("改回新制", "CURRENT_2026_07"),
        ("不要舊制，用新的規定", "CURRENT_2026_07"),
        ("他領舊制勞保退休金", None),
        ("以前用過舊制的居家服務", None),
        ("2026 年 3 月評估的", None),
    ],
)
def test_rule_version_needs_a_clear_request(text: str, version: str | None) -> None:
    assert _rule_version_intent(text) == version


@pytest.mark.parametrize(
    ("texts", "wanted"),
    [
        (["請比較舊制和現制"], True),
        (["請比較舊制和現制", "不用比較了，現制就好"], False),
        (["2022 年中風後行動跟以前不同"], None),
    ],
)
def test_comparison_can_be_turned_off(texts: list[str], wanted: bool | None) -> None:
    assert legacy_comparison_intent([HumanMessage(content=t) for t in texts]) is wanted


def test_a_value_the_user_took_back_is_not_accepted_again() -> None:
    messages = [HumanMessage(content=t) for t in ("低收入戶", "更正，不是低收入戶")]
    view = _review_case(messages)

    view.accept({WELFARE: "FIRST"})
    assert WELFARE not in view.values
    view.accept({WELFARE: "SECOND"})
    assert view.values[WELFARE] == "SECOND"


def test_user_is_told_when_a_waiting_draft_is_dropped() -> None:
    model = HastyModel(
        script=_steps(
            "eligibility_check", "copay_estimate", "build_report_draft", "publish_report"
        )
    )
    talk = Conversation(model)
    assert talk.say(COPAY_TURN).awaiting_approval

    model.reply = "部分負擔是自己要付的部分。"
    result = talk.say("部分負擔是什麼意思？")

    assert not result.awaiting_approval
    assert "草稿已經收回" in result.latest_text
    assert "草稿已經收回" not in talk.say("謝謝").latest_text


FATHER = "換我爸爸，80歲，CMS 3級，低收入戶"


def _read_all(*texts: str) -> CaseFacts:
    return read_messages(texts)


@pytest.mark.parametrize("answer", ["不是同一個人", "不一樣的人，是我爸", "是我公公", "換人"])
def test_another_person_gets_none_of_the_first_persons_data(answer: str) -> None:
    case = _read_all(MOTHER, "82歲，CMS 3級", answer)

    assert case.certain == {AGE: 82, CMS: 3}
    assert case.person != "媽媽"


@pytest.mark.parametrize("answer", ["更正", "不是換人", "是82歲", "她剛過生日"])
def test_a_correction_keeps_the_rest_of_the_case(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert case.certain == {**_read_all(MOTHER).certain, AGE: 82}


def test_the_person_named_in_the_answer_is_remembered() -> None:
    case = _read_all(MOTHER, "82歲，CMS 3級，低收入戶", "換人，是我公公", "回到媽媽")

    assert (case.person, case.certain) == ("媽媽", {})


@pytest.mark.parametrize(
    "texts",
    [
        (MOTHER.removeprefix("我媽媽"), "我爸爸也想申請，他CMS 3級"),
        (MOTHER, "那我嬸嬸呢？她CMS 3級"),
        (MOTHER, "那我自己呢？我CMS 3級"),
        (MOTHER, "換另一位", "CMS 3級"),
        (MOTHER, "我想問另一個人，CMS 3級"),
    ],
)
def test_unnamed_or_unusual_relatives_do_not_share_data(texts: tuple[str, ...]) -> None:
    assert _read_all(*texts).certain == {CMS: 3}


@pytest.mark.parametrize(
    "text",
    [
        "還是先看媽媽的報告好了", "媽媽", "我要問的是媽媽", "幫媽媽算", "請問媽媽可以領多少",
        "不對，是媽媽", "爸爸先不用，看媽媽",
    ],
)  # fmt: skip
def test_going_back_leaves_the_second_relatives_data(text: str) -> None:
    case = _read_all(MOTHER, FATHER, text)

    assert (case.person, case.certain) == ("媽媽", {})


@pytest.mark.parametrize("answer", ["不用", "不要", "不是", "先不要", "不要改成爸爸", "只是提一下"])
def test_refusing_to_switch_keeps_the_case(answer: str) -> None:
    case = _read_all(MOTHER, "爸爸是低收入戶", answer)

    assert case.certain == _read_all(MOTHER).certain
    assert not case.question


def test_an_unrelated_answer_is_asked_again_without_losing_data() -> None:
    case = _read_all(MOTHER, "爸爸是低收入戶", "今天天氣好")

    assert "爸爸" in case.question
    assert case.certain == _read_all(MOTHER).certain
    assert "媽媽和爸爸" in _read_all("我媽媽78歲，我爸爸80歲", "兩個都要").question


def test_a_payers_welfare_category_is_not_the_cases() -> None:
    case = _read_all(MOTHER, "每月服務費用20000元，我姊姊付一半，她是低收入戶")

    assert case.certain[WELFARE] == "THIRD"


def test_the_users_own_age_is_not_used_for_the_relative() -> None:
    case = _read_all("我媽媽住家裡，洗澡需要協助", "我今年66歲")

    assert AGE not in case.certain
    assert case.question


@pytest.mark.parametrize(
    "text", ["剛才的資料是我爸爸的，不是我媽媽的", "以上都錯了，重新來過"]
)
def test_the_whole_case_can_be_taken_back(text: str) -> None:
    case = _read_all(MOTHER, text)

    assert case.switched_person
    assert case.certain == {}


@pytest.mark.parametrize("text", ["不對，不是一般戶", "一般戶不對", "不是一般戶"])
def test_a_denied_category_is_not_refilled(text: str) -> None:
    view = _review_case([HumanMessage(content=t) for t in (MOTHER, text)])
    view.accept({WELFARE: "THIRD"})

    assert WELFARE not in view.values


@pytest.mark.parametrize(
    "text", ["舊制不用了", "取消舊制", "舊制就不用了，謝謝", "不想看舊制", "別管舊制", "舊制先不要"]
)
def test_declining_the_old_rules_returns_to_the_current_ones(text: str) -> None:
    assert _rule_version_intent(text) == "CURRENT_2026_07"
    assert legacy_comparison_intent([HumanMessage(content=text)]) is False


def test_old_rules_without_comparison() -> None:
    assert _rule_version_intent("不要比較，直接用舊制") == "LEGACY_2022"


@pytest.mark.parametrize("repeated", ["等", "剛", "先看", "媽媽的", "還是", "爸"])
def test_repeated_words_do_not_slow_the_reader(repeated: str) -> None:
    started = time.perf_counter()
    _read_all(MOTHER, (repeated * 80)[:78] + "x")

    assert time.perf_counter() - started < 1



@pytest.mark.parametrize(
    "answer", ["前面的才對", "原本的才對", "78歲才對", "82打錯了", "不對，還是78", "不變"]
)
def test_the_first_age_can_be_kept(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert case.certain == _read_all(MOTHER).certain
    assert not case.question


@pytest.mark.parametrize(
    "answer", ["對", "對，82歲", "是的，她剛滿82", "沒錯", "改成82", "她生日過了"]
)
def test_plain_confirmations_of_the_new_age_are_understood(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert case.age == 82
    assert case.person == "媽媽"
    assert not case.question


@pytest.mark.parametrize("answer", ["我沒有要評估爸爸", "別算爸爸", "爸爸沒有要申請", "否", "No"])
def test_more_ways_to_refuse_switching(answer: str) -> None:
    assert _read_all(MOTHER, "爸爸是低收入戶", answer).certain == _read_all(MOTHER).certain


@pytest.mark.parametrize(
    ("answer", "person", "age"),
    [("爸爸先不用", "媽媽", 78), ("不要爸爸", "媽媽", 78), ("爸爸", "爸爸", 80)],
)
def test_choosing_between_two_relatives(answer: str, person: str, age: int) -> None:
    case = _read_all("我媽媽78歲，我爸爸80歲", answer)

    assert (case.person, case.certain) == (person, {AGE: age})


@pytest.mark.parametrize(
    "text",
    [
        "剛才年齡打錯了，是79歲", "這些都是我媽媽的資料，請幫我算", "我媽重新開始洗腎了",
        "請重新開始計算", "剛剛打錯了，是CMS 4級", "前面服務費說錯了，服務費用15000元",
        "剛才的報告不對", "以上資料沒有錯了", "她本人不想申請", "還有另一位照顧者",
        "外籍看護最近換人", "另一位專員說可以", "我朋友也有申請，領很多",
        "我50歲，可以當照顧者嗎", "我自己照顧她", "平常是我自己照顧她",
    ],
)  # fmt: skip
def test_ordinary_remarks_do_not_restart_the_case(text: str) -> None:
    case = _read_all(MOTHER, text)

    assert case.person == "媽媽"
    assert not case.switched_person
    assert not case.question


def test_asking_about_someone_new_is_confirmed_first() -> None:
    case = _read_all(MOTHER, "女兒可以領補助嗎")

    assert "女兒" in case.question
    assert case.certain == _read_all(MOTHER).certain


def test_a_user_with_a_helper_is_still_the_case() -> None:
    case = _read_all("我78歲，女兒幫我填的，" + MOTHER.removeprefix("我媽媽78歲，"))

    assert case.person == "你自己"
    assert case.certain == _read_all(MOTHER).certain


def test_other_numbers_are_not_evidence_for_the_case() -> None:
    text = "我爸爸82歲，他也需要協助洗澡，CMS 3級，不過今天只問媽媽"
    view = _review_case([HumanMessage(content=t) for t in (MOTHER, text)])
    view.accept({AGE: 82, CMS: 3})

    assert (view.values[AGE], view.values[CMS]) == (78, 5)


@pytest.mark.parametrize(
    "answer",
    [
        "前面打錯了", "不是78歲", "82歲才對，不是78歲", "更正，前面打錯", "之前說錯了",
        "78打錯了", "對，前面打錯了", "82才對，78打錯了", "不是78是82", "78改成82",
        "前面那個錯了", "原本的不對", "82歲沒錯", "後面那個對", "這次的才對",
    ],
)  # fmt: skip
def test_the_new_age_wins_when_the_first_was_wrong(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert not case.question
    assert case.certain == {**_read_all(MOTHER).certain, AGE: 82}


@pytest.mark.parametrize(
    "answer",
    [
        "前面沒錯", "82不對", "不是82歲", "不是82是78", "是78不是82", "78沒錯，82打錯",
        "這次打錯了", "後面的不對", "新的不對", "之前說的才對",
    ],
)  # fmt: skip
def test_the_first_age_wins_when_the_new_one_was_wrong(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert not case.question
    assert case.certain == _read_all(MOTHER).certain


def test_contradicting_answers_about_the_age_are_asked_again() -> None:
    assert _read_all(MOTHER, "82歲", "78對，82也對").question


def test_naming_the_first_person_while_switching_still_switches() -> None:
    case = _read_all(MOTHER, "82歲，CMS 3級", "換人，之前的是媽媽")

    assert case.switched_person
    assert case.certain == {AGE: 82, CMS: 3}


@pytest.mark.parametrize(
    ("text", "field", "value"),
    [
        ("哥哥幫我查到CMS是4級", CMS, 4),
        ("女兒幫我查過了，CMS 4級", CMS, 4),
        ("女兒幫我問過區公所是低收入戶", WELFARE, "FIRST"),
    ],
)
def test_values_found_by_a_helper_are_used(text: str, field: str, value: Any) -> None:
    assert _read_all(MOTHER, text).certain[field] == value


def test_an_unclear_value_is_not_given_to_the_chosen_relative() -> None:
    case = _read_all("我爸爸80歲，我媽媽78歲，他CMS 3級", "媽媽")

    assert case.certain == {AGE: 78}


@pytest.mark.parametrize(
    "text",
    [
        "之前是我爸爸的外籍看護在幫忙", "另一位長輩也住一起", "可以換人來申請嗎",
        "本人領有身心障礙證明",
    ],
)  # fmt: skip
def test_more_remarks_that_do_not_restart_the_case(text: str) -> None:
    case = _read_all(MOTHER, text)

    assert (case.person, case.switched_person, case.question) == ("媽媽", False, "")


def test_each_relative_keeps_the_values_that_follow_their_name() -> None:
    text = "爸爸80歲，CMS 3級，媽媽78歲，CMS 5級"

    assert _read_all(text, "媽媽").certain == {AGE: 78, CMS: 5}
    assert _read_all(text, "爸爸").certain == {AGE: 80, CMS: 3}


@pytest.mark.parametrize(
    "answer",
    ["不要改", "不要更正", "不要改成82", "不更正", "不需要更正", "沒有要更正", "先不更正"],
)
def test_declining_the_correction_keeps_the_first_age(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert not case.question
    assert case.certain == _read_all(MOTHER).certain


@pytest.mark.parametrize(
    "answer",
    [
        "對，之前是78歲", "對，78是去年的", "78歲是去年的", "對，她去年78", "對，原本是78",
        "對，之前少算了", "剛剛打錯了",
    ],
)  # fmt: skip
def test_wording_that_is_easy_to_misread_is_never_guessed(answer: str) -> None:
    case = _read_all(MOTHER, "82歲", answer)

    assert case.question or case.certain[AGE] == 82


def test_other_values_in_the_age_answer_are_still_read() -> None:
    before = _read_all(MOTHER).certain

    assert _read_all(MOTHER, "82歲", "78才對，CMS 4級").certain == {**before, CMS: 4}
    assert _read_all(MOTHER, "82歲", "對，CMS是4級").certain == {**before, AGE: 82, CMS: 4}


def test_an_age_said_to_belong_to_someone_else_is_not_used() -> None:
    case = _read_all(MOTHER, "82歲", "82是我爸的年齡")

    assert case.person == "爸爸"
    assert case.switched_person

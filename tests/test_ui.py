from __future__ import annotations

import math
import re
import runpy
import socket
import subprocess
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import gradio as gr
import pytest
from gradio.state_holder import StateHolder
from langchain_core.messages import AIMessage

from ltc_benefit_agent.agent.config import AgentProvider
from ltc_benefit_agent.agent.service import AgentTurnResult
from ltc_benefit_agent.ui import app as ui_app
from ltc_benefit_agent.ui.app import (
    CONVERSATION_GUIDE,
    CSS,
    HEADER,
    HOW_TO,
    _updates,
    build_demo,
    ensure_port_available,
)
from ltc_benefit_agent.ui.controller import (
    MAX_MESSAGE_CHARACTERS,
    MAX_SESSIONS,
    MAX_TURNS_PER_SESSION,
    DemoLimitReached,
    GradioController,
    UiResponse,
    available_providers,
    provider_choices,
)


ROOT = Path(__file__).resolve().parents[1]


REPORT = """# 長照服務資格與補助初步建議書

## 估算額度表

| 項目 | 金額 |
|---|---:|
| 合計自付 | NT$ 1,920 |

## 引用來源

- [現行辦法](https://law.moj.gov.tw/)

## 免責聲明

僅供參考。
"""


class FakeService:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.decisions: list[str] = []

    def send_message(self, thread_id: str, text: str) -> AgentTurnResult:
        self.messages.append(f"{thread_id}:{text}")
        interrupt = SimpleNamespace(
            value={
                "action_requests": [
                    {
                        "name": "publish_report",
                        "args": {"report_id": "report-1", "report_markdown": REPORT},
                    }
                ]
            }
        )
        return AgentTurnResult(thread_id, {"messages": []}, (interrupt,))

    def decide(self, thread_id: str, decision: str) -> AgentTurnResult:
        self.decisions.append(f"{thread_id}:{decision}")
        content = REPORT if decision == "approve" else "已拒絕"
        metadata = (
            {"deterministic_published_report": True}
            if decision == "approve"
            else {}
        )
        return AgentTurnResult(
            thread_id,
            {"messages": [AIMessage(content=content, additional_kwargs=metadata)]},
            (),
        )


class EmptyReplyService:
    def send_message(self, thread_id: str, text: str) -> AgentTurnResult:
        del text
        return AgentTurnResult(thread_id, {"messages": []}, ())


def test_controller_keeps_sessions_isolated_and_masks_chat_echo() -> None:
    services: list[FakeService] = []

    def factory(provider: AgentProvider) -> FakeService:
        del provider
        service = FakeService()
        services.append(service)
        return service

    controller = GradioController(service_factory=factory)  # type: ignore[arg-type]
    first = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="我叫王小明，電話 0912-345-678，資料已齊。",
        history=[],
    )
    second = controller.submit(
        session_id="session-b",
        provider_value="gemini",
        compare_legacy=True,
        text="另一個家庭的資料已齊。",
        history=[],
    )

    assert len(services) == 2
    assert "王小明" not in first.history[0]["content"]
    assert "0912-345-678" not in first.history[0]["content"]
    assert "LEGACY_2022" not in services[0].messages[0]
    assert "INTERFACE_COMPARE_HISTORICAL_SNAPSHOT=true" in services[1].messages[0]
    assert "PRIMARY_RULE=CURRENT_2026_07" in services[1].messages[0]
    assert "LEGACY_2022" not in services[1].messages[0]
    assert "2022" not in services[1].messages[0]
    assert first.approval_visible and second.approval_visible


def test_controller_approval_exposes_same_preview_and_panels() -> None:
    service = FakeService()
    controller = GradioController(service_factory=lambda provider: service)  # type: ignore[arg-type]
    pending = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="資料已齊。",
        history=[],
    )
    approved = controller.decide(
        session_id="session-a",
        provider_value="gemini",
        decision="approve",
        history=pending.history,
    )

    assert approved.preview == pending.preview == REPORT
    assert "合計自付" in approved.details
    assert "現行辦法" in approved.sources
    assert approved.history[-1]["content"] == REPORT
    assert not approved.approval_visible


def test_controller_reject_directs_user_to_visible_followup_input() -> None:
    service = FakeService()
    controller = GradioController(service_factory=lambda provider: service)  # type: ignore[arg-type]
    pending = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="資料已齊。",
        history=[],
    )
    rejected = controller.decide(
        session_id="session-a",
        provider_value="gemini",
        decision="reject",
        history=pending.history,
    )

    assert rejected.status == "草稿未發布。請在下方回答欄補充或修正資料。"
    assert not rejected.approval_visible


def test_space_only_exposes_cloud_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    assert available_providers() == (AgentProvider.GEMINI,)
    assert provider_choices() == [("雲端模式", "gemini")]


class DemoHarness:
    """記下建立過的 service，並用假時鐘推進時間。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.services: list[FakeService] = []
        self.controller = GradioController(
            service_factory=self._create,  # type: ignore[arg-type]
            clock=lambda: self.now,
        )

    def _create(self, provider: AgentProvider) -> FakeService:
        del provider
        self.services.append(FakeService())
        return self.services[-1]

    def submit(self, session_id: str = "session-a", text: str = "資料已齊。") -> UiResponse:
        return self.controller.submit(
            session_id=session_id,
            provider_value="gemini",
            compare_legacy=False,
            text=text,
            history=[],
        )

    def decide(
        self, session_id: str = "session-a", decision: str = "approve"
    ) -> UiResponse:
        return self.controller.decide(
            session_id=session_id,
            provider_value="gemini",
            decision=decision,
            history=[],
        )


def test_space_rejects_long_message_before_creating_a_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    demo = DemoHarness()

    with pytest.raises(DemoLimitReached, match="1,000 字"):
        demo.submit(text="長" * (MAX_MESSAGE_CHARACTERS + 1))
    assert demo.services == []

    demo.submit(text="長" * MAX_MESSAGE_CHARACTERS)
    assert len(demo.services[0].messages) == 1


def test_space_hourly_limit_counts_decisions_and_keeps_pending_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    monkeypatch.setenv("LTC_DEMO_HOURLY_TURNS", "3")
    demo = DemoHarness()
    pending = demo.submit("session-a")
    demo.submit("session-b")
    demo.decide("session-b")

    demo.now = 3_599
    with pytest.raises(DemoLimitReached, match="一小時內"):
        demo.decide("session-a")
    with pytest.raises(DemoLimitReached, match="一小時內"):
        demo.submit("session-c")
    assert len(demo.services) == 2
    assert demo.services[0].decisions == []

    # 滑動視窗過去後，同一個 service 仍可核准原本的草稿。
    demo.now = 3_600
    assert demo.decide("session-a").preview == pending.preview
    assert demo.services[0].decisions == ["session-a:approve"]
    assert len(demo.services) == 2


def test_space_daily_limit_uses_a_sliding_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    monkeypatch.setenv("LTC_DEMO_DAILY_TURNS", "2")
    demo = DemoHarness()
    demo.submit()
    demo.now = 7_200
    demo.submit()

    demo.now = 86_399
    with pytest.raises(DemoLimitReached, match="24 小時內"):
        demo.submit()
    demo.now = 86_400
    demo.submit()
    with pytest.raises(DemoLimitReached, match="24 小時內"):
        demo.submit()
    assert len(demo.services[0].messages) == 3


@pytest.mark.parametrize("raw", [None, "", "0", "-5", "abc", "1.5", "inf"])
def test_space_limits_fall_back_to_defaults(
    monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    for name in ("LTC_DEMO_HOURLY_TURNS", "LTC_DEMO_DAILY_TURNS"):
        if raw is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, raw)
    demo = DemoHarness()
    # 每段對話另有上限，所以輪流用不同的對話。
    names = (f"session-{index % 10}" for index in range(1_000))

    for hour, turns in enumerate((60, 60, 60, 20)):
        demo.now = hour * 3_600
        for _ in range(turns):
            demo.submit(next(names))
        with pytest.raises(
            DemoLimitReached, match="一小時內" if turns == 60 else "24 小時內"
        ):
            demo.submit("session-new")
    assert sum(len(service.messages) for service in demo.services) == 200


def test_limits_do_not_apply_outside_a_space(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACE_ID", raising=False)
    monkeypatch.setenv("LTC_DEMO_HOURLY_TURNS", "1")
    monkeypatch.setenv("LTC_DEMO_DAILY_TURNS", "1")
    demo = DemoHarness()
    for _ in range(3):
        demo.submit(text="長" * (MAX_MESSAGE_CHARACTERS + 1))
    assert len(demo.services[0].messages) == 3


def test_refused_turn_shows_a_notice_and_leaves_the_page_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    monkeypatch.setenv("LTC_DEMO_HOURLY_TURNS", "1")
    notices: list[str] = []
    monkeypatch.setattr(gr, "Warning", lambda message, **_: notices.append(message))
    demo = DemoHarness()
    handlers = {fn.name: fn.fn for fn in build_demo(demo.controller).fns.values()}

    accepted = handlers["submit_message"]("資料已齊。", [], "gemini", False, "session-a")
    assert accepted[:2] == ("", "")
    history = accepted[2]
    # 單一 gr.skip() 代表所有輸出元件都不更新。
    assert (
        handlers["submit_message"]("補充資料", history, "gemini", False, "session-a")
        == gr.skip()
    )
    assert handlers["approve_report"](history, "gemini", "session-a") == gr.skip()
    assert len(notices) == 2
    assert all("一小時內的使用次數已達上限" in notice for notice in notices)


def test_one_conversation_is_capped_but_its_draft_can_still_be_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    demo = DemoHarness()
    demo.submit()
    demo.decide(decision="reject")
    for _ in range(MAX_TURNS_PER_SESSION - 2):
        demo.submit()

    with pytest.raises(DemoLimitReached, match="一段對話最多"):
        demo.submit()
    with pytest.raises(DemoLimitReached, match="一段對話最多"):
        demo.decide(decision="reject")
    demo.decide(decision="approve")
    assert demo.services[0].decisions == ["session-a:reject", "session-a:approve"]

    # 被擋下的兩次不計入共用次數：60 次裡用了 31 次，另一段對話還能用 29 次。
    for _ in range(29):
        demo.submit("session-b")
    with pytest.raises(DemoLimitReached, match="一小時內"):
        demo.submit("session-c")


def test_conversation_lost_on_the_server_is_reported_without_counting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPACE_ID", "owner/demo")
    monkeypatch.setenv("LTC_DEMO_HOURLY_TURNS", "2")
    demo = DemoHarness()
    history = demo.submit("session-a").history
    demo.controller.clear("session-a")

    for call in (
        lambda: demo.decide("session-a"),
        lambda: demo.controller.submit(
            session_id="session-a",
            provider_value="gemini",
            compare_legacy=False,
            text="補充資料",
            history=history,
        ),
    ):
        with pytest.raises(DemoLimitReached, match="已經清除"):
            call()
    assert len(demo.services) == 1

    # 沒有計次，所以還剩一次可以重新開始。
    demo.submit("session-a")
    assert len(demo.services) == 2


def test_closed_tab_clears_the_conversation_an_hour_after_page_load() -> None:
    demo = DemoHarness()
    blocks = build_demo(demo.controller)
    state = next(
        block for block in blocks.blocks.values() if isinstance(block, gr.State)
    )
    # 分頁還開著時不能過期。
    assert state.time_to_live == math.inf
    # Gradio 只會讓「被事件寫入過」的 State 過期；這裡靠載入頁面時寫入。
    assert any(
        [output._id for output in fn.outputs] == [state._id]
        and any(event == "load" for _, event in fn.targets)
        for fn in blocks.fns.values()
    )

    holder = StateHolder()
    holder.set_blocks(blocks)
    tab = holder["browser-tab"]
    tab[state._id] = "session-a"
    demo.submit("session-a")
    loaded_long_ago = (math.inf, datetime.now() - timedelta(seconds=3_601))

    tab.is_closed = True
    holder.delete_all_expired_state()
    demo.submit("session-a")
    assert len(demo.services) == 1

    tab.is_closed = False
    tab._state_ttl[state._id] = loaded_long_ago
    holder.delete_all_expired_state()
    demo.submit("session-a")
    assert len(demo.services) == 1

    tab.is_closed = True
    holder.delete_all_expired_state()
    demo.submit("session-a")
    assert len(demo.services) == 2


def test_restart_after_a_dropped_connection_keeps_the_new_conversation() -> None:
    demo = DemoHarness()
    blocks = build_demo(demo.controller)
    state = next(
        block for block in blocks.blocks.values() if isinstance(block, gr.State)
    )
    restart = next(fn for fn in blocks.fns.values() if fn.name == "clear_session")
    holder = StateHolder()
    holder.set_blocks(blocks)
    tab = holder["browser-tab"]
    tab[state._id] = "session-a"
    demo.submit("session-a")

    # 連線中斷過，而且離載入頁面已超過一小時；Gradio 不會再把這個分頁視為開著。
    tab.is_closed = True
    tab._state_ttl[state._id] = (
        math.inf,
        datetime.now() - timedelta(seconds=3_601),
    )
    holder.delete_all_expired_state()

    values = restart.fn(tab[state._id])
    outputs = [output._id for output in restart.outputs]
    assert len(values) == len(outputs)
    tab[state._id] = dict(zip(outputs, values, strict=True))[state._id]
    restarted = tab[state._id]
    demo.submit(restarted)
    holder.delete_all_expired_state()

    assert tab[state._id] == restarted
    demo.submit(restarted)
    assert len(demo.services) == 2


def test_least_recently_used_session_is_evicted_above_the_cap() -> None:
    demo = DemoHarness()
    for index in range(MAX_SESSIONS):
        demo.submit(f"session-{index}")
    demo.submit("session-0")
    assert len(demo.services) == MAX_SESSIONS

    demo.submit("session-new")
    demo.submit("session-0")
    assert len(demo.services) == MAX_SESSIONS + 1
    demo.submit("session-1")
    assert len(demo.services) == MAX_SESSIONS + 2


@pytest.mark.parametrize("entrypoint", ["app.py", "main"])
def test_launch_keeps_no_run_history_and_refuses_uploads(
    monkeypatch: pytest.MonkeyPatch, entrypoint: str
) -> None:
    launches: list[dict[str, object]] = []
    monkeypatch.setattr(
        gr.Blocks, "launch", lambda self, **options: launches.append(options)
    )
    monkeypatch.setattr(ui_app, "ensure_port_available", lambda host, port: None)
    if entrypoint == "main":
        ui_app.main()
    else:
        runpy.run_path(str(ROOT / entrypoint), run_name="__main__")

    assert len(launches) == 1
    assert launches[0]["run_history"] is False
    assert launches[0]["max_file_size"] == 1
    # Gradio 的 session 要比對話上限多，才不會先忘記對話的識別碼。
    assert launches[0]["state_session_capacity"] > MAX_SESSIONS


def test_page_and_readme_disclose_where_input_goes() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (HOW_TO, readme):
        assert "Google Gemini API" in text
        assert "不會把內容寫入檔案" in text
        assert "最晚在服務重啟時消失" in text


def test_space_metadata_and_install_entrypoint_are_complete() -> None:
    readme = (ROOT / "deploy" / "space" / "README.md").read_text(encoding="utf-8")
    assert readme.startswith("---\n")
    frontmatter = readme.split("---", 2)[1]
    for required in (
        "sdk: gradio",
        "sdk_version: 6.33.1",
        'python_version: "3.11"',
        "app_file: app.py",
        "fullWidth: true",
        "header: mini",
    ):
        assert required in frontmatter
    requirements_lines = (ROOT / "requirements.txt").read_text(
        encoding="utf-8"
    ).splitlines()
    active_requirements = [
        line for line in requirements_lines if line and not line.startswith("#")
    ]
    exported = subprocess.check_output(
        [
            "uv",
            "export",
            "--locked",
            "--format",
            "requirements.txt",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--no-annotate",
            "--no-header",
        ],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
    )
    assert active_requirements == exported.splitlines()
    assert "pydantic==2.12.4" in active_requirements

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_versions: dict[str, set[str]] = {}
    for package in lock["package"]:
        locked_versions.setdefault(package["name"], set()).add(package["version"])
    for line in exported.splitlines():
        requirement = line.split(" ; ", 1)[0]
        name, version = requirement.split("==", 1)
        assert version in locked_versions[name]
    app_source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'Path(__file__).resolve().parent / "src"' in app_source
    assert "sys.path.insert(0, str(SOURCE_ROOT))" in app_source


def test_empty_model_reply_separates_multiple_people() -> None:
    service = EmptyReplyService()
    controller = GradioController(service_factory=lambda provider: service)  # type: ignore[arg-type]
    response = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="兩位家人都需要評估",
        history=[],
    )

    assert response.history[-1]["role"] == "assistant"
    assert "不只一位家人" in response.history[-1]["content"]


def test_empty_model_reply_keeps_known_age_and_asks_actual_missing_info() -> None:
    service = EmptyReplyService()
    controller = GradioController(service_factory=lambda provider: service)  # type: ignore[arg-type]
    response = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="我阿公84歲，太老了不能騎機車，只能騎腳踏車，有攝護腺癌",
        history=[],
    )

    reply = response.history[-1]["content"]
    assert "84 歲" in reply
    assert "年齡或疾病名稱" in reply
    assert "洗澡" in reply and "如廁" in reply
    assert "先選" not in reply
    assert response.status == ""


def test_second_turn_accepts_gradio_text_content_blocks() -> None:
    service = EmptyReplyService()
    controller = GradioController(service_factory=lambda provider: service)  # type: ignore[arg-type]
    first = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="家人 84 歲，有攝護腺癌",
        history=[],
    )
    gradio_history = [
        {
            "role": item["role"],
            "content": [{"type": "text", "text": item["content"]}],
        }
        for item in first.history
    ]

    second = controller.submit(
        session_id="session-a",
        provider_value="gemini",
        compare_legacy=False,
        text="洗澡和穿衣需要協助，已持續 8 個月",
        history=gradio_history,
    )

    reply = second.history[-1]["content"]
    assert isinstance(reply, str)
    assert "原住民" in reply
    assert "住宿式機構" in reply


def test_demo_builds_without_loading_a_model() -> None:
    controller = GradioController(service_factory=lambda provider: FakeService())  # type: ignore[arg-type]
    demo = build_demo(controller)
    assert isinstance(demo, gr.Blocks)
    config = demo.get_config_file()
    assert any(component.get("type") == "state" for component in config["components"])
    chatbot = next(
        component
        for component in config["components"]
        if component.get("props", {}).get("label") == "評估對話"
    )
    assert chatbot["props"]["height"] == 440
    assert chatbot["props"]["min_height"] == 360
    assert chatbot["props"]["max_height"] == 620
    assert chatbot["props"]["autoscroll"] is True
    assert chatbot["props"]["layout"] == "bubble"
    assert chatbot["props"]["show_label"] is False
    assert chatbot["props"]["buttons"] == []
    assert chatbot["props"]["group_consecutive_messages"] is False
    conversation_section = next(
        component
        for component in config["components"]
        if component.get("props", {}).get("elem_id") == "conversation-section"
    )
    conversation_guide = next(
        component
        for component in config["components"]
        if component.get("props", {}).get("elem_id") == "conversation-guide"
    )
    chat_shell = next(
        component
        for component in config["components"]
        if component.get("props", {}).get("elem_id") == "chat-shell"
    )
    report_section = next(
        component
        for component in config["components"]
        if component.get("props", {}).get("elem_id") == "report-section"
    )
    onboarding_section = next(
        component
        for component in config["components"]
        if component.get("props", {}).get("elem_id") == "onboarding-section"
    )
    assert not any(
        component.get("props", {}).get("elem_id") == "rule-audit-status"
        for component in config["components"]
    )
    assert onboarding_section["props"]["visible"] is True
    assert conversation_section["props"]["visible"] is False
    assert conversation_guide["props"]["visible"] is True
    assert chat_shell["props"]["visible"] is True
    assert report_section["props"]["visible"] is False
    assert not any(
        component.get("props", {}).get("elem_id")
        in {"history-section", "current-question"}
        for component in config["components"]
    )
    assert any(
        component.get("props", {}).get("label") == "模型模式"
        for component in config["components"]
    )
    assert "長照資格與補助初步試算" in HEADER
    assert "資格與金額由確定性工具計算" not in HEADER
    assert "CMS 未知不猜級" not in HEADER
    assert "金額由 Python 計算" not in HEADER
    assert "報告發布前先確認" not in HEADER
    assert "照這 4 步操作" in HOW_TO
    assert "照這 4 步操作" in CONVERSATION_GUIDE
    assert "看最新問題" in CONVERSATION_GUIDE
    assert "在下方回答" in CONVERSATION_GUIDE
    assert "不知道就說「不知道」" in CONVERSATION_GUIDE
    assert "資料齊全後確認報告" in CONVERSATION_GUIDE
    assert "CMS 是照管中心評估後核定的長照需要等級" in HOW_TO
    assert "不知道 CMS 沒關係" not in HOW_TO
    assert "尚未評估就直接回答「不知道」" in HOW_TO
    assert "系統不會替你猜級" in HOW_TO
    assert "可稽核" not in HEADER
    assert "radial-gradient" not in CSS
    assert "font-size: 19px" in CSS
    assert 'input:not([type="checkbox"])' in CSS
    assert 'body [role="option"]' in CSS
    assert "min-height: 90px" in CSS
    assert "同時顯示 2022 舊制" in str(config)
    assert "先描述這位家人的情況" in str(config)
    assert "### 對話" in str(config)
    assert "繼續對話" in str(config)
    assert "輸入回答" in str(config)
    assert "送出回答" in str(config)
    assert "不知道的項目可以回答" in str(config)
    assert "#followup-input textarea" in str(config)
    assert "preventScroll" in str(config)
    assert "scroller.scrollTop = scroller.scrollHeight" in str(config)
    assert "#followup-action" in CSS
    assert "#conversation-guide" in CSS
    assert "counter-reset: guide-step" in CSS
    assert "content: counter(guide-step)" in CSS
    assert "linear-gradient(135deg, #f8fbf9 0%, #eaf3ef 100%)" in CSS
    assert "grid-template-columns: repeat(4, minmax(0, 1fr))" in CSS
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in CSS
    assert "請先說明家人的年齡" not in str(config)
    assert "進階設定（一般不用調整）" in str(config)
    assert "重新評估另一位家人" in str(config)
    assert "#chat-shell" in CSS
    assert "#history-section" not in CSS
    assert "font-size: 20px" in CSS
    assert "max-width: 960px" in CSS
    assert '#legacy-toggle label span' in CSS
    assert "font-size: 1.25rem" in CSS


def test_progressive_sections_only_appear_when_content_exists() -> None:
    empty = _updates(UiResponse([], "", "", "", False, "尚未開始"))
    assert empty[-3]["visible"] is True
    assert empty[-2]["visible"] is False
    assert empty[-1]["visible"] is False

    conversation = _updates(
        UiResponse(
            [
                {"role": "user", "content": "家庭情況"},
                {"role": "assistant", "content": "請問生活協助需求？"},
            ],
            "",
            "",
            "",
            False,
            "",
        )
    )
    assert conversation[0][-1]["content"] == "請問生活協助需求？"
    assert conversation[7]["visible"] is False
    assert conversation[-3]["visible"] is False
    assert conversation[-2]["visible"] is True
    assert conversation[-1]["visible"] is False

    report = _updates(
        UiResponse(
            [{"role": "assistant", "content": "草稿完成"}],
            REPORT,
            "明細",
            "來源",
            True,
            "待核准",
        )
    )
    assert report[6]["value"] == "待核准"
    assert report[-3]["visible"] is False
    assert report[-2]["visible"] is True
    assert report[-1]["visible"] is True


def test_port_check_never_closes_existing_listener() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with pytest.raises(RuntimeError, match="已被占用"):
            ensure_port_available("127.0.0.1", port)
        assert listener.fileno() >= 0


def _palette(selector: str) -> dict[str, str]:
    block = CSS.split(f"\n{selector} {{\n", 1)[1].split("\n}", 1)[0]
    return dict(re.findall(r"^  (--[\w-]+): (.+);$", block, re.MULTILINE))


def _contrast(first: str, second: str) -> float:
    def luminance(color: str) -> float:
        channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_dark_mode_replaces_every_colour() -> None:
    light, dark = _palette(":root"), _palette(":root body.dark")
    colours = {name for name, value in light.items() if value.startswith(("#", "rgb", "linear"))}

    assert colours - dark.keys() - {"--shadow-raised"} == set()


def test_colours_live_only_in_the_two_palettes() -> None:
    rest = CSS
    for selector in (":root", ":root body.dark"):
        rest = rest.replace(CSS.split(f"\n{selector} {{\n", 1)[1].split("\n}", 1)[0], "")

    assert set(re.findall(r"#[0-9a-f]{6}", rest)) == {"#ffffff"}


@pytest.mark.parametrize("selector", [":root", ":root body.dark"])
def test_text_is_readable_on_every_surface(selector: str) -> None:
    palette = _palette(selector)
    for text in ("--ink", "--ink-soft", "--accent-ink", "--marker", "--danger"):
        for surface in ("--page", "--surface", "--surface-muted", "--surface-tint"):
            assert _contrast(palette[text], palette[surface]) >= 4.5, (text, surface)
    for surface in ("--surface", "--surface-tint"):  # 提示文字只出現在輸入框裡
        assert _contrast(palette["--placeholder"], palette[surface]) >= 4.5
    for button in ("--accent", "--accent-hover"):
        assert _contrast("#ffffff", palette[button]) >= 4.5


def test_visited_links_are_readable_in_light_mode() -> None:
    palette = _palette(":root")
    visited = palette.get("--link-text-color-visited", "#3b82f6")  # 沒有指定時是 Gradio 預設的藍色
    for surface in ("--page", "--surface", "--surface-muted", "--surface-tint"):
        assert _contrast(visited, palette[surface]) >= 4.5, surface


def test_dark_gradio_parts_are_readable() -> None:
    palette = _palette(":root body.dark")

    def colour(name: str) -> str:
        value = palette[name]
        return palette[value[4:-1]] if value.startswith("var(") else value

    surfaces = [
        colour(f"--{name}")
        for name in (
            "body-background-fill", "block-background-fill", "input-background-fill",
            "background-fill-primary", "background-fill-secondary", "color-accent-soft",
        )
    ]  # fmt: skip
    surfaces += re.findall(r"#[0-9a-f]{6}", palette["--guide-fill"])
    assert palette["--guide-step-fill"] == "rgba(255, 255, 255, .04)"  # 幾乎不改變底色
    for surface in surfaces:
        assert _contrast(colour("--body-text-color"), surface) >= 7
        assert _contrast(colour("--accent-ink"), surface) >= 4.5
    for link in ("", "-hover", "-active", "-visited"):
        for surface in ("--page", "--surface", "--surface-tint"):
            assert _contrast(palette[f"--link-text-color{link}"], palette[surface]) >= 4.5

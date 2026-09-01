"""업무개발자 영역 — 뉴스검색 보고서 Agent (HITL 승인 게이트).

    (검색 필요?) → approve(사람 승인) → news(웹검색 ReAct 루프) → report(보고서 작성)
                ↘ report (검색 불필요하면 승인·검색 없이 바로 작성)

웹검색은 승인 후에만 수행한다. `request_approval`이 interrupt로 중단하고, 승인/반려로 재개(resume)한다.
news 는 tavily 검색 도구를 스스로 호출하는 ReAct 루프(도구 실행은 ToolNode) — 검색이 끝나면 report 가
모아진 결과로 최종 보고서를 쓴다. report 는 도구 없이 요약만 하므로 tool_use 를 남기지 않는다.

구조: spec → agentSpec.py · state → state.py · 그래프 → 이 파일 (에이전트별 패키지).
"""

from langchain_core.messages import AIMessage, SystemMessage
from langgraph.config import get_store
from langgraph.graph import END, START
from langgraph.prebuilt import tools_condition

from klafi.core import KlafiGraph, get_context, klafi_node, klafi_graph
from klafi.context.memory import user_scope
from klafi.hitl import request_approval
from klafi.model import init_chat_model

from common.mcp import (
    search,
)  # MCP 외부 도구(Tavily 웹검색). 미설정/미설치면 [] → 검색 없는 보고서.
from common.guardrails import no_tesla, mask_phone

from .agentSpec import spec
from .prompt import NEWS, REPORT, ROUTE
from .state import MessagesState


@klafi_graph(before=no_tesla, after=mask_phone)
class ReportAgent(KlafiGraph):
    spec = spec
    state_schema = MessagesState

    def define(self):
        tools = [*search]
        llm = init_chat_model("main").bind_tools(tools)  # news: 검색 도구 호출
        writer = init_chat_model("main")  # report: 도구 없이 요약(tool_use 재발 방지)
        router = init_chat_model("fast")  # 검색 필요 여부만 판정(값싼 모델)

        def needs_search(state: MessagesState) -> str:
            # 검색이 필요한 질문일 때만 승인→news. 아니면 곧장 report.
            ans = router.invoke([SystemMessage(ROUTE), *state["messages"]])
            return "approve" if "search" in str(ans.content).lower() else "report"

        @klafi_node("approve")
        def approve(state: MessagesState) -> dict:
            # ── HITL: 사람 승인 (여기서 interrupt). 승인 여부만 상태에 남기고 분기는 엣지에서. ──
            # 카드에 무엇을 검색할지 보이도록 사용자의 마지막 질문을 payload 로 넘긴다.
            question = next(
                (str(m.content) for m in reversed(state["messages"]) if getattr(m, "type", "") == "human"),
                "",
            )
            decision = request_approval(
                "뉴스검색 승인",
                payload={"검색 요청": question, "도구": "Tavily 웹검색"},
                approver="user",
            )
            if not decision.approved:
                return {
                    "approved": False,
                    "messages": [AIMessage("검색이 취소되었습니다.")],
                }
            return {"approved": True}

        @klafi_node("news")
        def news(state: MessagesState) -> dict:
            ctx = get_context()
            pref = get_store().get(
                user_scope(ctx.user_id or "anon"), "pref"
            )  # 공통 Memory
            lang = pref.value.get("lang") if pref else "ko"
            sys = SystemMessage(NEWS.format(lang=lang))
            return {"messages": [llm.invoke([sys, *state["messages"]])]}

        @klafi_node("report")
        def report(state: MessagesState) -> dict:
            sys = SystemMessage(REPORT.format())
            return {"messages": [writer.invoke([sys, *state["messages"]])]}

        self.add_node("approve", approve)
        self.add_node("news", news)
        self.add_node("tools", self.make_tool_node(tools))  # 검색 도구 실행(ToolNode)
        self.add_node("report", report)

        # 검색이 필요한 경우에만 승인/검색 경로로. 아니면 report 직행.
        self.add_conditional_edges(
            START, needs_search, {"approve": "approve", "report": "report"}
        )
        # 승인이면 검색, 반려면 종료
        self.add_conditional_edges(
            "approve",
            lambda s: "news" if s.get("approved") else END,
            {"news": "news", END: END},
        )
        # tool_call 있으면 tools 로(루프), 없으면 report 로
        self.add_conditional_edges(
            "news", tools_condition, {"tools": "tools", END: "report"}
        )
        self.add_edge("tools", "news")
        self.add_edge("report", END)

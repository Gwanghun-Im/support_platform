from langgraph.graph import MessagesState as _MessagesState


class MessagesState(_MessagesState):  # messages + HITL 승인 결과 플래그
    approved: bool

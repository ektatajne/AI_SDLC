from typing import List, Dict, Any, Optional, TypedDict
from ..schemas import RequirementMemory, SRSOutput

class AgentState(TypedDict):
    project_id: str
    messages: List[Dict[str, Any]]  # List of message dicts: {"sender": "user"|"agent", "text": "..."}
    memory: RequirementMemory
    srs: Optional[SRSOutput]
    phase: str  # "CONVERSATION", "AWAITING_APPROVAL", "APPROVED", "REJECTED", "ERROR"
    missing_info: List[str]
    validation_attempts: int
    user_feedback: Optional[Dict[str, Any]]  # {"status": "APPROVED"|"REJECTED", "comments": "..."}
    temp_srs_data: Optional[Dict[str, Any]]


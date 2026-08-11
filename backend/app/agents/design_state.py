from typing import List, Dict, Any, Optional, TypedDict
from ..schemas import SRSOutput, SDDOutput

class DesignAgentState(TypedDict):
    project_id: str
    approved_srs: SRSOutput
    project_metadata: Dict[str, Any]
    sdd: Optional[SDDOutput]
    validation_attempts: int
    validation_errors: List[str]
    user_feedback: Optional[Dict[str, Any]]  # {"status": "APPROVED"|"REJECTED", "comments": "..."}
    phase: str  # "generating" | "awaiting_approval" | "approved" | "rejected" | "error"
    temp_sdd_data: Optional[Dict[str, Any]]

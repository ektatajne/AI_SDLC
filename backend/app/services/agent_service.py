import json
from sqlalchemy.orm import Session
from typing import Dict, Any, Optional

from ..agents.requirement_agent import compiled_graph
from ..schemas import RequirementMemory, SRSOutput
from . import project_service

def get_graph_config(project_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": project_id}}

def get_agent_state_details(project_id: str) -> Dict[str, Any]:
    config = get_graph_config(project_id)
    state = compiled_graph.get_state(config)
    
    if not state.values:
        return {
            "messages": [],
            "memory": RequirementMemory(),
            "srs": None,
            "phase": "CONVERSATION",
            "missing_info": ["Project summary is missing."],
            "validation_attempts": 0
        }
        
    return {
        "messages": state.values.get("messages", []),
        "memory": state.values.get("memory", RequirementMemory()),
        "srs": state.values.get("srs"),
        "phase": state.values.get("phase", "CONVERSATION"),
        "missing_info": state.values.get("missing_info", []),
        "validation_attempts": state.values.get("validation_attempts", 0)
    }

def run_chat_step(db: Session, project_id: str, message_text: str) -> Dict[str, Any]:
    config = get_graph_config(project_id)
    
    # 1. Fetch current state values
    current_state = get_agent_state_details(project_id)
    
    # 2. Append new user message
    messages = list(current_state["messages"])
    messages.append({"sender": "user", "text": message_text})
    
    # 3. Log user message in activity logs
    project_service.log_activity(db, project_id, "USER_MESSAGE", message_text[:100])
    
    # 4. Invoke the graph
    inputs = {
        "project_id": project_id,
        "messages": messages,
        "memory": current_state["memory"],
        "validation_attempts": current_state["validation_attempts"],
        "phase": current_state["phase"],
        "temp_srs_data": None
    }
    
    # If the user explicitly asks to generate the SRS, force the phase
    msg_lower = message_text.lower()
    if "generate srs" in msg_lower or "compile srs" in msg_lower or msg_lower == "finish":
        inputs["phase"] = "GENERATING_SRS"
        
    outputs = compiled_graph.invoke(inputs, config)
    
    # 5. Process outputs
    phase = outputs.get("phase", "CONVERSATION")
    srs = outputs.get("srs")
    agent_msg = ""
    
    # Find last agent response
    agent_messages = [m for m in outputs.get("messages", []) if m["sender"] == "agent"]
    if agent_messages:
        agent_msg = agent_messages[-1]["text"]
        
    # If SRS is generated, sync to DB
    if srs:
        # Save SRS as a new version
        srs_dict = srs.dict() if hasattr(srs, "dict") else srs
        project_service.create_or_update_requirement_srs(db, project_id, srs_dict, status="PENDING")
        project_service.update_project_status(db, project_id, "REQUIREMENT", "AWAITING_APPROVAL")
        agent_msg = "The SRS document has been successfully compiled and is awaiting your review!"
        
    # Log agent action
    if agent_msg:
        project_service.log_activity(db, project_id, "AGENT_RESPONSE", agent_msg[:100])
        
    return {
        "agent_response": agent_msg,
        "memory": outputs.get("memory", current_state["memory"]),
        "srs": srs,
        "status": phase,
        "missing_info": outputs.get("missing_info", []),
        "validation_attempts": outputs.get("validation_attempts", 0)
    }

def resume_approval_step(db: Session, project_id: str, status: str, comments: Optional[str] = None, reviewer_name: Optional[str] = "Human Administrator") -> Dict[str, Any]:
    config = get_graph_config(project_id)
    
    feedback = {"status": status, "comments": comments or ""}
    
    # 1. Log review in database
    review_schema = project_service.schemas.HumanReviewSubmit(
        status=status,
        comments=comments,
        reviewer_name=reviewer_name
    )
    project_service.submit_human_review(db, project_id, "REQUIREMENT", review_schema)
    
    # 2. Update graph state at the human_approval node
    compiled_graph.update_state(config, {"user_feedback": feedback}, as_node="human_approval")
    
    # 3. Resume the graph (passing None to invoke continues from interrupt)
    outputs = compiled_graph.invoke(None, config)
    
    # 4. Fetch the final state
    phase = outputs.get("phase", "CONVERSATION")
    srs = outputs.get("srs")
    
    # Sync database based on approval or rejection
    if status == "APPROVED":
        # Save finalized version
        if srs:
            srs_dict = srs.dict() if hasattr(srs, "dict") else srs
            project_service.create_or_update_requirement_srs(db, project_id, srs_dict, status="APPROVED", comments=comments)
        project_service.update_project_status(db, project_id, "REQUIREMENT", "APPROVED")
        
        # 1. Update Project current phase to DESIGN and status to IN_PROGRESS
        project = project_service.get_project(db, project_id)
        if project:
            project.current_phase = "DESIGN"
            project.status = "IN_PROGRESS"
            db.commit()
            
        # 2. Log Transition Activity
        project_service.log_activity(db, project_id, "PHASE_TRANSITION", "Project transitioned automatically from REQUIREMENT to DESIGN phase.")
        
        # 3. Trigger Design generation automatically
        from . import design_service
        try:
            design_service.start_design_generation(db, project_id)
        except Exception as de:
            print(f"Error auto-starting design generation: {de}")
            pass
            
        agent_msg = "SRS Approved! Transitioning to Design Phase."
    else:
        # Rejected
        project_service.update_project_status(db, project_id, "REQUIREMENT", "REJECTED")
        if srs:
            srs_dict = srs.dict() if hasattr(srs, "dict") else srs
            project_service.create_or_update_requirement_srs(db, project_id, srs_dict, status="REJECTED", comments=comments)
        else:
            # If rejected, latest version status goes to rejected
            latest_version = project_service.get_latest_srs_version(db, project_id)
            if latest_version:
                # We can keep or update
                pass
        
        # Get the new response
        agent_messages = [m for m in outputs.get("messages", []) if m["sender"] == "agent"]
        agent_msg = agent_messages[-1]["text"] if agent_messages else "Let's refine the requirements. What should we adjust?"

    return {
        "agent_response": agent_msg,
        "memory": outputs.get("memory", RequirementMemory()),
        "srs": srs,
        "status": phase,
        "missing_info": outputs.get("missing_info", []),
        "validation_attempts": outputs.get("validation_attempts", 0)
    }

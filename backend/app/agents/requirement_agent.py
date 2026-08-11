import json
from typing import Dict, Any, List
from pydantic import ValidationError

from langgraph.graph import StateGraph, END
from ..database import sqlite_checkpointer

from langgraph.types import interrupt

from .state import AgentState
from ..schemas import RequirementMemory, SRSOutput
from ..services.llm_provider import get_llm
from ..prompts.requirement_prompts import (
    MEMORY_UPDATER_SYSTEM_PROMPT,
    CHAT_AGENT_SYSTEM_PROMPT,
    SRS_GENERATOR_SYSTEM_PROMPT,
)

# ----------------- NODES -----------------

def input_validation(state: AgentState) -> Dict[str, Any]:
    """Node: Reject empty or malformed messages before updating state."""
    messages = state.get("messages", [])
    if not messages:
        return {"phase": "ERROR", "missing_info": ["No messages found in state."]}
    
    last_msg = messages[-1]
    text = last_msg.get("text", "").strip()
    
    if not text:
        return {"phase": "ERROR", "missing_info": ["Empty message received."]}
        
    return {"phase": "CONVERSATION"}


def conversation_state_manager(state: AgentState) -> Dict[str, Any]:
    """Node: Tracks conversation status and updates the structured Requirement Memory."""
    if state.get("phase") == "ERROR":
        return {}

    messages = state.get("messages", [])
    llm = get_llm()
    
    # Format the chat history for context
    chat_history_str = ""
    for m in messages:
        sender = "User" if m["sender"] == "user" else "BA Agent"
        chat_history_str += f"{sender}: {m['text']}\n"
        
    # We call the LLM to return the updated RequirementMemory JSON
    # To guarantee structured JSON, we instruct it in the system prompt
    try:
        response = llm.invoke([
            {"role": "system", "content": MEMORY_UPDATER_SYSTEM_PROMPT},
            {"role": "user", "content": f"Conversation History:\n{chat_history_str}\n\nCurrent Memory Schema state:\n{state.get('memory')}"}
        ])
        
        # Parse output
        raw_content = response.content.strip()
        # strip markdown code blocks if any
        if raw_content.startswith("```json"):
            raw_content = raw_content[7:]
        if raw_content.endswith("```"):
            raw_content = raw_content[:-3]
        raw_content = raw_content.strip()
        
        memory_data = json.loads(raw_content)
        updated_memory = RequirementMemory(**memory_data)
        
        # Determine missing information from open questions list
        missing_info = updated_memory.open_questions if updated_memory.open_questions else []
        if not updated_memory.project_summary:
            missing_info.append("Project Summary is missing.")
        if not updated_memory.business_goals:
            missing_info.append("Business Goals are missing.")
            
        return {
            "memory": updated_memory,
            "missing_info": missing_info
        }
    except Exception as e:
        print(f"Error in conversation_state_manager: {e}")
        # Keep existing memory on error
        return {}


def prompt_generator_and_llm(state: AgentState) -> Dict[str, Any]:
    """Node: Generates prompts and gets next conversation reply OR generates SRS document."""
    if state.get("phase") == "ERROR":
        return {}

    messages = state.get("messages", [])
    memory = state.get("memory")
    last_msg = messages[-1]["text"].lower() if messages else ""
    
    # Determine if we should generate SRS:
    # 1. User explicitly requested it or asked to finish.
    # 2. Or, we have enough information and the agent is triggering it.
    trigger_srs = False
    if "generate srs" in last_msg or "compile srs" in last_msg or last_msg == "finish" or state.get("phase") == "GENERATING_SRS":
        trigger_srs = True
    
    llm = get_llm()
    
    if trigger_srs:
        # Generate the SRS JSON document
        try:
            memory_json = json.dumps(memory.dict() if memory else {}, indent=2)
            response = llm.invoke([
                {"role": "system", "content": SRS_GENERATOR_SYSTEM_PROMPT.format(memory_json=memory_json)},
                {"role": "user", "content": "Compile the complete SRS document now based on the memory."}
            ])
            
            raw_content = response.content.strip()
            if raw_content.startswith("```json"):
                raw_content = raw_content[7:]
            if raw_content.endswith("```"):
                raw_content = raw_content[:-3]
            raw_content = raw_content.strip()
            
            srs_data = json.loads(raw_content)
            # We don't save to state directly yet; we pass to validation
            return {
                "phase": "GENERATING_SRS",
                "temp_srs_data": srs_data
            }
        except Exception as e:
            print(f"Error compiling SRS: {e}")
            return {
                "phase": "GENERATING_SRS",
                "temp_srs_data": {"error": str(e)}
            }
    else:
        # Regular conversational reply
        memory_json = json.dumps(memory.dict() if memory else {}, indent=2)
        response = llm.invoke([
            {"role": "system", "content": CHAT_AGENT_SYSTEM_PROMPT.format(memory_json=memory_json)},
            {"role": "user", "content": "Please generate the next question or reply."}
        ])
        
        reply_text = response.content.strip()
        new_messages = list(messages)
        new_messages.append({"sender": "agent", "text": reply_text})
        
        return {
            "messages": new_messages,
            "phase": "CONVERSATION"
        }


def response_validator(state: AgentState) -> Dict[str, Any]:
    """Node: Validates LLM responses and SRS structures. Cap retries at 3."""
    phase = state.get("phase")
    attempts = state.get("validation_attempts", 0)
    
    if phase == "GENERATING_SRS":
        srs_data = state.get("temp_srs_data", {})
        try:
            # Validate JSON against SRSOutput Pydantic schema
            validated_srs = SRSOutput(**srs_data)
            
            # Calculate and log requirement completeness details
            sections = [
                "document_information", "revision_history", "approval_history",
                "executive_summary", "problem_statement", "business_objectives", "stakeholders",
                "user_personas", "actors", "scope", "out_of_scope", "business_requirements",
                "functional_requirements", "non_functional_requirements", "business_rules",
                "user_stories", "use_cases", "acceptance_criteria", "ui_requirements",
                "navigation_flow", "data_requirements", "security_requirements", "integration_requirements",
                "performance_requirements", "compliance_requirements", "constraints", "assumptions",
                "risks", "dependencies", "requirement_traceability_matrix"
            ]
            filled = sum(1 for k in sections if srs_data.get(k) and (not isinstance(srs_data[k], list) or len(srs_data[k]) > 0))
            score = int((filled / len(sections)) * 100)
            print(f"[Requirement Validator] Quality check passed. SRS completeness score: {score}%")
            
            return {
                "srs": validated_srs,
                "phase": "AWAITING_APPROVAL",
                "validation_attempts": 0  # reset
            }
        except (ValidationError, Exception) as e:
            print(f"Validation failure ({attempts + 1}/3): {e}")
            new_attempts = attempts + 1
            if new_attempts >= 3:
                return {
                    "phase": "ERROR",
                    "validation_attempts": new_attempts,
                    "missing_info": [f"SRS validation failed 3 times: {str(e)}"]
                }
            else:
                # Loop back to generate SRS again
                return {
                    "phase": "GENERATING_SRS",
                    "validation_attempts": new_attempts
                }
    
    # If conversational or anything else, validation is always pass
    return {"validation_attempts": 0}


def human_approval(state: AgentState) -> Dict[str, Any]:
    """Node: Interrupts the graph to await human review."""
    # Use LangGraph's interrupt() to halt execution
    feedback = interrupt({
        "message": "The SRS has been compiled and is awaiting your review.",
        "srs": state.get("srs").dict() if state.get("srs") else None
    })
    
    # Once resumed, the feedback will be saved to state
    return {"user_feedback": feedback}


def post_approval_handler(state: AgentState) -> Dict[str, Any]:
    """Node: Processes approval or rejection comments, updating the state accordingly."""
    feedback = state.get("user_feedback", {})
    status = feedback.get("status")
    comments = feedback.get("comments", "")
    
    if status == "APPROVED":
        return {
            "phase": "APPROVED",
            "user_feedback": None  # reset
        }
    else:
        # Rejected! Reset SRS, add reviewer feedback to conversation history, and resume gathering
        messages = list(state.get("messages", []))
        messages.append({
            "sender": "user",
            "text": f"Requirements Rejected. Reviewer comments: {comments}"
        })
        messages.append({
            "sender": "agent",
            "text": "I understand the feedback. Let's refine the requirements. What changes or additions would you like to make?"
        })
        
        return {
            "srs": None,
            "phase": "REJECTED",
            "messages": messages,
            "user_feedback": None  # reset
        }

# ----------------- EDGES & ROUTING -----------------

def route_after_validation(state: AgentState) -> str:
    phase = state.get("phase")
    if phase == "ERROR":
        return END
    elif phase == "AWAITING_APPROVAL":
        return "human_approval"
    elif phase == "GENERATING_SRS":
        # Loop back to generator if validation failed and we are retrying
        return "prompt_generator_and_llm"
    else:
        return END


def route_after_approval(state: AgentState) -> str:
    phase = state.get("phase")
    if phase == "APPROVED":
        return END
    else:
        # Rejected, route back to update memory and continue conversation
        return "conversation_state_manager"

# ----------------- GRAPH COMPILATION -----------------

workflow = StateGraph(AgentState)

# Add Nodes
workflow.add_node("input_validation", input_validation)
workflow.add_node("conversation_state_manager", conversation_state_manager)
workflow.add_node("prompt_generator_and_llm", prompt_generator_and_llm)
workflow.add_node("response_validator", response_validator)
workflow.add_node("human_approval", human_approval)
workflow.add_node("post_approval_handler", post_approval_handler)

# Set Entry Point
workflow.set_entry_point("input_validation")

# Define Connections
workflow.add_conditional_edges(
    "input_validation",
    lambda state: "conversation_state_manager" if state.get("phase") != "ERROR" else END
)
workflow.add_edge("conversation_state_manager", "prompt_generator_and_llm")
workflow.add_edge("prompt_generator_and_llm", "response_validator")

workflow.add_conditional_edges(
    "response_validator",
    route_after_validation,
    {
        "human_approval": "human_approval",
        "prompt_generator_and_llm": "prompt_generator_and_llm",
        END: END
    }
)

workflow.add_edge("human_approval", "post_approval_handler")

workflow.add_conditional_edges(
    "post_approval_handler",
    route_after_approval,
    {
        END: END,
        "conversation_state_manager": "conversation_state_manager"
    }
)

# Compile graph with shared SQLite checkpointer
compiled_graph = workflow.compile(checkpointer=sqlite_checkpointer)

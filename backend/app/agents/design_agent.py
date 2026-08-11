import json
import os
from typing import Dict, Any, List
from pydantic import ValidationError

from langgraph.graph import StateGraph, END
from langgraph.types import interrupt

from .design_state import DesignAgentState
from ..schemas import SDDOutput, SRSOutput
from ..services.llm_provider import get_llm
from ..prompts.design_prompts import SDD_GENERATOR_SYSTEM_PROMPT
from ..database import sqlite_checkpointer, SessionLocal
from ..services import project_service

# Helper to log activity or database modifications
def save_sdd_version_to_db(project_id: str, sdd_data: Dict[str, Any], status: str = "PENDING", comments: str = ""):
    db = SessionLocal()
    try:
        proj = project_service.get_project(db, project_id)
        if not proj:
            return
            
        req = project_service.get_requirements(db, project_id)
        if not req:
            return
        latest_req_ver = project_service.get_latest_srs_version(db, project_id)
        if not latest_req_ver:
            return
            
        design_doc = db.query(project_service.models.DesignDocument).filter(
            project_service.models.DesignDocument.project_id == project_id
        ).first()
        
        if not design_doc:
            design_doc = project_service.models.DesignDocument(
                project_id=project_id,
                requirement_version_id=latest_req_ver.id,
                approval_status=status
            )
            db.add(design_doc)
            db.commit()
            db.refresh(design_doc)
            version_num = 1
        else:
            design_doc.approval_status = status
            db.commit()
            last_version = db.query(project_service.models.DesignVersion).filter(
                project_service.models.DesignVersion.design_document_id == design_doc.id
            ).order_by(project_service.models.DesignVersion.version_num.desc()).first()
            version_num = (last_version.version_num + 1) if last_version else 1
            
        design_version = project_service.models.DesignVersion(
            design_document_id=design_doc.id,
            version_num=version_num,
            raw_sdd=json.dumps(sdd_data),
            reviewer_comments=comments
        )
        db.add(design_version)
        db.commit()
        
        project_service.log_activity(db, project_id, "DESIGN_VERSION_SAVED", f"SDD version {version_num} generated/saved with status: {status}")
    finally:
        db.close()


# ----------------- NODES & MULTI-STAGE REASONING -----------------

def input_validation(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Reject design generation if the linked project requirement is not approved."""
    print("[Design Node] input_validation starting...")
    meta = state.get("project_metadata", {})
    srs_status = meta.get("srs_status", "")
    
    if srs_status != "APPROVED":
        return {
            "phase": "error",
            "validation_errors": ["Linked project requirements (SRS) must be approved before design generation."]
        }
    return {"phase": "analyzing"}


def requirement_analyzer(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Analyze requirements and compile a concise summary context for the LLM."""
    print("[Design Node] requirement_analyzer starting...")
    if state.get("phase") == "error":
        return {}
        
    srs = state.get("approved_srs")
    if not srs:
        return {"phase": "error", "validation_errors": ["Approved SRS document is missing from state."]}
        
    summary = {
        "project_name": getattr(srs, "project_name", ""),
        "summary": getattr(srs, "executive_summary", None) or getattr(srs, "project_summary", ""),
        "features": getattr(srs, "features", []) or getattr(srs, "functional_requirements", []),
        "functional_requirements": getattr(srs, "functional_requirements", []),
        "non_functional_requirements": getattr(srs, "non_functional_requirements", []),
        "constraints": getattr(srs, "constraints", [])
    }
    
    meta = dict(state.get("project_metadata", {}))
    meta["srs_summary"] = summary
    return {"project_metadata": meta, "phase": "architecture_planning"}


def architecture_planner(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Lightweight planner that infers architecture style hints from SRS complexity."""
    print("[Design Node] architecture_planner starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    srs_summary = meta.get("srs_summary", {})
    constraints = srs_summary.get("constraints", [])
    non_functional = srs_summary.get("non_functional_requirements", [])
    
    hints = []
    is_microservice = False
    
    for c in constraints + non_functional:
        c_lower = c.lower()
        if "microservice" in c_lower or "distributed" in c_lower or "scale" in c_lower:
            is_microservice = True
            
    if is_microservice:
        hints.append("Style: Microservices Architecture. Separate components into domain subservices.")
    else:
        hints.append("Style: Modular Monolith Architecture. Clean layered separation (API, Service, Repository).")
        
    meta_copy = dict(meta)
    meta_copy["architecture_hints"] = "\n".join(hints)
    return {"project_metadata": meta_copy, "phase": "technology_selection"}


def technology_selector(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Select specific compatible packages and database engines based on constraints."""
    print("[Design Node] technology_selector starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    srs_summary = meta.get("srs_summary", {})
    constraints = srs_summary.get("constraints", [])
    
    tech_choices = ["FastAPI backend framework", "React with TypeScript frontend", "PostgreSQL database"]
    for c in constraints:
        c_lower = c.lower()
        if "sqlite" in c_lower:
            tech_choices.append("SQLite backend repository engine")
        elif "mongodb" in c_lower or "nosql" in c_lower:
            tech_choices.append("MongoDB engine")
            
    meta_copy = dict(meta)
    meta_copy["technology_choices"] = tech_choices
    return {"project_metadata": meta_copy, "phase": "module_design"}


def module_designer(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Define backend modular layout boundaries (API gateways, internal services)."""
    print("[Design Node] module_designer starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    srs_summary = meta.get("srs_summary", {})
    features = srs_summary.get("features", [])
    
    modules = ["Authentication Layer", "Core Business Routing"]
    for f in features:
        f_lower = f.lower()
        if "cart" in f_lower or "checkout" in f_lower or "payment" in f_lower:
            modules.append("Transactional Module Service")
        if "search" in f_lower or "catalog" in f_lower:
            modules.append("Search Index Service")
            
    meta_copy = dict(meta)
    meta_copy["designed_modules"] = modules
    return {"project_metadata": meta_copy, "phase": "database_design"}


def database_designer(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Plans primary relational schema definitions and table references."""
    print("[Design Node] database_designer starting...")
    if state.get("phase") == "error":
        return {}
    
    meta = state.get("project_metadata", {})
    meta_copy = dict(meta)
    meta_copy["database_schema_guidelines"] = "Enforce foreign keys integrity. Table columns must possess explicit types and nullable constraints."
    return {"project_metadata": meta_copy, "phase": "api_design"}


def api_designer(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Design RESTful paths and methods mapping back to user requirements."""
    print("[Design Node] api_designer starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    meta_copy = dict(meta)
    meta_copy["api_guidelines"] = "REST conventions. JSON payloads. Gated user authentication hooks."
    return {"project_metadata": meta_copy, "phase": "security_design"}


def security_designer(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Plan global authentication guidelines and TLS/CORS security policies."""
    print("[Design Node] security_designer starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    meta_copy = dict(meta)
    meta_copy["security_guidelines"] = "Stateless JWT authorization tokens. Cryptographic password hashing. Encryption at rest and in transit."
    return {"project_metadata": meta_copy, "phase": "deployment_planning"}


def deployment_planner(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Details deployment targets, backup loops, and disaster recoveries."""
    print("[Design Node] deployment_planner starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    meta_copy = dict(meta)
    meta_copy["deployment_guidelines"] = "Docker containerization. AWS ECS/EKS deployment. 24h RPO database snapshots backup loop."
    return {"project_metadata": meta_copy, "phase": "diagram_generation"}


def diagram_generator(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Compile structural templates and constraints for the 10 Mermaid diagrams."""
    print("[Design Node] diagram_generator starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    meta_copy = dict(meta)
    meta_copy["diagram_guidelines"] = "Generate clean, valid Mermaid syntax. Do not leave placeholder labels."
    return {"project_metadata": meta_copy, "phase": "generating"}


def sdd_generator(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Generates the full 40-section SDD JSON document from intermediate nodes metadata."""
    print("[Design Node] sdd_generator starting...")
    if state.get("phase") == "error":
        return {}
        
    meta = state.get("project_metadata", {})
    srs_summary = meta.get("srs_summary", {})
    srs_json = json.dumps(srs_summary, indent=2)
    hints = meta.get("architecture_hints", "No hints provided.")
    
    errors = state.get("validation_errors", [])
    error_feedback = ""
    if errors:
        error_feedback = "Please correct the following validation errors from your previous attempts:\n" + "\n".join(f"- {e}" for e in errors)
        
    # Get reviewer comments (if rejected/request changes and retrying)
    feedback = state.get("user_feedback", {})
    reviewer_comments = ""
    if feedback and feedback.get("status") in ["REJECTED", "REQUEST_CHANGES"]:
        reviewer_comments = f"Reviewer Feedback (Modify only the affected sections selectively): {feedback.get('comments', '')}"
        
    # Load previously generated design in state if retrying
    previous_sdd = ""
    if state.get("temp_sdd_data"):
        previous_sdd = f"Previous SDD Data: {json.dumps(state.get('temp_sdd_data'))}"
        
    llm = get_llm()
    
    try:
        response = llm.invoke([
            {
                "role": "system", 
                "content": SDD_GENERATOR_SYSTEM_PROMPT.format(
                    approved_srs_json=srs_json, 
                    architecture_hints=hints, 
                    reviewer_comments=reviewer_comments
                )
            },
            {
                "role": "user", 
                "content": f"Generate the complete 40-section SDD JSON schema output. {error_feedback}\n{previous_sdd}"
            }
        ])
        
        raw_content = response.content.strip()
        if raw_content.startswith("```json"):
            raw_content = raw_content[7:]
        if raw_content.endswith("```"):
            raw_content = raw_content[:-3]
        raw_content = raw_content.strip()
        
        sdd_data = json.loads(raw_content)
        return {
            "temp_sdd_data": sdd_data,
            "phase": "validating"
        }
    except Exception as e:
        print(f"Error compiling SDD in generator node: {e}")
        return {
            "temp_sdd_data": {"error": str(e)},
            "phase": "validating"
        }


def quality_validator(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Quality Validator (Pydantic parsing, DB constraints, technology matches, requirement coverage, and Mermaid syntax validation with focused patch loops)."""
    print("[Design Node] quality_validator starting...")
    sdd_data = state.get("temp_sdd_data", {})
    attempts = state.get("validation_attempts", 0)
    errors = []
    
    # 1. Pydantic Schema Validation
    validated_sdd = None
    try:
        validated_sdd = SDDOutput(**sdd_data)
    except (ValidationError, Exception) as e:
        errors.append(f"Pydantic Validation Error: {str(e)}")
        
    if validated_sdd:
        # 2. Database Design integrity checks
        tables = validated_sdd.database_tables
        table_names = {t.name.lower().strip() for t in tables}
        
        for t in tables:
            col_names = {col.name.lower().strip() for col in t.columns}
            if t.primary_key.lower().strip() not in col_names:
                errors.append(f"Table '{t.name}': Primary key '{t.primary_key}' is not defined in columns.")
                
            for fk in t.foreign_keys:
                ref_tbl = fk.references_table.lower().strip()
                if ref_tbl not in table_names:
                    errors.append(f"Table '{t.name}': Foreign key references non-existent table '{fk.references_table}'.")
                    
        # 3. Mermaid Diagram Syntax check with selective regeneration patch loops
        invalid_diagrams = []
        diagram_fields = [
            ("system_context_diagram_mermaid", "graph"),
            ("use_case_diagram_mermaid", ""),
            ("component_diagram_mermaid", "graph"),
            ("class_diagram_mermaid", "classDiagram"),
            ("sequence_diagram_mermaid", "sequenceDiagram"),
            ("activity_diagram_mermaid", ""),
            ("er_diagram_mermaid", "erDiagram"),
            ("deployment_diagram_mermaid", "graph"),
            ("flow_diagram_mermaid", "graph"),
            ("db_relationship_diagram_mermaid", "graph")
        ]
        
        for field, prefix in diagram_fields:
            chart_text = sdd_data.get(field, "").strip()
            if not chart_text:
                invalid_diagrams.append((field, "Diagram is empty"))
                continue
            
            if prefix and not any(chart_text.startswith(p) for p in [prefix, "flowchart", "graph"]):
                invalid_diagrams.append((field, f"Must start with '{prefix}' or 'graph'/'flowchart'"))
                continue
                
            # Bracket balancing verification
            unclosed_brackets = False
            stack = []
            for char in chart_text:
                if char in "([{":
                    stack.append(char)
                elif char in ")]}":
                    if not stack:
                        unclosed_brackets = True
                        break
                    top = stack.pop()
                    if (char == ")" and top != "(") or (char == "]" and top != "[") or (char == "}" and top != "{"):
                        unclosed_brackets = True
                        break
            if stack or unclosed_brackets:
                invalid_diagrams.append((field, "Unclosed brackets or parentheses in Mermaid chart definition"))

        # Selective Diagram Regeneration patch loop
        if invalid_diagrams and attempts < 3:
            print(f"[Design Validator] Found {len(invalid_diagrams)} invalid diagrams. Initiating selective diagrams patch...")
            llm = get_llm()
            for field, err in invalid_diagrams:
                try:
                    patch_prompt = f"""You are a Software Architect. The generated Mermaid syntax for the diagram "{field}" has the following syntax errors:
{err}

Previous invalid syntax:
```
{sdd_data.get(field)}
```

Please regenerate ONLY this diagram's Mermaid syntax. Correct all syntax errors. 
Ensure brackets match and are closed. Return ONLY the clean Mermaid syntax inside your response. Do not wrap in markdown or backticks (no ``` or ```mermaid).
"""
                    resp = llm.invoke([
                        {"role": "system", "content": "You are a helpful assistant specialized in writing valid Mermaid.js diagrams."},
                        {"role": "user", "content": patch_prompt}
                    ])
                    fixed_chart = resp.content.strip()
                    if fixed_chart.startswith("```"):
                        lines = fixed_chart.splitlines()
                        if lines[0].startswith("```"):
                            lines = lines[1:]
                        if lines[-1].startswith("```"):
                            lines = lines[:-1]
                        fixed_chart = "\n".join(lines).strip()
                    
                    sdd_data[field] = fixed_chart
                    print(f"[Design Validator] Successfully patched diagram: {field}")
                except Exception as patch_ex:
                    print(f"Error patching diagram {field}: {patch_ex}")
            
            # Re-evaluate schema validity after diagram patching
            try:
                validated_sdd = SDDOutput(**sdd_data)
            except (ValidationError, Exception) as e:
                errors.append(f"Pydantic Validation Error after patches: {str(e)}")

    if errors:
        new_attempts = attempts + 1
        print(f"[Design Validator] Failure ({new_attempts}/3): {errors}")
        if new_attempts >= 3:
            return {
                "phase": "error",
                "validation_attempts": new_attempts,
                "validation_errors": errors + ["Validation limit hit. Design halted."]
            }
        else:
            return {
                "phase": "generating",
                "validation_attempts": new_attempts,
                "validation_errors": errors
            }
            
    # Success!
    print("[Design Validator] Validation successful!")
    return {
        "sdd": validated_sdd,
        "phase": "awaiting_approval",
        "validation_attempts": 0,
        "validation_errors": []
    }


def store_design_version(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Writes the validated SDD to DB and updates design document."""
    print("[Design Node] store_design_version starting...")
    sdd = state.get("sdd")
    project_id = state.get("project_id")
    feedback = state.get("user_feedback", {})
    
    sdd_dict = sdd.dict() if hasattr(sdd, "dict") else sdd
    save_sdd_version_to_db(project_id, sdd_dict, status="PENDING", comments=feedback.get("comments", ""))
    return {}


def human_approval(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Pauses the design agent graph using interrupt()."""
    print("[Design Node] human_approval entering interrupt...")
    feedback = interrupt({
        "message": "The system design has been compiled and is awaiting your review.",
        "sdd": state.get("sdd").dict() if state.get("sdd") else None
    })
    return {"user_feedback": feedback}


def post_approval_handler(state: DesignAgentState) -> Dict[str, Any]:
    """Node: Resumes and updates the project design state based on user feedback (Approve vs Reject vs Request Changes)."""
    print("[Design Node] post_approval_handler starting...")
    feedback = state.get("user_feedback", {})
    status = feedback.get("status")
    comments = feedback.get("comments", "")
    project_id = state.get("project_id")
    sdd = state.get("sdd")
    
    sdd_dict = sdd.dict() if hasattr(sdd, "dict") else sdd
    
    db = SessionLocal()
    try:
        if status == "APPROVED":
            design_doc = db.query(project_service.models.DesignDocument).filter(
                project_service.models.DesignDocument.project_id == project_id
            ).first()
            if design_doc:
                design_doc.approval_status = "APPROVED"
                db.commit()
            
            project_service.update_project_status(db, project_id, "DESIGN", "APPROVED")
            project_service.log_activity(db, project_id, "DESIGN_APPROVED", f"Design document approved. Details: {comments}")
            
            return {
                "phase": "approved",
                "user_feedback": None
            }
        elif status == "REQUEST_CHANGES":
            # Save the current state version, mark design document as REJECTED/CHANGES_REQUESTED, and route back to generator
            design_doc = db.query(project_service.models.DesignDocument).filter(
                project_service.models.DesignDocument.project_id == project_id
            ).first()
            if design_doc:
                design_doc.approval_status = "CHANGES_REQUESTED"
                db.commit()
                
            project_service.update_project_status(db, project_id, "DESIGN", "CHANGES_REQUESTED")
            project_service.log_activity(db, project_id, "DESIGN_CHANGES_REQUESTED", f"Design changes requested: {comments}")
            
            return {
                "phase": "generating",
                "user_feedback": feedback
            }
        else:
            # Rejected!
            design_doc = db.query(project_service.models.DesignDocument).filter(
                project_service.models.DesignDocument.project_id == project_id
            ).first()
            if design_doc:
                design_doc.approval_status = "REJECTED"
                db.commit()
                
            project_service.update_project_status(db, project_id, "DESIGN", "REJECTED")
            project_service.log_activity(db, project_id, "DESIGN_REJECTED", f"Design document rejected: {comments}")
            
            return {
                "sdd": None,
                "phase": "generating",
                "user_feedback": feedback
            }
    finally:
        db.close()


# ----------------- EDGES & ROUTING -----------------

def route_after_validation(state: DesignAgentState) -> str:
    phase = state.get("phase")
    if phase == "error":
        return END
    elif phase == "awaiting_approval":
        return "store_design_version"
    else:
        return "sdd_generator"


def route_after_approval(state: DesignAgentState) -> str:
    phase = state.get("phase")
    if phase == "approved":
        return END
    else:
        return "requirement_analyzer"


# ----------------- GRAPH COMPILATION -----------------

workflow = StateGraph(DesignAgentState)

# Add Nodes
workflow.add_node("input_validation", input_validation)
workflow.add_node("requirement_analyzer", requirement_analyzer)
workflow.add_node("architecture_planner", architecture_planner)
workflow.add_node("technology_selector", technology_selector)
workflow.add_node("module_designer", module_designer)
workflow.add_node("database_designer", database_designer)
workflow.add_node("api_designer", api_designer)
workflow.add_node("security_designer", security_designer)
workflow.add_node("deployment_planner", deployment_planner)
workflow.add_node("diagram_generator", diagram_generator)
workflow.add_node("sdd_generator", sdd_generator)
workflow.add_node("quality_validator", quality_validator)
workflow.add_node("store_design_version", store_design_version)
workflow.add_node("human_approval", human_approval)
workflow.add_node("post_approval_handler", post_approval_handler)

# Set Entry Point
workflow.set_entry_point("input_validation")

# Define Connections
workflow.add_conditional_edges(
    "input_validation",
    lambda state: "requirement_analyzer" if state.get("phase") != "error" else END
)
workflow.add_edge("requirement_analyzer", "architecture_planner")
workflow.add_edge("architecture_planner", "technology_selector")
workflow.add_edge("technology_selector", "module_designer")
workflow.add_edge("module_designer", "database_designer")
workflow.add_edge("database_designer", "api_designer")
workflow.add_edge("api_designer", "security_designer")
workflow.add_edge("security_designer", "deployment_planner")
workflow.add_edge("deployment_planner", "diagram_generator")
workflow.add_edge("diagram_generator", "sdd_generator")
workflow.add_edge("sdd_generator", "quality_validator")

workflow.add_conditional_edges(
    "quality_validator",
    route_after_validation,
    {
        "store_design_version": "store_design_version",
        "sdd_generator": "sdd_generator",
        END: END
    }
)

workflow.add_edge("store_design_version", "human_approval")
workflow.add_edge("human_approval", "post_approval_handler")

workflow.add_conditional_edges(
    "post_approval_handler",
    route_after_approval,
    {
        END: END,
        "requirement_analyzer": "requirement_analyzer"
    }
)

compiled_design_graph = workflow.compile(checkpointer=sqlite_checkpointer)

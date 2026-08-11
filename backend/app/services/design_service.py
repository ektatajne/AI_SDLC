import json
from sqlalchemy.orm import Session
from typing import Dict, Any, Optional

from ..agents.design_agent import compiled_design_graph, save_sdd_version_to_db
from ..schemas import SDDOutput, SRSOutput
from . import project_service

def get_design_config(project_id: str) -> Dict[str, Any]:
    # Namespaced thread ID as requested: "design:{project_id}"
    return {"configurable": {"thread_id": f"design:{project_id}"}}

def get_design_state_details(project_id: str, db: Session) -> Dict[str, Any]:
    config = get_design_config(project_id)
    state = compiled_design_graph.get_state(config)
    
    if not state.values:
        # Load from DB if checkpointer state is empty (e.g. initial start)
        latest_req_ver = project_service.get_latest_srs_version(db, project_id)
        approved_srs = None
        srs_status = "PENDING"
        
        if latest_req_ver:
            approved_srs = SRSOutput.parse_safely(json.loads(latest_req_ver.raw_srs))
            req = project_service.get_requirements(db, project_id)
            if req:
                srs_status = req.approval_status
                
        return {
            "approved_srs": approved_srs,
            "project_metadata": {"srs_status": srs_status},
            "sdd": None,
            "validation_attempts": 0,
            "validation_errors": [],
            "phase": "generating"
        }
        
    return {
        "approved_srs": state.values.get("approved_srs"),
        "project_metadata": state.values.get("project_metadata", {}),
        "sdd": state.values.get("sdd"),
        "validation_attempts": state.values.get("validation_attempts", 0),
        "validation_errors": state.values.get("validation_errors", []),
        "phase": state.values.get("phase", "generating")
    }

def start_design_generation(db: Session, project_id: str) -> Dict[str, Any]:
    config = get_design_config(project_id)
    
    # 1. Fetch requirements status from DB
    req = project_service.get_requirements(db, project_id)
    latest_req_ver = project_service.get_latest_srs_version(db, project_id)
    
    if not req or req.approval_status != "APPROVED" or not latest_req_ver:
        raise ValueError("Linked project requirements (SRS) must be approved before design generation.")
        
    # 2. Parse SRS output
    approved_srs = SRSOutput.parse_safely(json.loads(latest_req_ver.raw_srs))
    
    # Log start
    project_service.log_activity(db, project_id, "DESIGN_STARTED", "Generating architecture design...")
    project_service.update_project_status(db, project_id, "DESIGN", "IN_PROGRESS")
    
    # 3. Invoke graph
    inputs = {
        "project_id": project_id,
        "approved_srs": approved_srs,
        "project_metadata": {"srs_status": req.approval_status},
        "validation_attempts": 0,
        "validation_errors": [],
        "phase": "generating"
    }
    
    outputs = compiled_design_graph.invoke(inputs, config)
    
    # Fetch final state status
    phase = outputs.get("phase", "generating")
    sdd = outputs.get("sdd")
    errors = outputs.get("validation_errors", [])
    
    if phase == "awaiting_approval":
        # Save validated version to DB (done in node, but we enforce status updates here)
        project_service.update_project_status(db, project_id, "DESIGN", "AWAITING_APPROVAL")
        
    return {
        "status": phase,
        "sdd": sdd,
        "validation_attempts": outputs.get("validation_attempts", 0),
        "validation_errors": errors
    }

def resume_design_approval(db: Session, project_id: str, status: str, comments: Optional[str] = None, reviewer_name: Optional[str] = "Human Administrator") -> Dict[str, Any]:
    config = get_design_config(project_id)
    
    feedback = {"status": status, "comments": comments or ""}
    
    # 1. Log review in DB
    review_schema = project_service.schemas.HumanReviewSubmit(
        status=status,
        comments=comments,
        reviewer_name=reviewer_name
    )
    project_service.submit_human_review(db, project_id, "DESIGN", review_schema)
    
    # 2. Update graph state at the human_approval node
    compiled_design_graph.update_state(config, {"user_feedback": feedback}, as_node="human_approval")
    
    # 3. Resume the graph (passing None continues after interrupt)
    outputs = compiled_design_graph.invoke(None, config)
    
    # 4. Fetch final state details
    phase = outputs.get("phase", "generating")
    sdd = outputs.get("sdd")
    
    if status == "APPROVED":
        # Save finalized version to DB
        if sdd:
            sdd_dict = sdd.dict() if hasattr(sdd, "dict") else sdd
            save_sdd_version_to_db(project_id, sdd_dict, status="APPROVED", comments=comments)
        project_service.update_project_status(db, project_id, "DESIGN", "APPROVED")

        # 1. Update Project current phase to DEVELOPMENT and status to IN_PROGRESS
        project = project_service.get_project(db, project_id)
        if project:
            project.current_phase = "DEVELOPMENT"
            project.status = "IN_PROGRESS"
            db.commit()
            
        # 2. Log Transition Activity
        project_service.log_activity(db, project_id, "PHASE_TRANSITION", "Project transitioned automatically from DESIGN to DEVELOPMENT phase.")
        
        # 3. Trigger Development generation automatically
        from . import development_service
        try:
            development_service.start_development_generation(db, project_id)
        except Exception as ex:
            print(f"Error auto-starting development generation: {str(ex)}")
    else:
        # Rejected
        project_service.update_project_status(db, project_id, "DESIGN", "REJECTED")
        if sdd:
            sdd_dict = sdd.dict() if hasattr(sdd, "dict") else sdd
            save_sdd_version_to_db(project_id, sdd_dict, status="REJECTED", comments=comments)
            
    return {
        "status": phase,
        "sdd": sdd,
        "validation_attempts": outputs.get("validation_attempts", 0),
        "validation_errors": outputs.get("validation_errors", [])
    }

def get_latest_design_version(db: Session, project_id: str):
    design_doc = db.query(project_service.models.DesignDocument).filter(
        project_service.models.DesignDocument.project_id == project_id
    ).first()
    if not design_doc:
        return None, None
        
    latest_ver = db.query(project_service.models.DesignVersion).filter(
        project_service.models.DesignVersion.design_document_id == design_doc.id
    ).order_by(project_service.models.DesignVersion.version_num.desc()).first()
    
    return design_doc, latest_ver

def get_design_history(db: Session, project_id: str):
    design_doc = db.query(project_service.models.DesignDocument).filter(
        project_service.models.DesignDocument.project_id == project_id
    ).first()
    if not design_doc:
        return []
        
    versions = db.query(project_service.models.DesignVersion).filter(
        project_service.models.DesignVersion.design_document_id == design_doc.id
    ).order_by(project_service.models.DesignVersion.version_num.desc()).all()
    
    result = []
    for v in versions:
        result.append({
            "version_num": v.version_num,
            "sdd": json.loads(v.raw_sdd),
            "reviewer_comments": v.reviewer_comments,
            "created_at": v.created_at
        })
    return result

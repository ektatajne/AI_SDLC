import json
from typing import Dict, Any
from sqlalchemy.orm import Session
from .. import models, schemas

def create_project(db: Session, project_in: schemas.ProjectCreate) -> models.Project:
    project = models.Project(
        name=project_in.name,
        description=project_in.description,
        current_phase="REQUIREMENT",
        status="IN_PROGRESS"
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    
    # Log creation
    log_activity(db, project.id, "PROJECT_CREATED", f"Project '{project.name}' initialized.")
    return project

def get_project(db: Session, project_id: str) -> models.Project:
    return db.query(models.Project).filter(models.Project.id == project_id).first()

def list_projects(db: Session):
    return db.query(models.Project).order_by(models.Project.created_at.desc()).all()

def update_project_status(db: Session, project_id: str, phase: str, status: str) -> models.Project:
    project = get_project(db, project_id)
    if project:
        project.current_phase = phase
        project.status = status
        db.commit()
        db.refresh(project)
    return project

def get_requirements(db: Session, project_id: str) -> models.Requirement:
    return db.query(models.Requirement).filter(models.Requirement.project_id == project_id).first()

def create_or_update_requirement_srs(db: Session, project_id: str, srs_data: Dict[str, Any], status: str = "PENDING", comments: str = "") -> models.Requirement:
    # Check if a requirement already exists for this project
    req = get_requirements(db, project_id)
    if not req:
        req = models.Requirement(project_id=project_id, approval_status=status)
        db.add(req)
        db.commit()
        db.refresh(req)
        version_num = 1
    else:
        req.approval_status = status
        db.commit()
        # Find next version number
        last_version = db.query(models.RequirementVersion).filter(models.RequirementVersion.requirement_id == req.id).order_by(models.RequirementVersion.version_num.desc()).first()
        version_num = (last_version.version_num + 1) if last_version else 1
        
    # Append version
    req_version = models.RequirementVersion(
        requirement_id=req.id,
        version_num=version_num,
        raw_srs=json.dumps(srs_data),
        reviewer_comments=comments
    )
    db.add(req_version)
    db.commit()
    
    log_activity(db, project_id, "SRS_VERSION_SAVED", f"SRS version {version_num} generated/saved with status: {status}")
    return req

def get_latest_srs_version(db: Session, project_id: str) -> models.RequirementVersion:
    req = get_requirements(db, project_id)
    if not req:
        return None
    return db.query(models.RequirementVersion).filter(models.RequirementVersion.requirement_id == req.id).order_by(models.RequirementVersion.version_num.desc()).first()

def submit_human_review(db: Session, project_id: str, phase: str, review_in: schemas.HumanReviewSubmit) -> models.HumanReview:
    review = models.HumanReview(
        project_id=project_id,
        phase=phase,
        status=review_in.status,
        comments=review_in.comments,
        reviewer_name=review_in.reviewer_name
    )
    db.add(review)
    db.commit()
    db.refresh(review)
    
    # Update project status accordingly
    proj_status = "APPROVED" if review_in.status == "APPROVED" else "REJECTED"
    update_project_status(db, project_id, phase, proj_status)
    
    # Update requirement status if it is the Requirement phase
    if phase == "REQUIREMENT":
        req = get_requirements(db, project_id)
        if req:
            req.approval_status = review_in.status
            db.commit()
            
    log_activity(db, project_id, f"HUMAN_REVIEW_{review_in.status}", f"Reviewer {review_in.reviewer_name} marked phase {phase} as {review_in.status}. Comments: {review_in.comments or 'None'}")
    return review

def log_activity(db: Session, project_id: str, action: str, details: str = None) -> models.ActivityLog:
    log = models.ActivityLog(project_id=project_id, action=action, details=details)
    db.add(log)
    db.commit()
    db.refresh(log)
    return log

def get_activity_logs(db: Session, project_id: str):
    return db.query(models.ActivityLog).filter(models.ActivityLog.project_id == project_id).order_by(models.ActivityLog.timestamp.desc()).all()

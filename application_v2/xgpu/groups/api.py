"""Groups: membership and sharing of 3D models, AI models, servers, renders and jobs (moved from main.py)."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.policy import check_group_permissions, check_object_permissions, check_object_remove_permissions
from xgpu.catalog.models import AiModel, ThreeDModel, ThreeDRender
from xgpu.compute.models import Server
from xgpu.db import get_db
from xgpu.groups.models import (
    Group,
    GroupAiModel,
    GroupJob,
    GroupMember,
    GroupRender,
    GroupServer,
    GroupThreeDModel,
)
from xgpu.groups.schemas import (
    GroupCreateSchema,
    GroupListResponseSchema,
    GroupMemberAddSchema,
    GroupMemberUpdateSchema,
    GroupResponseSchema,
    GroupUpdateSchema,
)
from xgpu.identity.models import User, UserRole
from xgpu.jobs.models import Job

router = APIRouter(tags=["groups"])


@router.post("/groups", response_model=GroupResponseSchema)
def create_group(
    group_data: GroupCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź czy nazwa grupy jest unikalna
    existing_group = db.query(Group).filter(Group.name == group_data.name).first()
    if existing_group:
        raise HTTPException(
            status_code=400,
            detail="Group with this name already exists"
        )
    
    # Utwórz nową grupę
    group = Group(
        name=group_data.name,
        description=group_data.description,
        admin_id=current_user.id,
        moderator_write_allowed=group_data.moderator_write_allowed,
        user_write_allowed=group_data.user_write_allowed,
        moderator_remove_allowed=group_data.moderator_remove_allowed,
        user_remove_allowed=group_data.user_remove_allowed,
        user_read_allowed=group_data.user_read_allowed,
        moderator_read_allowed=group_data.moderator_read_allowed
    )
    
    db.add(group)
    db.commit()
    db.refresh(group)
    
    return group

@router.get("/groups", response_model=GroupListResponseSchema)
def get_groups(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Przygotuj zapytanie bazowe
    query = db.query(Group)
    
    # Jeśli użytkownik nie jest adminem, pokazuj tylko grupy gdzie jest członkiem lub adminem
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # outer join: a freshly created group has no members yet but must be visible to its admin
        query = query.outerjoin(GroupMember, GroupMember.group_id == Group.id).filter(
            or_(
                Group.admin_id == current_user.id,
                GroupMember.user_id == current_user.id
            )
        ).distinct()
    
    # Oblicz całkowitą liczbę grup
    total_count = query.count()
    
    # Pobierz grupy z paginacją
    groups = query.order_by(Group.id).offset((page - 1) * limit).limit(limit).all()
    
    return {
        "page": page,
        "limit": limit,
        "total_count": total_count,
        "items": groups
    }

@router.get("/groups/{group_id}", response_model=GroupResponseSchema)
def get_group(
    group_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź uprawnienia
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(
            status_code=403,
            detail="Not enough permissions"
        )
    
    return group

@router.put("/groups/{group_id}", response_model=GroupResponseSchema)
def update_group(
    group_id: int,
    group_data: GroupUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can update group"
        )
    
    # Aktualizuj dane grupy
    if group_data.name is not None:
        # Sprawdź czy nowa nazwa jest unikalna
        existing_group = db.query(Group).filter(
            Group.name == group_data.name,
            Group.id != group_id
        ).first()
        if existing_group:
            raise HTTPException(
                status_code=400,
                detail="Group with this name already exists"
            )
        group.name = group_data.name
    
    if group_data.description is not None:
        group.description = group_data.description
    
    if group_data.moderator_write_allowed is not None:
        group.moderator_write_allowed = group_data.moderator_write_allowed
    
    if group_data.user_write_allowed is not None:
        group.user_write_allowed = group_data.user_write_allowed
    
    if group_data.moderator_remove_allowed is not None:
        group.moderator_remove_allowed = group_data.moderator_remove_allowed
    
    if group_data.user_remove_allowed is not None:
        group.user_remove_allowed = group_data.user_remove_allowed
    
    if group_data.user_read_allowed is not None:
        group.user_read_allowed = group_data.user_read_allowed
    
    if group_data.moderator_read_allowed is not None:
        group.moderator_read_allowed = group_data.moderator_read_allowed
    
    db.commit()
    db.refresh(group)
    
    return group

@router.delete("/groups/{group_id}")
def delete_group(
    group_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can delete group"
        )
    
    # Usuń grupę
    db.delete(group)
    db.commit()
    
    return {"message": "Group deleted successfully"}

@router.post("/groups/{group_id}/members", response_model=GroupResponseSchema)
def add_group_member(
    group_id: int,
    member_data: GroupMemberAddSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can add members"
        )
    
    # Sprawdź czy użytkownik już jest członkiem grupy
    existing_member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == member_data.user_id
    ).first()
    if existing_member:
        raise HTTPException(
            status_code=400,
            detail="User is already a member of this group"
        )
    
    # Sprawdź czy użytkownik istnieje
    user = db.query(User).filter(User.id == member_data.user_id).first()
    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )
    
    # Dodaj członka do grupy
    member = GroupMember(
        group_id=group_id,
        user_id=member_data.user_id,
        role=member_data.role
    )
    
    db.add(member)
    db.commit()
    db.refresh(group)
    
    return group

@router.put("/groups/{group_id}/members/{user_id}", response_model=GroupResponseSchema)
def update_group_member(
    group_id: int,
    user_id: int,
    member_data: GroupMemberUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can update member roles"
        )
    
    # Pobierz członka grupy
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    if not member:
        raise HTTPException(
            status_code=404,
            detail="Member not found in this group"
        )
    
    # Aktualizuj rolę członka
    if member_data.role is not None:
        member.role = member_data.role
    
    db.commit()
    db.refresh(group)
    
    return group



@router.delete("/groups/{group_id}/members/{user_id}", response_model=GroupResponseSchema)
def remove_group_member(
    group_id: int,
    user_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    
    # Sprawdź uprawnienia
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        if group.admin_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz członka grupy
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    
    if not member:
        raise HTTPException(status_code=404, detail="Group member not found")
    
    # Usuń członka grupy
    db.delete(member)
    db.commit()
    db.refresh(group)
    
    return group

# Endpointy do zarządzania obiektami w grupach
@router.post("/groups/{group_id}/3d-models/{model_id}")
def add_3d_model_to_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy model już jest w grupie
    if db.query(GroupThreeDModel).filter(
        GroupThreeDModel.group_id == group_id,
        GroupThreeDModel.model_id == model_id
    ).first():
        raise HTTPException(status_code=400, detail="Model is already in this group")
    
    # Dodaj model do grupy
    group_model = GroupThreeDModel(
        group_id=group_id,
        model_id=model_id
    )
    
    db.add(group_model)
    db.commit()
    
    return {"message": "Model added to group successfully"}

@router.delete("/groups/{group_id}/3d-models/{model_id}")
def remove_3d_model_from_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie modelu z grupą
    group_model = db.query(GroupThreeDModel).filter(
        GroupThreeDModel.group_id == group_id,
        GroupThreeDModel.model_id == model_id
    ).first()
    
    if not group_model:
        raise HTTPException(status_code=404, detail="Model is not in this group")
    
    # Usuń powiązanie
    db.delete(group_model)
    db.commit()
    
    return {"message": "Model removed from group successfully"}

@router.post("/groups/{group_id}/ai-models/{model_id}")
def add_ai_model_to_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy model już jest w grupie
    if db.query(GroupAiModel).filter(
        GroupAiModel.group_id == group_id,
        GroupAiModel.model_id == model_id
    ).first():
        raise HTTPException(status_code=400, detail="Model is already in this group")
    
    # Dodaj model do grupy
    group_model = GroupAiModel(
        group_id=group_id,
        model_id=model_id
    )
    
    db.add(group_model)
    db.commit()
    
    return {"message": "Model added to group successfully"}

@router.delete("/groups/{group_id}/ai-models/{model_id}")
def remove_ai_model_from_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie modelu z grupą
    group_model = db.query(GroupAiModel).filter(
        GroupAiModel.group_id == group_id,
        GroupAiModel.model_id == model_id
    ).first()
    
    if not group_model:
        raise HTTPException(status_code=404, detail="Model is not in this group")
    
    # Usuń powiązanie
    db.delete(group_model)
    db.commit()
    
    return {"message": "Model removed from group successfully"}

@router.post("/groups/{group_id}/servers/{server_id}")
def add_server_to_group(
    group_id: int,
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do serwera
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    if not check_object_permissions(db, group_id, current_user.id, server.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy serwer już jest w grupie
    if db.query(GroupServer).filter(
        GroupServer.group_id == group_id,
        GroupServer.server_id == server_id
    ).first():
        raise HTTPException(status_code=400, detail="Server is already in this group")
    
    # Dodaj serwer do grupy
    group_server = GroupServer(
        group_id=group_id,
        server_id=server_id
    )
    
    db.add(group_server)
    db.commit()
    
    return {"message": "Server added to group successfully"}

@router.delete("/groups/{group_id}/servers/{server_id}")
def remove_server_from_group(
    group_id: int,
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do serwera
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    if not check_object_permissions(db, group_id, current_user.id, server.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie serwera z grupą
    group_server = db.query(GroupServer).filter(
        GroupServer.group_id == group_id,
        GroupServer.server_id == server_id
    ).first()
    
    if not group_server:
        raise HTTPException(status_code=404, detail="Server is not in this group")
    
    # Usuń powiązanie
    db.delete(group_server)
    db.commit()
    
    return {"message": "Server removed from group successfully"}

@router.post("/groups/{group_id}/renders/{render_id}")
def add_render_to_group(
    group_id: int,
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do renderu
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")
    
    if not check_object_permissions(db, group_id, current_user.id, render.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy render już jest w grupie
    if db.query(GroupRender).filter(
        GroupRender.group_id == group_id,
        GroupRender.render_id == render_id
    ).first():
        raise HTTPException(status_code=400, detail="Render is already in this group")
    
    # Dodaj render do grupy
    group_render = GroupRender(
        group_id=group_id,
        render_id=render_id
    )
    
    db.add(group_render)
    db.commit()
    
    return {"message": "Render added to group successfully"}

@router.delete("/groups/{group_id}/renders/{render_id}")
def remove_render_from_group(
    group_id: int,
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do renderu
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")
    
    if not check_object_permissions(db, group_id, current_user.id, render.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie renderu z grupą
    group_render = db.query(GroupRender).filter(
        GroupRender.group_id == group_id,
        GroupRender.render_id == render_id
    ).first()
    
    if not group_render:
        raise HTTPException(status_code=404, detail="Render is not in this group")
    
    # Usuń powiązanie
    db.delete(group_render)
    db.commit()
    
    return {"message": "Render removed from group successfully"}


# Jobs replace the former MongoDB tasks (GroupTask -> GroupJob).
@router.post("/groups/{group_id}/jobs/{job_id}")
def add_job_to_group(
    group_id: int,
    job_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not check_object_permissions(db, group_id, current_user.id, job.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    if db.query(GroupJob).filter(GroupJob.group_id == group_id, GroupJob.job_id == job_id).first():
        raise HTTPException(status_code=400, detail="Job is already in this group")
    db.add(GroupJob(group_id=group_id, job_id=job_id))
    db.commit()
    return {"message": "Job added to group successfully"}


@router.delete("/groups/{group_id}/jobs/{job_id}")
def remove_job_from_group(
    group_id: int,
    job_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not check_object_permissions(db, group_id, current_user.id, job.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    group_job = db.query(GroupJob).filter(GroupJob.group_id == group_id, GroupJob.job_id == job_id).first()
    if not group_job:
        raise HTTPException(status_code=404, detail="Job is not in this group")
    db.delete(group_job)
    db.commit()
    return {"message": "Job removed from group successfully"}

"""3D models, 3D renders and AI models endpoints (logic moved 1:1 from main.py).

TODO (security, carried over): MinIO responses hand out the MinIO *admin* keys
(get_settings().minio_admin_*); replace with presigned URLs / per-user keys.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user, get_current_server
from xgpu.authz.policy import check_group_read_permissions, check_object_remove_permissions
from xgpu.catalog.models import AiModel, StorageType, ThreeDModel, ThreeDRender
from xgpu.catalog.schemas import (
    AiModelCreateSchema,
    AiModelListResponseSchema,
    AiModelResponseSchema,
    AiModelUpdateSchema,
    ThreeDModelCreateSchema,
    ThreeDModelListResponseSchema,
    ThreeDModelResponseSchema,
    ThreeDModelUpdateSchema,
    ThreeDRenderCreateSchema,
    ThreeDRenderListResponseSchema,
    ThreeDRenderResponseSchema,
    ThreeDRenderUpdateSchema,
)
from xgpu.compute.models import Server
from xgpu.config import get_settings
from xgpu.db import get_db
from xgpu.groups.models import GroupAiModel, GroupMember, GroupRender, GroupThreeDModel
from xgpu.identity.models import User, UserRole

router = APIRouter(tags=["catalog"])


@router.get("/3d/models", response_model=ThreeDModelListResponseSchema)
def get_models(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia użytkownika
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # Dla adminów - wszystkie modele
        query = db.query(ThreeDModel)
    else:
        # Dla zwykłych użytkowników - tylko ich własne modele
        query = db.query(ThreeDModel).filter(ThreeDModel.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do modeli z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID modeli z grup
            group_model_ids = db.query(GroupThreeDModel.model_id).join(
                GroupMember, GroupMember.group_id == GroupThreeDModel.group_id
            ).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_model_ids = [model_id[0] for model_id in group_model_ids]
            
            # Dodaj modele z grup do zapytania
            if group_model_ids:
                query = query.union(
                    db.query(ThreeDModel).filter(ThreeDModel.id.in_(group_model_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz modele z paginacją
    total_count = query.count()
    models = query.offset(offset).limit(limit).all()
    
    return ThreeDModelListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=models
    )

@router.get("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def get_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif model.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do modelu przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_model = db.query(GroupThreeDModel).filter(
                GroupThreeDModel.model_id == model_id
            ).join(GroupMember, GroupMember.group_id == GroupThreeDModel.group_id).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_model is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Dodaj klucze dostępu do odpowiedzi
    response = ThreeDModelResponseSchema.from_orm(model)
    if model.storage_type == StorageType.AWS:
        response.access_key = current_user.aws_access_key
        response.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response.access_key = get_settings().minio_admin_access_key
        response.secret_key = get_settings().minio_admin_secret_key
        
    return response

@router.post("/3d/models", response_model=ThreeDModelResponseSchema)
def create_model(
    model_data: ThreeDModelCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Utwórz ścieżkę do pliku
    file_name = f"1.0.{model_data.extension}"
    model_path = f"{current_user.id}/3d_models/{model_data.name}/{file_name}"
    
    # Utwórz nowy model
    new_model = ThreeDModel(
        user_id=current_user.id,
        name=model_data.name,
        extension=model_data.extension,
        size=model_data.size,
        storage_type=model_data.storage_type,
        path=model_path,
        version="1.0"
    )
    
    db.add(new_model)
    db.commit()
    db.refresh(new_model)
    
    # Przygotuj odpowiedź z kluczami dostępu
    response_model = ThreeDModelResponseSchema.from_orm(new_model)
    if model_data.storage_type == StorageType.AWS:
        response_model.access_key = current_user.aws_access_key
        response_model.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response_model.access_key = get_settings().minio_admin_access_key
        response_model.secret_key = get_settings().minio_admin_secret_key
    
    return response_model

@router.put("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def update_model(
    model_id: int,
    model_data: ThreeDModelUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz istniejący model
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    else:
        model = db.query(ThreeDModel).filter(
            ThreeDModel.id == model_id,
            ThreeDModel.user_id == current_user.id
        ).first()
    
    if not model:
        raise HTTPException(status_code=404, detail="Model not found or access denied")
    
    if model_data.is_upgrade_file:
        # Tworzenie nowego modelu jako nowej wersji
        new_model = ThreeDModel(
            user_id=model.user_id,
            name=model_data.name or model.name,
            extension=model_data.extension or model.extension,
            size=model.size,
            storage_type=model.storage_type,
            version=model_data.version or str(float(model.version) + 0.1),
            path=f"{model.user_id}/3d_models/{model_data.name or model.name}/{model_data.version or str(float(model.version) + 0.1)}.{model_data.extension or model.extension}"
        )
        
        db.add(new_model)
        db.commit()
        db.refresh(new_model)
        
        # Przygotuj odpowiedź z kluczami dostępu
        response_model = ThreeDModelResponseSchema.from_orm(new_model)
    else:
        # Aktualizacja istniejącego modelu
        if model_data.name:
            model.name = model_data.name
            # Aktualizacja ścieżki
            model.path = f"{model.user_id}/3d_models/{model.name}/{model.version}.{model.extension}"
        
        if model_data.version:
            model.version = model_data.version
            # Aktualizacja ścieżki
            model.path = f"{model.user_id}/3d_models/{model.name}/{model.version}.{model.extension}"
        
        if model_data.extension:
            model.extension = model_data.extension
            # Aktualizacja ścieżki
            model.path = f"{model.user_id}/3d_models/{model.name}/{model.version}.{model.extension}"
        
        db.commit()
        db.refresh(model)
        response_model = ThreeDModelResponseSchema.from_orm(model)
    
    # Dodaj odpowiednie klucze dostępu
    if model.storage_type == StorageType.AWS:
        response_model.access_key = current_user.aws_access_key
        response_model.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response_model.access_key = get_settings().minio_admin_access_key
        response_model.secret_key = get_settings().minio_admin_secret_key
    
    return response_model

@router.delete("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def delete_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model do usunięcia
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    # Sprawdź uprawnienia użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # Sprawdź czy użytkownik jest właścicielem
        if model.user_id != current_user.id:
            # Sprawdź uprawnienia w grupach
            has_permission = False
            group_models = db.query(GroupThreeDModel).filter(
                GroupThreeDModel.model_id == model_id
            ).all()
            
            for group_model in group_models:
                if check_object_remove_permissions(db, group_model.group_id, current_user.id, model.user_id):
                    has_permission = True
                    break
            
            if not has_permission:
                raise HTTPException(status_code=403, detail="Not enough permissions")

    # Dodaj klucze dostępu do storage przed usunięciem
    if model.storage_type == StorageType.MINIO:
        model.access_key = get_settings().minio_admin_access_key
        model.secret_key = get_settings().minio_admin_secret_key
    else:
        model.access_key = current_user.aws_access_key
        model.secret_key = current_user.aws_secret_key

    # Usuń model
    db.delete(model)
    db.commit()

    return model


@router.get("/3d/renders", response_model=ThreeDRenderListResponseSchema)
def get_renders(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Przygotuj zapytanie bazowe
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        query = db.query(ThreeDRender)
    else:
        # Dla zwykłych użytkowników - tylko ich własne rendery
        query = db.query(ThreeDRender).filter(ThreeDRender.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do renderów z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID renderów z grup
            group_render_ids = db.query(GroupRender.render_id).join(
                GroupMember, GroupMember.group_id == GroupRender.group_id
            ).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_render_ids = [render_id[0] for render_id in group_render_ids]
            
            # Dodaj rendery z grup do zapytania
            if group_render_ids:
                query = query.union(
                    db.query(ThreeDRender).filter(ThreeDRender.id.in_(group_render_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz rendery z paginacją
    total_count = query.count()
    renders = query.offset(offset).limit(limit).all()
    
    return ThreeDRenderListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=renders
    )

@router.get("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def get_render(
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz render
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif render.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do renderu przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_render = db.query(GroupRender).filter(
                GroupRender.render_id == render_id
            ).join(GroupMember, GroupMember.group_id == GroupRender.group_id).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_render is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Dodaj klucze dostępu do odpowiedzi
    response = ThreeDRenderResponseSchema.from_orm(render)
    if render.storage_type == StorageType.AWS:
        response.access_key = current_user.aws_access_key
        response.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response.access_key = get_settings().minio_admin_access_key
        response.secret_key = get_settings().minio_admin_secret_key
        
    return response

@router.post("/3d/renders", response_model=ThreeDRenderResponseSchema)
def create_render(
    render_data: ThreeDRenderCreateSchema,
    current_server: Server = Depends(get_current_server),
    db: Session = Depends(get_db)
):
    # Sprawdź czy model istnieje
    model = db.query(ThreeDModel).filter(ThreeDModel.id == render_data.model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    # Utwórz ścieżkę do pliku
    path = f"{model.user_id}/3d_renders/{render_data.name}"

    # Utwórz nowy render
    render = ThreeDRender(
        user_id=model.user_id,
        model_id=model.id,
        name=render_data.name,
        storage_type=render_data.storage_type,
        path=path
    )

    db.add(render)
    db.commit()
    db.refresh(render)

    # Dodaj klucze dostępu do storage
    if render.storage_type == StorageType.MINIO:
        render.access_key = get_settings().minio_admin_access_key
        render.secret_key = get_settings().minio_admin_secret_key
    else:
        render.access_key = model.user.aws_access_key
        render.secret_key = model.user.aws_secret_key

    return render

@router.put("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def update_render(
    render_id: int,
    render_data: ThreeDRenderUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz render
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")

    # Sprawdź uprawnienia użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN] and render.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not enough permissions")

    # Aktualizuj nazwę i ścieżkę
    if render_data.name:
        old_path = render.path
        render.name = render_data.name
        render.path = f"{render.user_id}/3d_renders/{render_data.name}"

        # TODO: Implement storage file rename logic here
        # This would involve using the appropriate storage client (AWS/MinIO)
        # to rename the file from old_path to render.path

    db.commit()
    db.refresh(render)

    # Dodaj klucze dostępu do storage
    if render.storage_type == StorageType.MINIO:
        render.access_key = get_settings().minio_admin_access_key
        render.secret_key = get_settings().minio_admin_secret_key
    else:
        render.access_key = current_user.aws_access_key
        render.secret_key = current_user.aws_secret_key

    return render

@router.delete("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def delete_render(
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz render
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")

    # Sprawdź uprawnienia użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # Sprawdź czy użytkownik jest właścicielem
        if render.user_id != current_user.id:
            # Sprawdź uprawnienia w grupach
            has_permission = False
            group_renders = db.query(GroupRender).filter(
                GroupRender.render_id == render_id
            ).all()
            
            for group_render in group_renders:
                if check_object_remove_permissions(db, group_render.group_id, current_user.id, render.user_id):
                    has_permission = True
                    break
            
            if not has_permission:
                raise HTTPException(status_code=403, detail="Not enough permissions")

    # Dodaj klucze dostępu do storage przed usunięciem
    if render.storage_type == StorageType.MINIO:
        render.access_key = get_settings().minio_admin_access_key
        render.secret_key = get_settings().minio_admin_secret_key
    else:
        render.access_key = current_user.aws_access_key
        render.secret_key = current_user.aws_secret_key

    # Usuń render
    db.delete(render)
    db.commit()

    return render


@router.get("/ai/models", response_model=AiModelListResponseSchema)
def get_ai_models(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Dla adminów - wszystkie modele
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        query = db.query(AiModel)
    else:
        # Dla zwykłych użytkowników - tylko ich własne modele
        query = db.query(AiModel).filter(AiModel.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do modeli z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID modeli z grup
            group_model_ids = db.query(GroupAiModel.model_id).join(
                GroupMember, GroupMember.group_id == GroupAiModel.group_id
            ).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_model_ids = [model_id[0] for model_id in group_model_ids]
            
            # Dodaj modele z grup do zapytania
            if group_model_ids:
                query = query.union(
                    db.query(AiModel).filter(AiModel.id.in_(group_model_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz modele z paginacją
    total_count = query.count()
    models = query.offset(offset).limit(limit).all()
    
    return AiModelListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=models
    )

@router.get("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def get_ai_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif model.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do modelu przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_model = db.query(GroupAiModel).filter(
                GroupAiModel.model_id == model_id
            ).join(GroupMember, GroupMember.group_id == GroupAiModel.group_id).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_model is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Dodaj klucze dostępu do odpowiedzi
    response = AiModelResponseSchema.from_orm(model)
    if model.storage_type == StorageType.AWS:
        response.access_key = current_user.aws_access_key
        response.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response.access_key = get_settings().minio_admin_access_key
        response.secret_key = get_settings().minio_admin_secret_key
        
    return response

@router.post("/ai/models", response_model=AiModelResponseSchema)
def create_ai_model(
    model_data: AiModelCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Utwórz ścieżkę do pliku
    model_path = f"{current_user.id}/ai_models/{model_data.name}"
    
    # Utwórz nowy model
    new_model = AiModel(
        user_id=current_user.id,
        name=model_data.name,
        storage_type=model_data.storage_type,
        path=model_path,
        is_public=model_data.is_public
    )
    
    db.add(new_model)
    db.commit()
    db.refresh(new_model)
    
    # Przygotuj odpowiedź z kluczami dostępu
    response_model = AiModelResponseSchema.from_orm(new_model)
    if model_data.storage_type == StorageType.AWS:
        response_model.access_key = current_user.aws_access_key
        response_model.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response_model.access_key = get_settings().minio_admin_access_key
        response_model.secret_key = get_settings().minio_admin_secret_key
    
    return response_model

@router.put("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def update_ai_model(
    model_id: int,
    model_data: AiModelUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz istniejący model
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    # Sprawdź uprawnienia do edycji
    if not (current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN] or 
            model.user_id == current_user.id):
        raise HTTPException(status_code=403, detail="Not authorized to modify this model")
    
    # Aktualizuj model
    if model_data.name:
        model.name = model_data.name
        # Aktualizuj ścieżkę
        model.path = f"{model.user_id}/ai_models/{model.name}"
    
    if model_data.is_public is not None:
        model.is_public = model_data.is_public
    
    db.commit()
    db.refresh(model)
    
    # Przygotuj odpowiedź
    response_model = AiModelResponseSchema.from_orm(model)
    if model.user_id == current_user.id:
        if model.storage_type == StorageType.AWS:
            response_model.access_key = current_user.aws_access_key
            response_model.secret_key = current_user.aws_secret_key
        else:  # MINIO
            response_model.access_key = get_settings().minio_admin_access_key
            response_model.secret_key = get_settings().minio_admin_secret_key
    
    return response_model

@router.delete("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def delete_ai_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model do usunięcia
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    # Sprawdź uprawnienia do usunięcia
    if not (current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]):
        # Sprawdź czy użytkownik jest właścicielem
        if model.user_id != current_user.id:
            # Sprawdź uprawnienia w grupach
            has_permission = False
            group_models = db.query(GroupAiModel).filter(
                GroupAiModel.model_id == model_id
            ).all()
            
            for group_model in group_models:
                if check_object_remove_permissions(db, group_model.group_id, current_user.id, model.user_id):
                    has_permission = True
                    break
            
            if not has_permission:
                raise HTTPException(status_code=403, detail="Not authorized to delete this model")
    
    # Przygotuj odpowiedź przed usunięciem
    response_model = AiModelResponseSchema.from_orm(model)
    if model.user_id == current_user.id:
        if model.storage_type == StorageType.AWS:
            response_model.access_key = current_user.aws_access_key
            response_model.secret_key = current_user.aws_secret_key
        else:  # MINIO
            response_model.access_key = get_settings().minio_admin_access_key
            response_model.secret_key = get_settings().minio_admin_secret_key
    
    # Usuń model z bazy
    db.delete(model)
    db.commit()
    
    return response_model

"""Отдача файлов и фото объявлений с проверкой прав (без публичных оригиналов)."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.auth import ForbiddenError, get_admin_permissions, get_user
from app.db import get_db
from app.models import Finding, FindingFile, Listing, ListingPhoto, Message, OrganizationMember, Ticket
from app.services.audit import audit
from app.services.files import uploads_path

router = APIRouter()


def _can_access_file(db: Session, request: Request, file_row: FindingFile) -> bool:
    user = get_user(request)
    if user is None:
        return False
    if user.role in ("admin", "superadmin"):
        perms = get_admin_permissions(db, user)
        return user.role == "superadmin" or bool(perms & {"materials", "findings", "tickets"})
    if user.role == "agent":
        if file_row.finding_id is None:
            return False
        finding = db.get(Finding, file_row.finding_id)
        if finding is None or finding.agent_id != user.id:
            return False
        # агент видит собственные загрузки и копии по своей находке;
        # оригиналы заказчика (is_copy=False, чужой uploader) ему недоступны
        if not file_row.is_copy:
            return file_row.uploaded_by_id == user.id
        return True
    if user.role == "customer":
        # заказчик видит вложения только своей ветки customer_admin своей организации:
        # собственные оригиналы (is_copy=False) и переданные ему копии (is_copy=True);
        # вложения агентской ветки и оригиналы агента недоступны
        if file_row.message_id is None:
            return False
        m = db.query(OrganizationMember).filter(OrganizationMember.user_id == user.id).first()
        if m is None:
            return False
        msg = db.get(Message, file_row.message_id)
        if msg is None:
            return False
        ticket = db.get(Ticket, msg.ticket_id)
        if ticket is None or ticket.flow != "customer_admin" or ticket.finding_id is None:
            return False
        finding = db.get(Finding, ticket.finding_id)
        if finding is None:
            return False
        listing = db.get(Listing, finding.listing_id)
        return bool(listing is not None and listing.organization_id == m.organization_id)
    return False


@router.get("/files/{file_id}")
def get_file(file_id: int, request: Request, db: Session = Depends(get_db), download: int = 0):
    file_row = db.get(FindingFile, file_id)
    if file_row is None:
        raise HTTPException(status_code=404, detail="Файл не найден")
    if not _can_access_file(db, request, file_row):
        raise ForbiddenError("Файл недоступен")
    path = uploads_path(file_row.stored_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Файл отсутствует в хранилище")
    user = get_user(request)
    audit(db, user, "file.download", "file", f"FL-{file_row.id}",
          related_ids=[file_row.finding_id, file_row.message_id], request=request)
    db.commit()
    disposition = "attachment" if download else "inline"
    return FileResponse(path, media_type=file_row.content_type, filename=file_row.original_filename,
                        content_disposition_type=disposition)


@router.get("/media/listing/{photo_id}")
def get_listing_photo(photo_id: int, request: Request, db: Session = Depends(get_db)):
    photo = db.get(ListingPhoto, photo_id)
    if photo is None:
        raise HTTPException(status_code=404, detail="Фото не найдено")
    listing = db.get(Listing, photo.listing_id)
    if listing is None:
        raise HTTPException(status_code=404, detail="Фото не найдено")
    allowed = listing.status == "published"
    if not allowed:
        user = get_user(request)
        if user is None:
            raise ForbiddenError("Фото недоступно")
        if user.role in ("admin", "superadmin"):
            perms = get_admin_permissions(db, user)
            allowed = user.role == "superadmin" or "listings" in perms
        elif user.role == "customer":
            m = db.query(OrganizationMember).filter(
                OrganizationMember.user_id == user.id,
                OrganizationMember.organization_id == listing.organization_id,
            ).first()
            allowed = m is not None
    if not allowed:
        raise ForbiddenError("Фото недоступно")
    path = uploads_path(photo.stored_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Файл фото отсутствует")
    return FileResponse(path, media_type=photo.content_type, filename=photo.original_filename,
                        content_disposition_type="inline")

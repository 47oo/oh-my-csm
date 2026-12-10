"""Short-lived proofs that an exact import was previewed by the current user."""

import hashlib
import json
from datetime import timedelta

import jwt
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.permissions import AuthContext
from app.core.security import utc_now
from app.schemas.excel import ExcelPreviewRequest
from app.services.excel_engine import UPLOAD_ID_RE, UPLOAD_STAGING_DIR


def _fingerprint(body: ExcelPreviewRequest) -> str:
    if not UPLOAD_ID_RE.fullmatch(body.upload_id):
        raise HTTPException(status_code=400, detail="无效的上传会话 ID")
    path = UPLOAD_STAGING_DIR / f"{body.upload_id}.xlsx"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="上传会话不存在，请重新上传")
    payload = json.dumps(body.model_dump(exclude={"preview_token"}), sort_keys=True)
    digest = hashlib.sha256(payload.encode())
    digest.update(path.read_bytes())
    return digest.hexdigest()


def issue_preview(body: ExcelPreviewRequest, auth: AuthContext) -> str:
    settings = get_settings()
    return jwt.encode(
        {
            "type": "excel_preview",
            "sub": str(auth.user.id),
            "fingerprint": _fingerprint(body),
            "exp": utc_now() + timedelta(minutes=15),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )


def require_preview(body: ExcelPreviewRequest, auth: AuthContext) -> None:
    settings = get_settings()
    try:
        payload = jwt.decode(
            body.preview_token or "",
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=409, detail="请先重新执行 Dry-run 预览") from exc
    if (
        payload.get("type") != "excel_preview"
        or payload["sub"] != str(auth.user.id)
        or payload.get("fingerprint") != _fingerprint(body)
    ):
        raise HTTPException(status_code=409, detail="导入内容或参数已变更，请重新预览")

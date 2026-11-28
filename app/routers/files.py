"""File operations, AST, and batch routes."""

import asyncio
import logging
import shlex
import time

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import PlainTextResponse

from app import state as _state
from app.ast_refactor import ASTRefactor
from app.auth_middleware import AuthIdentity, ensure_session_owner, require_scope, ws_auth_check
from app.config import settings
from app.models import (
    ASTAnalyzeRequest,
    ASTAnalyzeResponse,
    ASTRefactorExtractRequest,
    ASTRefactorExtractResponse,
    ASTRefactorFileResult,
    ASTRefactorRenameRequest,
    ASTRefactorRenameResponse,
    BatchEditRequest,
    BatchEditResponse,
    BatchReadRequest,
    BatchReadResponse,
    FileEditRequest,
    FileEditResponse,
    FileReadRequest,
    FileReadResponse,
    FileUploadRequest,
    FileUploadResponse,
    FileWriteRequest,
    FileWriteResponse,
    PatchApplyRequest,
    PatchApplyResponse,
    ProjectPatchApplyRequest,
    ProjectPatchApplyResponse,
    ProjectStructureRequest,
    ProjectStructureResponse,
)
from app.patch_apply import (
    HashMismatchError,
    PatchValidationError,
    RollbackFailedError,
)
from app.routers.workspace import assert_workspace_writable
from app.security import rate_limit_mutation, validate_path
from app.services.file_editing import edit_many
from app.services.project_patch import ProjectNotFoundError, apply_project_patch
from app.services.project_structure import scan_project_structure, scan_project_tree
from app.state import _err
from app.workspace.maintenance import CandidateMaintenanceContended

logger = logging.getLogger(__name__)

router = APIRouter(tags=["files"])


async def _check_session_ownership(session_id: str, request: Request) -> None:
    """Check session ownership if caller identity is available."""
    _identity: AuthIdentity | None = getattr(request.state, "auth_identity", None)
    if _identity is None:
        return
    session = await _state.manager.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=_err(404, "Session not found"))
    ensure_session_owner(session, _identity)


# ---------------------------------------------------------------------------
# File Edit
# ---------------------------------------------------------------------------


@router.post("/api/file/read", response_model=FileReadResponse)
async def file_read(
    req: FileReadRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Read a file from a remote server."""
    await _check_session_ownership(req.session_id, request)

    try:
        validated = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc

    _state.audit_logger.log_file_access(req.session_id, validated, "READ", request.client.host)
    try:
        content = await _state.file_editor.read_file(req.session_id, validated)
    except Exception as exc:
        err_msg = str(exc)
        logger.warning(
            "File read failed: session=%s path=%s error=%s", req.session_id, validated, err_msg
        )
        if "Cannot read" in err_msg:
            raise HTTPException(status_code=404, detail=_err(404, err_msg)) from exc
        raise HTTPException(
            status_code=500, detail=_err(500, f"File read failed: {err_msg}")
        ) from exc
    return FileReadResponse(path=validated, content=content)


@router.patch("/api/file/edit", response_model=FileEditResponse)
@rate_limit_mutation(30, "minute")
async def file_edit(
    req: FileEditRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Edit a remote file using patch operations."""
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="PATCH /api/file/edit",
    )
    await _check_session_ownership(req.session_id, request)

    try:
        validated = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    try:
        logger.info(
            f"File edit request: session={req.session_id}, path={validated}, ops={len(req.operations)}"
        )
        result = await _state.file_editor.edit_file(
            req.session_id,
            validated,
            [op.model_dump() for op in req.operations],
        )
        logger.info(f"File edit result: {result}")
        return FileEditResponse(**result)
    except Exception as exc:
        logger.error(f"File edit failed: {exc}")
        raise HTTPException(status_code=500, detail=_err(500, f"File edit failed: {exc}")) from exc


@router.post("/api/file/patch", response_model=PatchApplyResponse)
async def file_patch(
    req: PatchApplyRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Apply a unified diff patch."""
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/file/patch",
    )
    await _check_session_ownership(req.session_id, request)

    result = await _state.file_editor.apply_patch(
        req.session_id,
        req.patch,
        req.strip,
    )
    return PatchApplyResponse(**result)


@router.post("/api/projects/{project}/apply-patch", response_model=ProjectPatchApplyResponse)
async def project_apply_patch(
    project: str,
    req: ProjectPatchApplyRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("project:patch")),
):
    """Apply a unified diff patch to project files with hash verification and rollback."""
    # dry_run is read-only — skip writable gate (same rationale as workspace_preview_edit)
    if not req.dry_run:
        assert_workspace_writable(
            actor_type=_identity.token_type,
            actor_name=_identity.name or "",
            actor_fingerprint=_identity.fingerprint[:12],
            route="POST /api/projects/*/apply-patch",
        )
    # Session ownership
    session = await _state.manager.get_session(req.session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=_err(404, "Session not found"))
    ensure_session_owner(session, _identity)

    try:
        return await apply_project_patch(
            project,
            patch=req.patch,
            strip=req.strip,
            expected_hashes=req.expected_hashes,
            dry_run=req.dry_run,
        )
    except CandidateMaintenanceContended as exc:
        raise HTTPException(
            status_code=409,
            detail=_err(409, str(exc), code="WORKSPACE_CONTENDED", retryable=True),
        ) from exc
    except ProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail=_err(404, str(exc))) from exc
    except (PatchValidationError, HashMismatchError) as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    except RollbackFailedError as exc:
        raise HTTPException(status_code=500, detail=_err(500, str(exc))) from exc
    except Exception as exc:
        logger.error("Patch apply failed: %s", exc)
        raise HTTPException(
            status_code=500, detail=_err(500, f"Patch apply failed: {exc}")
        ) from exc


# ---------------------------------------------------------------------------
# Raw File
# ---------------------------------------------------------------------------


@router.get("/api/file/raw", response_class=PlainTextResponse)
async def file_raw(
    request: Request,
    session_id: str = Query(...),
    path: str = Query(...),
    offset: int = Query(0, ge=0),
    limit: int = Query(0, ge=0),
    range_header: str | None = Header(None, alias="range"),
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Read a remote file and return raw content as text/plain.

    Supports Range header (bytes=start-end) or offset/limit query params.
    """
    await _check_session_ownership(session_id, request)

    try:
        path = validate_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    try:
        content = await _state.file_editor.read_file(session_id, path)
    except Exception as exc:
        err_msg = str(exc)
        logger.warning(
            "File raw read failed: session=%s path=%s error=%s", session_id, path, err_msg
        )
        if "Cannot read" in err_msg:
            raise HTTPException(status_code=404, detail=_err(404, err_msg)) from exc
        raise HTTPException(
            status_code=500, detail=_err(500, f"File read failed: {err_msg}")
        ) from exc

    if range_header and range_header.startswith("bytes="):
        try:
            range_str = range_header[6:]
            raw_start, raw_end = range_str.split("-")
            rstart = int(raw_start) if raw_start else 0
            rend = int(raw_end) if raw_end else len(content)
            original_len = len(content)
            content = content[rstart:rend]
            return Response(
                content=content,
                media_type="text/plain",
                status_code=206,
                headers={
                    "Content-Range": f"bytes {rstart}-{rend - 1}/{original_len}",
                    "Accept-Ranges": "bytes",
                },
            )
        except (ValueError, IndexError):
            pass

    if offset > 0 or limit > 0:
        lines = content.split("\n")
        start = offset
        end = offset + limit if limit > 0 else len(lines)
        content = "\n".join(lines[start:end])

    return Response(
        content=content,
        media_type="text/plain",
    )


# ---------------------------------------------------------------------------
# Batch Read
# ---------------------------------------------------------------------------


@router.post("/api/batch/read", response_model=BatchReadResponse)
async def batch_read(
    req: BatchReadRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Read multiple files in a single request."""
    await _check_session_ownership(req.session_id, request)

    files = {}
    errors = {}

    for path in req.paths:
        try:
            validated = validate_path(path)
            content = await _state.file_editor.read_file(req.session_id, validated)
            files[path] = content
        except ValueError as exc:
            errors[path] = str(exc)
        except Exception as exc:
            errors[path] = str(exc)

    return BatchReadResponse(files=files, errors=errors)


# ---------------------------------------------------------------------------
# File Upload/download
# ---------------------------------------------------------------------------


@router.post("/api/file/upload")
@rate_limit_mutation(20, "minute")
async def file_upload(
    request: Request,
    session_id: str = Query(...),
    path: str = Query(...),
    content: str = Query(...),
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Upload file to remote server (base64 encoded via query params)."""
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/file/upload",
    )
    await _check_session_ownership(session_id, request)

    import base64

    try:
        path = validate_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    decoded = base64.b64decode(content).decode("utf-8", errors="replace")
    await _state.file_editor.write_file(session_id, path, decoded)
    return {"success": True, "path": path, "size": len(decoded), "deprecated": True}


@router.post("/api/file/upload/json", response_model=FileUploadResponse)
async def file_upload_json(
    req: FileUploadRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Upload file via JSON body (base64 encoded).

    Preferred for large files (>2KB) where query params may fail.
    """
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/file/upload/json",
    )
    await _check_session_ownership(req.session_id, request)

    import base64

    try:
        validated = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    decoded = base64.b64decode(req.content).decode("utf-8", errors="replace")
    await _state.file_editor.write_file(req.session_id, validated, decoded)
    return FileUploadResponse(path=validated, size=len(decoded))


@router.get("/api/file/download", response_class=Response)
async def file_download(
    request: Request,
    session_id: str = Query(...),
    path: str = Query(...),
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Download file from remote server."""
    await _check_session_ownership(session_id, request)

    try:
        path = validate_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    try:
        content = await _state.file_editor.read_file(session_id, path)
    except Exception as exc:
        err_msg = str(exc)
        logger.warning(
            "File download failed: session=%s path=%s error=%s", session_id, path, err_msg
        )
        if "Cannot read" in err_msg:
            raise HTTPException(status_code=404, detail=_err(404, err_msg)) from exc
        raise HTTPException(
            status_code=500, detail=_err(500, f"File read failed: {err_msg}")
        ) from exc
    return Response(content=content, media_type="application/octet-stream")


@router.post("/api/file/write", response_model=FileWriteResponse)
async def file_write(
    req: FileWriteRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Write file via JSON body (atomic, no heredoc escaping).

    Use for Python code with quotes, special chars, or large content.
    Mode: 'write' (overwrite) or 'append' (append to end).
    """
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/file/write",
    )
    await _check_session_ownership(req.session_id, request)

    try:
        validated = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc

    if req.mode == "append":
        existing = await _state.file_editor.read_file(req.session_id, validated)
        content = existing + req.content
    else:
        content = req.content

    await _state.file_editor.write_file(req.session_id, validated, content)
    return FileWriteResponse(path=validated, size=len(content), mode=req.mode)


# ---------------------------------------------------------------------------
# AST Refactor
# ---------------------------------------------------------------------------


@router.post("/api/ast/rename", response_model=ASTRefactorRenameResponse)
async def ast_rename(
    req: ASTRefactorRenameRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Rename a symbol (function, class, variable) using AST.

    Supports single file ('path') or multiple files ('files' array).
    """
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/ast/rename",
    )
    await _check_session_ownership(req.session_id, request)

    # Validate All Paths First
    validated_files: list[str] = []
    single_path: str | None = None
    try:
        if req.files:
            validated_files = [validate_path(p) for p in req.files]
        else:
            if req.path is None:
                raise HTTPException(status_code=400, detail=_err(400, "Path is required"))
            single_path = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc

    if req.files:
        results: list[ASTRefactorFileResult] = []
        total_replacements = 0
        files_changed = 0

        for file_path in validated_files:
            try:
                code = await _state.file_editor.read_file(req.session_id, file_path)
                refactored, count = ASTRefactor.rename_symbol(code, req.old_name, req.new_name)

                if count > 0:
                    await _state.file_editor.write_file(req.session_id, file_path, refactored)
                    total_replacements += count
                    files_changed += 1
                    results.append(
                        ASTRefactorFileResult(
                            path=file_path,
                            success=True,
                            replacements=count,
                        )
                    )
                else:
                    results.append(
                        ASTRefactorFileResult(
                            path=file_path,
                            success=True,
                            replacements=0,
                        )
                    )
            except Exception as exc:
                results.append(
                    ASTRefactorFileResult(
                        path=file_path,
                        success=False,
                        replacements=0,
                        error=str(exc),
                    )
                )

        return ASTRefactorRenameResponse(
            old_name=req.old_name,
            new_name=req.new_name,
            replacements=total_replacements,
            files=results,
            total_files=len(req.files),
            files_changed=files_changed,
        )
    else:
        assert single_path is not None
        try:
            code = await _state.file_editor.read_file(req.session_id, single_path)
            refactored, count = ASTRefactor.rename_symbol(code, req.old_name, req.new_name)

            if count > 0:
                await _state.file_editor.write_file(req.session_id, single_path, refactored)

            return ASTRefactorRenameResponse(
                path=single_path,
                old_name=req.old_name,
                new_name=req.new_name,
                replacements=count,
                code=refactored,
                total_files=1,
                files_changed=1 if count > 0 else 0,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=_err(500, f"AST rename failed: {exc}")
            ) from exc


@router.post("/api/refactor/rename", response_model=ASTRefactorRenameResponse)
async def refactor_rename(
    req: ASTRefactorRenameRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Alias for /api/ast/rename — AST-aware symbol renaming."""
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/refactor/rename",
    )
    return await ast_rename(req, request)


@router.post("/api/ast/extract", response_model=ASTRefactorExtractResponse)
async def ast_extract(
    req: ASTRefactorExtractRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Extract a block of code into a new function."""
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/ast/extract",
    )
    await _check_session_ownership(req.session_id, request)

    try:
        validated = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    try:
        code = await _state.file_editor.read_file(req.session_id, validated)
        refactored = ASTRefactor.extract_function(code, req.start_line, req.end_line, req.func_name)

        await _state.file_editor.write_file(
            req.session_id,
            validated,
            refactored,
        )

        return ASTRefactorExtractResponse(
            path=validated,
            func_name=req.func_name,
            code=refactored,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=_err(500, f"AST extract failed: {exc}")
        ) from exc


@router.post("/api/ast/analyze", response_model=ASTAnalyzeResponse)
async def ast_analyze(
    req: ASTAnalyzeRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Analyze Python code structure using AST."""
    await _check_session_ownership(req.session_id, request)

    try:
        validated = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc
    try:
        code = await _state.file_editor.read_file(req.session_id, validated)
        analysis = ASTRefactor.analyze_code(code)

        return ASTAnalyzeResponse(
            path=validated,
            **analysis,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=_err(500, f"AST analysis failed: {exc}")
        ) from exc


# ---------------------------------------------------------------------------
# Project Introspection
# ---------------------------------------------------------------------------


@router.get("/api/project/tree")
async def project_tree(
    request: Request,
    session_id: str = Query(...),
    path: str = Query(default="."),
    max_depth: int = Query(default=3, ge=1, le=10),
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Simple project tree — list files and directories.

    Returns flat list with type, path, size for quick introspection.
    """
    await _check_session_ownership(session_id, request)

    try:
        validated = validate_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc

    try:
        items = await scan_project_tree(_state.manager, session_id, validated, max_depth)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=_err(500, str(exc))) from exc

    return {"items": items, "count": len(items)}


@router.post("/api/project/files/structure", response_model=ProjectStructureResponse)
async def project_structure_files(
    req: ProjectStructureRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Get project structure with metadata and git status."""
    await _check_session_ownership(req.session_id, request)

    try:
        validated_path = validate_path(req.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_err(400, str(exc))) from exc

    try:
        files, total_files, total_directories, tree = await scan_project_structure(
            _state.manager,
            req.session_id,
            validated_path,
            req.max_depth,
            include_git_status=req.include_git_status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=_err(500, str(exc))) from exc

    return ProjectStructureResponse(
        path=req.path,
        total_files=total_files,
        total_directories=total_directories,
        files=files,
        tree=tree,
    )


# ---------------------------------------------------------------------------
# Batch Edit
# ---------------------------------------------------------------------------


@router.patch("/api/batch/edit", response_model=BatchEditResponse)
async def batch_edit(
    req: BatchEditRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Edit multiple files in a single request."""
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="PATCH /api/batch/edit",
    )
    await _check_session_ownership(req.session_id, request)

    return await edit_many(_state.file_editor, req.session_id, req.files)


# ---------------------------------------------------------------------------
# Bulk Read/edit
# ---------------------------------------------------------------------------


@router.post("/api/bulk/read")
async def bulk_read_files(
    req: BatchReadRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Read multiple files concurrently."""
    await _check_session_ownership(req.session_id, request)

    files = await _state.bulk_ops.read_files_bulk(
        req.session_id,
        req.paths,
        _state.file_editor,
        max_concurrency=20,
    )
    return BatchReadResponse(files=files, errors={})


@router.post("/api/bulk/edit", response_model=BatchEditResponse)
async def bulk_edit_files(
    req: BatchEditRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("ssh:files")),
):
    """Edit multiple files concurrently.

    Example:
        {
            "session_id": "...",
            "files": [
                {
                    "path": "app/main.py",
                    "operations": [
                        {"type": "replace", "old": "def old():", "new": "def new():"}
                    ]
                },
                {
                    "path": "app/config.py",
                    "operations": [
                        {"type": "replace", "old": "DEBUG = True", "new": "DEBUG = False"}
                    ]
                }
            ]
        }
    """
    assert_workspace_writable(
        actor_type=_identity.token_type,
        actor_name=_identity.name or "",
        actor_fingerprint=_identity.fingerprint[:12],
        route="POST /api/bulk/edit",
    )
    await _check_session_ownership(req.session_id, request)

    return await edit_many(_state.file_editor, req.session_id, req.files)


# ---------------------------------------------------------------------------
# File Watch Websocket
# ---------------------------------------------------------------------------


@router.websocket("/api/file/watch")
async def file_watch_stream(websocket: WebSocket):
    """Watch file changes in real-time via WebSocket.

    Usage:
    1. Connect to /api/file/watch
    2. Send: {"session_id": "...", "path": "/var/log/app.log", "tail": true}
    3. Receive file updates as they happen
    """
    identity = await ws_auth_check(
        websocket, settings, _state.agent_token_store, required_scope="ssh:files"
    )
    if isinstance(identity, tuple):
        await websocket.close(code=identity[0], reason=identity[1])
        return
    await websocket.accept()
    _state.active_websockets.add(websocket)
    session_id = None
    watch_task = None

    try:
        data = await asyncio.wait_for(websocket.receive_json(), timeout=30)
        session_id = data.get("session_id", "")
        path = data.get("path", "")
        tail = data.get("tail", True)
        interval = data.get("interval", 1.0)

        if not session_id or not path:
            await websocket.send_json({"type": "error", "data": "session_id and path required"})
            await websocket.close()
            return

        record = await _state.manager.get_session(session_id)
        if not record:
            await websocket.send_json({"type": "error", "data": "Session not found"})
            await websocket.close()
            return

        try:
            ensure_session_owner(record, identity)
        except HTTPException:
            await websocket.send_json(
                {
                    "type": "error",
                    "code": "SESSION_OWNERSHIP",
                    "message": "Agent token cannot access this session",
                }
            )
            await websocket.close()
            return

        try:
            path = validate_path(path)
        except ValueError as exc:
            await websocket.send_json(
                {
                    "type": "error",
                    "data": f"Invalid path: {exc}",
                }
            )
            await websocket.close()
            return

        last_content = ""
        last_size = 0

        await websocket.send_json({"type": "status", "data": f"Watching {path} (tail={tail})"})

        while True:
            try:
                try:
                    msg = await asyncio.wait_for(websocket.receive_json(), timeout=interval)
                    if msg.get("action") == "stop":
                        break
                except TimeoutError:
                    pass

                result = await _state.manager.execute(
                    session_id,
                    f"cat {shlex.quote(path)} 2>/dev/null || echo '__FILE_NOT_FOUND__'",
                    timeout=10,
                )

                if "__FILE_NOT_FOUND__" in result["stdout"]:
                    await websocket.send_json({"type": "error", "data": f"File not found: {path}"})
                    await asyncio.sleep(interval)
                    continue

                content = result["stdout"]

                if tail:
                    if len(content) > last_size:
                        new_content = content[last_size:]
                        lines = new_content.strip().split("\n")
                        for line in lines:
                            if line:
                                await websocket.send_json(
                                    {"type": "line", "data": line, "timestamp": time.time()}
                                )
                        last_size = len(content)
                else:
                    if content != last_content:
                        await websocket.send_json(
                            {"type": "content", "data": content, "timestamp": time.time()}
                        )
                        last_content = content

            except Exception as exc:
                logger.error("File watch error: %s", exc)
                await websocket.send_json({"type": "error", "data": str(exc)})
                await asyncio.sleep(interval)

    except WebSocketDisconnect:
        logger.info("File Watch Client Disconnected")
    except Exception as exc:
        logger.error("File watch error: %s", exc)
    finally:
        _state.active_websockets.discard(websocket)
        if watch_task:
            watch_task.cancel()
        try:
            await websocket.close()
        except Exception:
            pass

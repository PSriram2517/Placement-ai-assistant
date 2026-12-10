from contextlib import asynccontextmanager
import logging
from pathlib import Path
import re
import shutil

from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from config import (
    CORS_ORIGINS,
    HOST,
    KNOWLEDGE_BASE_DIR,
    MAX_FILE_SIZE,
    OLLAMA_MODEL,
    PORT,
    UPLOADS_DIR,
    UVICORN_RELOAD,
    configure_logging,
)
from chatbot import (
    InvalidQueryError,
    OllamaModelNotFoundError,
    OllamaUnavailableError,
    chatbot_service,
)
from embeddings import EmbeddingError
from pdf_processor import process_pdf
from rag import rag_service
from ingest import ingest_all_pdfs
from auth import (
    check_auth_db,
    extract_bearer_token,
    get_current_user,
    init_auth_db,
    login_user,
    logout_token,
    register_user,
    require_admin,
)

configure_logging()
logger = logging.getLogger("placementgpt.api")

ALLOWED_PDF_CONTENT_TYPES = {"application/pdf", "application/x-pdf", "application/octet-stream"}
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize persistent resources on startup."""
    init_auth_db()
    logger.info(
        "PlacementGPT API started (model=%s, cors_origins=%s, reload=%s)",
        OLLAMA_MODEL,
        CORS_ORIGINS,
        UVICORN_RELOAD,
    )
    yield
    logger.info("PlacementGPT API shutting down")


app = FastAPI(title="PlacementGPT API", lifespan=lifespan)

# Setup CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    question: str
    conversation_id: str | None = None


class ChatResponse(BaseModel):
    answer: str
    sources: list[dict]
    model: str


class RegisterRequest(BaseModel):
    name: str
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


def _sanitize_pdf_filename(raw_filename: str | None) -> str:
    """Validate and sanitize an uploaded PDF filename to prevent path traversal."""
    if not raw_filename:
        raise HTTPException(status_code=400, detail="Filename is required")

    base_name = Path(raw_filename.replace("\\", "/")).name
    if not base_name or base_name in {".", ".."} or not base_name.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    sanitized = SAFE_FILENAME_RE.sub("_", base_name).lstrip(".")
    if not sanitized or not sanitized.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Invalid PDF filename")
    return sanitized


@app.post("/auth/register")
def auth_register(request: RegisterRequest):
    return register_user(request.name, request.email, request.password)


@app.post("/auth/login")
def auth_login(request: LoginRequest):
    return login_user(request.email, request.password)


@app.post("/auth/logout")
def auth_logout(authorization: str | None = Header(default=None)):
    token = extract_bearer_token(authorization)
    logout_token(token)
    return {"message": "Logged out"}


@app.get("/auth/me")
def auth_me(current_user: dict = Depends(get_current_user)):
    return {"user": current_user}


@app.get("/health")
def health_check():
    """Production health check verifying Ollama, ChromaDB, and SQLite auth DB."""
    is_running, message = chatbot_service.check_ollama_status()
    auth_ok = check_auth_db()

    try:
        chunks_count = rag_service.get_collection_count()
        chroma_status = "connected"
    except Exception as e:
        logger.error("ChromaDB health check failed: %s", e)
        chunks_count = 0
        chroma_status = "error"

    overall_status = "healthy" if (auth_ok and chroma_status == "connected") else "degraded"

    return {
        "status": overall_status,
        "ollama": "connected" if is_running else "disconnected",
        "ollama_message": message,
        "model": OLLAMA_MODEL,
        "chromadb": chroma_status,
        "indexed_chunks": chunks_count,
        "auth_db": "connected" if auth_ok else "error",
    }


@app.post("/chat", response_model=ChatResponse)
def chat(request: ChatRequest, current_user: dict = Depends(get_current_user)):
    """Chat endpoint to answer questions based on the knowledge base."""
    if not request.question or not request.question.strip():
        raise HTTPException(status_code=400, detail="Question cannot be empty")

    try:
        response = chatbot_service.ask(request.question)
        return response
    except InvalidQueryError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (OllamaModelNotFoundError, OllamaUnavailableError) as e:
        raise HTTPException(status_code=503, detail=str(e))
    except EmbeddingError:
        logger.exception("Embedding error during chat for user=%s", current_user.get("email"))
        raise HTTPException(status_code=500, detail="Unable to process query embeddings right now")
    except Exception:
        logger.exception("Chat endpoint error for user=%s", current_user.get("email"))
        raise HTTPException(status_code=500, detail="Unable to generate a response right now")


@app.post("/upload")
def upload_pdf(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Upload a PDF, validate type/size, extract text, and add it to the knowledge base."""
    safe_filename = _sanitize_pdf_filename(file.filename)

    if file.content_type and file.content_type.lower() not in ALLOWED_PDF_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="Invalid content type; expected application/pdf")

    uploads_root = UPLOADS_DIR.resolve()
    file_path = (uploads_root / safe_filename).resolve()
    if file_path.parent != uploads_root:
        raise HTTPException(status_code=400, detail="Invalid upload path")

    try:
        total_bytes = 0
        header_bytes = b""
        with open(file_path, "wb") as buffer:
            while chunk := file.file.read(1024 * 1024):
                if not header_bytes:
                    header_bytes = chunk[:5]
                    if header_bytes != b"%PDF-":
                        raise HTTPException(status_code=400, detail="Uploaded file is not a valid PDF")
                total_bytes += len(chunk)
                if total_bytes > MAX_FILE_SIZE:
                    raise HTTPException(status_code=413, detail="File exceeds 20 MB limit")
                buffer.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded PDF file is empty")

        chunks, metadatas, ids = process_pdf(
            str(file_path),
            filename=safe_filename,
            category="Uploads",
        )

        if not chunks:
            raise HTTPException(
                status_code=400,
                detail="Could not extract text from the PDF. It might be empty or scanned.",
            )

        chunks_added = rag_service.add_chunks(chunks, metadatas, ids)
        logger.info(
            "Indexed uploaded PDF '%s' (%d chunks) by user=%s",
            safe_filename,
            chunks_added,
            current_user.get("email"),
        )

        return {
            "message": "PDF uploaded and added to the knowledge base",
            "filename": safe_filename,
            "chunks_added": chunks_added,
        }
    except HTTPException:
        file_path.unlink(missing_ok=True)
        raise
    except Exception:
        file_path.unlink(missing_ok=True)
        logger.exception("Error processing upload '%s'", safe_filename)
        raise HTTPException(status_code=500, detail="Error processing uploaded PDF")


@app.get("/documents")
def list_documents(_current_user: dict = Depends(get_current_user)):
    """List all PDFs in the uploads and knowledge_base directories."""
    documents = []

    if UPLOADS_DIR.exists():
        for file_path in UPLOADS_DIR.glob("*.pdf"):
            documents.append({
                "id": file_path.name,
                "name": file_path.name,
                "size": file_path.stat().st_size,
                "type": "Upload",
                "date": file_path.stat().st_mtime,
            })

    if KNOWLEDGE_BASE_DIR.exists():
        for file_path in KNOWLEDGE_BASE_DIR.rglob("*.pdf"):
            documents.append({
                "id": f"kb_{file_path.name}",
                "name": file_path.name,
                "size": file_path.stat().st_size,
                "type": "System",
                "date": file_path.stat().st_mtime,
            })

    documents.sort(key=lambda x: x["date"], reverse=True)
    return {"documents": documents}


@app.post("/ingest")
def rebuild_knowledge_base(admin_user: dict = Depends(require_admin)):
    """Rebuild the knowledge base from the knowledge_base directory (admin only)."""
    try:
        chunks_added = ingest_all_pdfs()
        logger.info(
            "Rebuilt knowledge base (%d chunks) by admin=%s",
            chunks_added,
            admin_user.get("email"),
        )
        return {
            "message": "Knowledge base rebuilt successfully",
            "chunks_added": chunks_added,
        }
    except Exception:
        logger.exception("Error rebuilding knowledge base")
        raise HTTPException(status_code=500, detail="Error rebuilding knowledge base")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host=HOST, port=PORT, reload=UVICORN_RELOAD)

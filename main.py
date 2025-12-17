import os
import csv
import logging
from functools import wraps
from collections import defaultdict, Counter
from typing import Optional
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request, UploadFile, Form, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware import Middleware
from fastapi.middleware.httpsredirect import HTTPSRedirectMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from authlib.integrations.starlette_client import OAuth
from google.cloud import firestore
from dotenv import load_dotenv

# ---------------------------------------
# Logging Configuration
# ---------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger(__name__)

logging.getLogger("google.auth").setLevel(logging.WARNING)
logging.getLogger("google.cloud").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

# ---------------------------------------
# Load environment variables
# ---------------------------------------
load_dotenv()
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "youradmin@gmail.com")

ADMIN_EMAILS = {
    e.strip().lower()
    for e in os.getenv("ADMIN_EMAILS", "").split(",")
    if e.strip()
}
if ADMIN_EMAIL:
    ADMIN_EMAILS.add(ADMIN_EMAIL.strip().lower())

def is_admin_email(email: str | None) -> bool:
    return bool(email) and email.lower() in ADMIN_EMAILS

ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
BASE_URL = os.getenv("BASE_URL", "")
logger.info(f"ENVIRONMENT loaded as: {repr(ENVIRONMENT)}")

# ---------------------------------------
# Cloud Provider Switch
# ---------------------------------------
CLOUD_PROVIDER = os.getenv("CLOUD_PROVIDER", "gcp")
if CLOUD_PROVIDER == "azure":
    from cloud_utils.azure_utils import *
else:
    from cloud_utils.gcs_utils import *

# ---------------------------------------
# Auth Middleware
# ---------------------------------------
class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        public_paths = ("/login", "/auth", "/static", "/favicon.ico", "/ping", "/healthz")
        if any(request.url.path.startswith(p) for p in public_paths):
            return await call_next(request)

        session = request.scope.get("session")
        user = session.get("user") if session and isinstance(session, dict) else None
        if not user:
            logger.warning(f"Unauthorized access to {request.url.path}")
            return RedirectResponse(url="/login")
        return await call_next(request)

# ---------------------------------------
# Middleware Setup
# ---------------------------------------
middleware = [
    Middleware(
        SessionMiddleware,
        secret_key=os.getenv("SESSION_SECRET", "Anaya"),
        same_site="lax",
        https_only=(ENVIRONMENT == "production"),
    ),
    Middleware(AuthMiddleware)
]

app = FastAPI(middleware=middleware)

def require_admin(handler):
    @wraps(handler)
    async def _inner(*args, **kwargs):
        request = kwargs.get("request")
        if request is None and args:
            for a in args:
                try:
                    from starlette.requests import Request as _Req
                    if isinstance(a, _Req):
                        request = a
                        break
                except Exception:
                    pass

        user = get_current_user(request) if request else None
        ok = bool(user) and is_admin_email(user.get("email"))

        if ok:
            return await handler(*args, **kwargs)

        accept = (request.headers.get("accept") or "").lower() if request else ""
        if "text/html" in accept:
            return HTMLResponse("<h3>Access denied: Admins only.</h3>", status_code=403)
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    return _inner

# ---------------------------------------
# Log every request
# ---------------------------------------
@app.middleware("http")
async def log_requests(request: Request, call_next):
    logger.info(f"➡️ {request.method} {request.url}")
    response = await call_next(request)
    logger.info(f"⬅️ {response.status_code} {request.url}")
    return response

# ---------------------------------------
# Templates & Static
# ---------------------------------------
templates = Jinja2Templates(directory="templates")
if not os.path.exists("static"):
    os.makedirs("static")
app.mount("/static", StaticFiles(directory="static"), name="static")

# ---------------------------------------
# Google OAuth
# ---------------------------------------
oauth = OAuth()
oauth.register(
    name="google",
    client_id=os.getenv("GOOGLE_CLIENT_ID"),
    client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)

# ---------------------------------------
# Auth Routes
# ---------------------------------------
@app.get("/login")
async def login(request: Request):
    if ENVIRONMENT == "production":
        redirect_uri = f"{BASE_URL}/auth"
        logger.info(f"ENVIRONMENT == production, OAuth redirect_uri: {redirect_uri}")
    else:
        redirect_uri = request.url_for("auth")
        logger.info(f"ENVIRONMENT != production, OAuth redirect_uri: {redirect_uri}")
    return await oauth.google.authorize_redirect(request, redirect_uri)

@app.get("/auth")
async def auth(request: Request):
    try:
        token = await oauth.google.authorize_access_token(request)
        user = token.get("userinfo")
        if not user:
            logger.warning("No user info returned from Google")
            return RedirectResponse(url="/login")
        request.session["user"] = dict(user)
        
        # Initialize user profile if first login
        ensure_user_profile(user.get("email"), user.get("name"))
        
        logger.info(f"✅ Logged in: {user['email']}")
        return RedirectResponse(url="/dashboard")
    except Exception as e:
        logger.error(f"Auth error: {e}", exc_info=True)
        return RedirectResponse(url="/login")

@app.get("/logout")
async def logout(request: Request):
    logger.info(f"User logged out: {request.session.get('user', {}).get('email')}")
    request.session.pop("user", None)
    return RedirectResponse(url="/login?message=logged_out")

# ---------------------------------------
# Helpers
# ---------------------------------------
def get_current_user(request: Request):
    session = request.scope.get("session")
    return session.get("user") if session else None

# ---------------------------------------
# Core Routes
# ---------------------------------------
@app.get("/", response_class=HTMLResponse)
async def home_redirect():
    return RedirectResponse(url="/dashboard")

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")
    user_email = user.get("email") if user else None
    is_admin = is_admin_email(user_email)
    _ , next_text = get_next_text_for_user(user_email=user.get('email'))
    stats = get_recording_progress()

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "user": user,
            "stats": stats,
            "is_admin": is_admin,
            "next_text": next_text,
        },
    )

# ---------------------------------------
# Audio Upload API
# ---------------------------------------
import traceback

@app.post("/upload-audio")
async def upload_audio(
    request: Request,
    file: UploadFile = File(...),
    text: str = Form(...),
    text_id: str = Form(None)
):
    try:
        user = get_current_user(request)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        text = text.strip()
        if not text:
            return JSONResponse({"error": "Text cannot be empty"}, status_code=400)

        logger.info(f"🎧 Upload from {user.get('email')} - text: {text}, text_id={text_id}")

        # Upload file
        data = await file.read()
        url = upload_to_gcs(data, file.filename, file.content_type)

        user_email = user.get("email")
        user_name = user.get("name") or user_email.split("@")[0].replace(".", " ").title()

        # Calculate file metadata
        file_size = len(data)
        # Note: duration would need to be calculated from audio file or passed from frontend
        duration = 0  # TODO: Extract from audio file or frontend

        # Lookup or create text document
        if not text_id or text_id.strip() == "":
            logger.info("No text_id provided, looking up in Firestore...")
            existing = firestore_client.collection("texts").where("text", "==", text).limit(1).stream()
            doc = next(existing, None)

            if doc and hasattr(doc, "id"):
                text_id = doc.id
                logger.info(f"✅ Found existing text_id={text_id}")
            else:
                try:
                    doc_ref, _ = firestore_client.collection("texts").add({
                        "text": text,
                        "recording_count": 0,
                        "unique_users_count": 0,
                        "skip_count": 0,
                        "difficulty_score": 0,
                        "created_at": firestore.SERVER_TIMESTAMP,
                        "last_recorded_at": None,
                        "stats": {
                            "avg_recording_duration": 0,
                            "total_storage_bytes": 0
                        }
                    })
                    text_id = doc_ref.id
                    logger.info(f"🆕 Created new text_id={text_id}")
                except Exception as e:
                    logger.error(f"❌ Failed to create Firestore doc: {e}")
                    text_id = None

        # Save recording and update all related documents atomically
        save_recording_with_stats(
            user_email=user_email,
            user_name=user_name,
            text_id=text_id,
            audio_url=url,
            transcript=text,
            file_size=file_size,
            duration=duration
        )

        logger.info(f"✅ Upload successful for {user_email}: {url}")
        return JSONResponse({
            "audio_url": url,
            "text": text,
            "uploaded_by": user_name,
            "user_email": user_email
        }, status_code=200)

    except Exception as e:
        logger.error(f"❌ Upload failed: {e}\n{traceback.format_exc()}")
        return JSONResponse({"error": str(e)}, status_code=500)

# ---------------------------------------
# Search API
# ---------------------------------------
@app.get("/search")
async def search_api(query: str = ""):
    results = search_recordings_by_text(query) if query else []
    return {"results": results}

# ---------------------------------------
# Admin & Text Management Routes
# ---------------------------------------
@app.get("/admin", response_class=HTMLResponse)
@require_admin
async def admin_dashboard(request: Request):
    user = get_current_user(request)
    recordings = [
        doc.to_dict()
        for doc in firestore_client.collection("recordings")
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(100)
        .stream()
    ]
    return templates.TemplateResponse("admin.html", {"request": request, "recordings": recordings, "user": user})

@app.get("/import-texts", response_class=HTMLResponse)
@require_admin
async def import_texts_page(request: Request):
    return templates.TemplateResponse("import_texts.html", {"request": request, "message": None})

@app.post("/import-texts", response_class=HTMLResponse)
@require_admin
async def import_texts_upload(request: Request, file: UploadFile = File(...)):
    content = await file.read()
    text_list = [row.strip() for row in content.decode("utf-8").splitlines() if row]
    add_text_entries(text_list)
    message = f"✅ Imported {len(text_list)} texts successfully."
    return templates.TemplateResponse("import_texts.html", {"request": request, "message": message})

@app.get("/progress", response_class=HTMLResponse)
@require_admin
async def progress_page(request: Request):
    user = get_current_user(request)
    stats = get_recording_progress()
    return templates.TemplateResponse("progress.html", {"request": request, "user": user, "stats": stats})

# ---------------------------------------
# Next Text API
# ---------------------------------------
@app.get("/next-text")
async def next_text(request: Request):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    user_email = user.get("email") or ""
    found = get_next_text_for_user(user_email)
    if not found:
        return JSONResponse({"done": True, "message": "No more texts available"}, status_code=200)

    text_id, text = found
    return JSONResponse({"text_id": text_id, "text": text}, status_code=200)

# ---------------------------------------
# Record Page
# ---------------------------------------
@app.get("/record", response_class=HTMLResponse)
async def record_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")
    user_name = user.get("name") or user.get("email")
    user_email = user.get("email")
    result = get_next_text_for_user(user_email)
    next_text = {"id": result[0], "text": result[1]} if result else {"id": None, "text": None}
    return templates.TemplateResponse(
        "components/record_tab.html",
        {"request": request, "user": user, "next_text": next_text},
    )

# ---------------------------------------
# Name Listing
# ---------------------------------------
@app.get("/list-names")
async def list_names():
    text_docs = firestore_client.collection("texts").stream()
    text_names = sorted(set(d.to_dict().get("text") for d in text_docs if d.to_dict().get("text")))
    
    # Get total recording count
    total_recordings = sum(
        d.to_dict().get("recording_count", 0)
        for d in firestore_client.collection("texts").stream()
    )
    
    return {
        "to_record": sorted(text_names),
        "total_to_record": len(text_names),
        "total_recordings": total_recordings
    }

# ---------------------------------------
# My Recordings
# ---------------------------------------
@app.get("/my-recordings")
async def my_recordings(request: Request, last_id: str = None, limit: int = 10):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    user_email = user.get("email")
    query = (
        firestore_client.collection("recordings")
        .where("user_email", "==", user_email)
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(limit)
    )

    if last_id:
        last_doc = firestore_client.collection("recordings").document(last_id).get()
        if last_doc.exists:
            query = query.start_after(last_doc)

    docs = query.stream()
    recordings = []
    for doc in docs:
        data = doc.to_dict()
        recordings.append({
            "id": doc.id,
            "audio_url": data.get("audio_url"),
            "text": data.get("transcript"),
            "created_at": data.get("created_at")
        })

    return {"recordings": recordings}

@app.delete("/delete-recording/{recording_id}")
async def delete_recording(recording_id: str, request: Request):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    doc_ref = firestore_client.collection("recordings").document(recording_id)
    snapshot = doc_ref.get()
    if not snapshot.exists:
        return JSONResponse({"error": "Recording not found"}, status_code=404)

    data = snapshot.to_dict()
    if data.get("user_email") != user.get("email"):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    # TODO: Update stats when deleting
    doc_ref.delete()
    return {"status": "deleted"}

# ---------------------------------------
# Admin: Voice Stats
# ---------------------------------------
@app.get("/admin/voice-stats")
@require_admin
async def voice_stats(request: Request):
    stats = get_comprehensive_stats()
    return JSONResponse(stats)

# ---------------------------------------
# Skip Flow
# ---------------------------------------
@app.post("/skip-text")
async def skip_text(
    request: Request,
    text_id: str = Form(...),
    text: str = Form("")
):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    user_email = user.get("email") or ""

    if not text_id:
        return JSONResponse({"error": "Missing text_id"}, status_code=400)

    # Update user's skip list and text's skip count atomically
    record_skip(user_email, text_id)

    logger.info(f"[Skip] {user_email} skipped text_id={text_id}")
    return JSONResponse({"ok": True})

# ---------------------------------------
# Health Check
# ---------------------------------------
@app.get("/healthz")
async def healthz():
    return {"ok": True}

@app.get("/ping")
def ping():
    return {"message": "pong"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
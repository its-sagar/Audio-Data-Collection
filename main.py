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
from fastapi.middleware.httpsredirect import HTTPSRedirectMiddleware  # (not used but fine)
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

# Comma-separated list of admin emails (case-insensitive)
ADMIN_EMAILS = {
    e.strip().lower()
    for e in os.getenv("ADMIN_EMAILS", "").split(",")
    if e.strip()
}
# Back-compat: if single ADMIN_EMAIL is set, include it too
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
        # Find Request from args/kwargs (works for FastAPI endpoints)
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

        # Decide response type by Accept header (HTML vs JSON)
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
    next_text = get_text_for_user(user_email=user.get('email'), user_name=user.get("name"))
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
        # 🧭 Auth check
        user = get_current_user(request)
        if not user:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        # 🧹 Validate text
        text = text.strip()
        if not text:
            return JSONResponse({"error": "Text cannot be empty"}, status_code=400)

        logger.info(f"🎧 Upload from {user.get('email')} - text: {text}, text_id={text_id}")

        # 📤 Upload file to GCS
        data = await file.read()
        url = upload_to_gcs(data, file.filename, file.content_type)

        # OR upload locally
        # url = upload_to_local(data, file.filename)

        user_email = user.get("email")
        user_name = user.get("name") or user_email.split("@")[0].replace(".", " ").title()

        # 🧠 Lookup or create Firestore text document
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
                        "recorded": False,
                        "created_at": firestore.SERVER_TIMESTAMP
                    })
                    text_id = doc_ref.id
                    logger.info(f"🆕 Created new text_id={text_id}")
                except Exception as e:
                    logger.error(f"❌ Failed to create Firestore doc: {e}")
                    text_id = None
        else:
            logger.info(f"Found text_id={text_id}")

        # 💾 Save metadata (e.g. URL, transcript, user)
        save_recording_metadata(
            user_email=user_email,
            user_name=user_name,
            audio_url=url,
            transcript=text,
        )

        logger.info(f"Finally text_id={text_id}")

        # 🪄 Mark as recorded if valid
        if text_id:
            mark_text_as_recorded(text_id)
        else:
            logger.warning("⚠️ No valid text_id — skipping mark_text_as_recorded")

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
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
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
    found = get_next_unseen_text_for_user(user_email)
    if not found:
        return JSONResponse({"done": True, "message": "No more texts available"}, status_code=200)

    text_id, text = found
    return JSONResponse({"text_id": text_id, "text": text}, status_code=200)

# ---------------------------------------
# Record Page (standalone)
# ---------------------------------------
@app.get("/record", response_class=HTMLResponse)
async def record_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")
    user_name = user.get("name") or user.get("email")
    user_email = user.get("email")
    next_text = get_text_for_user(user_email=user_email, user_name=user_name)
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
    rec_docs = firestore_client.collection("recordings").stream()
    recorded_names = set()
    recorded_texts = set()
    for d in rec_docs:
        data = d.to_dict()
        if data.get("user_name"):
            recorded_names.add(data.get("user_name"))
        if data.get("transcript"):
            recorded_texts.add(data.get("transcript"))
    return {
        "to_record": sorted(text_names),
        "recorded_names": sorted(recorded_names),
        "recorded_texts": sorted(recorded_texts),
        "total_to_record": len(text_names),
        "total_recorded_names": len(recorded_names),
        "total_recorded_texts": len(recorded_texts)
    }

# ---------------------------------------
# My Recordings (with pagination)
# ---------------------------------------
@app.get("/my-recordings")
async def my_recordings(request: Request, last_id: str = None, limit: int = 10):
    user = get_current_user(request)
    print("*********user: ", user)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    user_email = user.get("email")
    print("#### email:", user_email)
    query = (
        firestore_client.collection("recordings")
        .where("user_email", "==", user_email)
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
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
            "created_at": data.get("timestamp")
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

    # Verify ownership
    data = snapshot.to_dict()
    if data.get("user_email") != user.get("email"):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    doc_ref.delete()
    return {"status": "deleted"}

# ---------------------------------------
# Admin: Voice Stats (with daily trend)
# ---------------------------------------
@app.get("/admin/voice-stats")
@require_admin
async def voice_stats(request: Request):
    stats = {}

    # 📊 TEXTS COLLECTION (names)
    texts_ref = firestore_client.collection("texts")
    text_docs = texts_ref.stream()

    total_texts = 0
    unique_names = set()
    for doc in text_docs:
        total_texts += 1
        data = doc.to_dict()
        name_text = (data.get("text") or "").strip()
        if name_text:
            unique_names.add(name_text)

    # 🎧 RECORDINGS COLLECTION
    recordings_ref = firestore_client.collection("recordings")
    rec_docs = recordings_ref.stream()

    total_recordings = 0
    contributors = defaultdict(lambda: {"recordings": 0, "unique_names": set()})
    daily_counter = Counter()

    # last 30 days
    today = datetime.now(timezone.utc).date()
    cutoff_date = today - timedelta(days=30)

    for doc in rec_docs:
        total_recordings += 1
        data = doc.to_dict()

        email = (data.get("user_email") or "").strip()
        name_text = (data.get("transcript") or "").strip()
        timestamp = data.get("timestamp")

        contributors[email]["recordings"] += 1
        if name_text:
            contributors[email]["unique_names"].add(name_text)

        # daily trend
        if timestamp:
            if hasattr(timestamp, "to_datetime"):
                ts = timestamp.to_datetime().date()
            elif isinstance(timestamp, datetime):
                ts = timestamp.date()
            else:
                ts = None
            if ts and ts >= cutoff_date:
                daily_counter[str(ts)] += 1

    # fill missing days
    daily_trend = []
    for i in range(30):
        d = cutoff_date + timedelta(days=i+1)
        daily_trend.append({
            "date": str(d),
            "count": daily_counter.get(str(d), 0)
        })

    # Final Stats
    stats["total_texts"] = total_texts
    stats["total_unique_names"] = len(unique_names)
    stats["total_recordings"] = total_recordings
    stats["pending_count"] = total_texts - total_recordings
    stats["total_contributors"] = len(contributors)

    contributor_list = []
    for email, cstats in contributors.items():
        contributor_list.append({
            "email": email or "(unknown)",
            "total_recordings": cstats["recordings"],
            "unique_names_recorded": len(cstats["unique_names"])
        })
    contributor_list.sort(key=lambda x: x["total_recordings"], reverse=True)
    stats["contributors"] = contributor_list

    if stats["total_unique_names"] > 0:
        coverage = (total_recordings / stats["total_unique_names"]) * 100
        stats["coverage_percent"] = round(coverage, 2)
    else:
        stats["coverage_percent"] = 0

    stats["daily_trend"] = daily_trend
    return JSONResponse(stats)

# ---------------------------------------
# Skip Flow
# ---------------------------------------
USER_SKIPS_COLLECTION = "user_skips"

def make_skip_id(user_email: str, text_id: str) -> str:
    return f"{user_email}|{text_id}"

def get_user_skipped_ids(user_email: str) -> set[str]:
    """Return set of text_ids this user has skipped."""
    q = (firestore_client.collection(USER_SKIPS_COLLECTION)
         .where("user_email", "==", user_email)
         .stream())
    out = set()
    for d in q:
        data = d.to_dict() or {}
        tid = data.get("text_id")
        if tid:
            out.add(tid)
    return out

def get_next_unseen_text_for_user(user_email: str, batch_size: int = 50) -> Optional[tuple[str, str]]:
    """
    Returns (text_id, text) for the next text the user has NOT recorded AND NOT skipped.
    Scans in small batches to avoid large not-in queries.
    """
    skipped = get_user_skipped_ids(user_email)

    # Query only unrecorded texts (cheap single-field filter).
    # Iterate in small batches, skipping any the user has already skipped.
    start_after = None
    while True:
        base_query = (firestore_client.collection("texts")
                      .where("recorded", "==", False)
                      .limit(batch_size))
        if start_after:
            base_query = base_query.start_after(start_after)

        docs = list(base_query.stream())
        if not docs:
            return None

        for d in docs:
            data = d.to_dict() or {}
            tid = d.id
            tname = (data.get("text") or "").strip()
            if not tname:
                continue
            if tid in skipped:
                continue
            # Found a good candidate
            return (tid, tname)

        # advance pagination
        start_after = docs[-1]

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
    user_name = user.get("name") or user_email

    if not text_id:
        return JSONResponse({"error": "Missing text_id"}, status_code=400)

    # Idempotent write keyed by user+text_id
    doc_id = make_skip_id(user_email, text_id)
    firestore_client.collection(USER_SKIPS_COLLECTION).document(doc_id).set({
        "user_email": user_email,
        "user_name": user_name,
        "text_id": text_id,
        "text": text,
        "status": "skipped",
        "timestamp": datetime.utcnow()
    }, merge=True)

    logger.info(f"[Skip] {user_email} skipped text_id={text_id} ({text})")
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

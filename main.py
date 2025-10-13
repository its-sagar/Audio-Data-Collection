import os
import csv
import logging
from fastapi import FastAPI, Request, UploadFile, Form, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi.middleware import Middleware
from fastapi.middleware.httpsredirect import HTTPSRedirectMiddleware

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
        public_paths = ("/login", "/auth", "/static", "/favicon.ico", "/ping")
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
middleware = []

middleware += [
    Middleware(
        SessionMiddleware,
        secret_key=os.getenv("SESSION_SECRET", "Anaya"),
        same_site="lax",
        https_only=(ENVIRONMENT == "production"),
    ),
    Middleware(AuthMiddleware)
]


app = FastAPI(middleware=middleware)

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
    next_text = get_text_for_user(user_email=user.get('email'), user_name=user.get("name"))
    stats = get_recording_progress()
    return templates.TemplateResponse(
        "dashboard.html",
        {"request": request, "user": user, "stats": stats, "ADMIN_EMAIL": ADMIN_EMAIL, "next_text": next_text},
    )

# ---------------------------------------
# Audio Upload API
# ---------------------------------------
from fastapi.responses import JSONResponse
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
async def admin_dashboard(request: Request):
    user = get_current_user(request)
    if not user or user.get("email") != ADMIN_EMAIL:
        return HTMLResponse("<h3>Access denied: Admins only.</h3>", status_code=403)
    recordings = [
        doc.to_dict()
        for doc in firestore_client.collection("recordings")
        .order_by("timestamp", direction=firestore.Query.DESCENDING)
        .stream()
    ]
    return templates.TemplateResponse("admin.html", {"request": request, "recordings": recordings, "user": user})

@app.get("/import-texts", response_class=HTMLResponse)
async def import_texts_page(request: Request):
    user = get_current_user(request)
    if not user or user.get("email") != ADMIN_EMAIL:
        return HTMLResponse("<h3>Access denied: Admins only.</h3>", status_code=403)
    return templates.TemplateResponse("import_texts.html", {"request": request, "message": None})

@app.post("/import-texts", response_class=HTMLResponse)
async def import_texts_upload(request: Request, file: UploadFile = File(...)):
    user = get_current_user(request)
    if not user or user.get("email") != ADMIN_EMAIL:
        return HTMLResponse("<h3>Access denied: Admins only.</h3>", status_code=403)

    content = await file.read()
    text_list = [row.strip() for row in content.decode("utf-8").splitlines() if row]
    add_text_entries(text_list)
    message = f"✅ Imported {len(text_list)} texts successfully."
    return templates.TemplateResponse("import_texts.html", {"request": request, "message": message})

@app.get("/progress", response_class=HTMLResponse)
async def progress_page(request: Request):
    user = get_current_user(request)
    if not user or user.get("email") != ADMIN_EMAIL:
        return HTMLResponse("<h3>Access denied: Admins only.</h3>", status_code=403)
    stats = get_recording_progress()
    return templates.TemplateResponse("progress.html", {"request": request, "user": user, "stats": stats})

# ---------------------------------------
# Next Text API
# ---------------------------------------
@app.get("/next-text")
async def next_text_api(request: Request):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    user_email = user.get("email")
    user_name = user.get("name") or user_email
    next_text = get_text_for_user(user_email=user_email, user_name=user_name)
    return JSONResponse(next_text or {"id": None, "text": None})

# ---------------------------------------
# Record Page
# ---------------------------------------
@app.get("/record", response_class=HTMLResponse)
async def record_page(request: Request):
    user = get_current_user(request)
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
# Health Check
# ---------------------------------------
@app.get("/ping")
def ping():
    return {"message": "pong"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))

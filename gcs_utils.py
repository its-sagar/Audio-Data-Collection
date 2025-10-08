import os
import json
import uuid
from google.cloud import storage, firestore
from google.oauth2 import service_account

# -----------------------------------
# Global singleton clients
# -----------------------------------
_firestore_client = None
_storage_client = None

BUCKET_NAME = "voice-app-audios"

def get_clients():
    """Initialize and cache Firestore & Storage clients only once."""
    global _firestore_client, _storage_client

    if _firestore_client and _storage_client:
        return _firestore_client, _storage_client

    creds = None
    creds_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    creds_json = os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON")

    if creds_path and os.path.exists(creds_path):
        with open(creds_path) as f:
            creds = service_account.Credentials.from_service_account_info(json.load(f))
    elif creds_json:
        creds = service_account.Credentials.from_service_account_info(json.loads(creds_json))

    if creds:
        _firestore_client = firestore.Client(credentials=creds, project=creds.project_id, database="audio-database")
        _storage_client = storage.Client(credentials=creds, project=creds.project_id)
    else:
        _firestore_client = firestore.Client(database="audio-database")
        _storage_client = storage.Client()

    return _firestore_client, _storage_client

# Get cached clients
firestore_client, storage_client = get_clients()

# -----------------------------------
# GCS Upload
# -----------------------------------
def upload_to_gcs(file_data, filename, content_type):
    bucket = storage_client.bucket(BUCKET_NAME)
    blob_name = f"uploads/{uuid.uuid4()}_{filename}"
    blob = bucket.blob(blob_name)
    blob.upload_from_string(file_data, content_type=content_type)
    blob.make_public()
    return blob.public_url

# -----------------------------------
# Firestore Operations
# -----------------------------------
def save_recording_metadata(user_email, audio_url, transcript, user_name=None):
    doc_ref = firestore_client.collection("recordings").document()
    doc_ref.set({
        "user_email": user_email,
        "user_name": user_name,
        "audio_url": audio_url,
        "transcript": transcript,
        "timestamp": firestore.SERVER_TIMESTAMP,
    })

def search_recordings_by_text(query_text: str):
    results = []
    recordings_ref = firestore_client.collection("recordings")
    for doc in recordings_ref.stream():
        data = doc.to_dict()
        if query_text.lower() in data.get("transcript", "").lower():
            results.append(data)
    return results

def get_next_unrecorded_text():
    docs = (
        firestore_client.collection("texts")
        .where(filter=firestore.FieldFilter("recorded", "==", False))
        .limit(1)
        .stream()
    )
    for doc in docs:
        data = doc.to_dict()
        data["id"] = doc.id
        return data
    return None

def mark_text_as_recorded(text_id: str):
    firestore_client.collection("texts").document(text_id).update({"recorded": True})

def add_text_entries(text_list):
    texts_ref = firestore_client.collection("texts")
    for t in text_list:
        texts_ref.add({"text": t, "recorded": False})

def get_recording_progress():
    texts_ref = firestore_client.collection("texts")
    all_docs = list(texts_ref.stream())
    total = len(all_docs)
    recorded = sum(1 for d in all_docs if d.to_dict().get("recorded"))
    pending = total - recorded
    return {
        "total": total,
        "recorded": recorded,
        "pending": pending,
        "percent": (recorded / total * 100) if total > 0 else 0,
    }

def ensure_user_text_exists(user_name: str):
    texts_ref = firestore_client.collection("texts")
    query = (
        texts_ref
        .where(filter=firestore.FieldFilter("text", "==", user_name))
        .limit(1)
        .stream()
    )
    existing = next(query, None)
    if not existing:
        texts_ref.add({"text": user_name, "recorded": False})

def get_text_for_user(user_name: str):
    texts_ref = firestore_client.collection("texts")
    user_texts = (
        texts_ref
        .where(filter=firestore.FieldFilter("text", "==", user_name))
        .where(filter=firestore.FieldFilter("recorded", "==", False))
        .limit(1)
        .stream()
    )
    for doc in user_texts:
        data = doc.to_dict()
        data["id"] = doc.id
        return data
    return get_next_unrecorded_text()

def has_user_recorded_own_name(user_email: str, user_name: str) -> bool:
    recordings_ref = firestore_client.collection("recordings")
    docs = (
        recordings_ref
        .where(filter=firestore.FieldFilter("user_email", "==", user_email))
        .where(filter=firestore.FieldFilter("transcript", "==", user_name))
        .limit(1)
        .stream()
    )
    return any(True for _ in docs)

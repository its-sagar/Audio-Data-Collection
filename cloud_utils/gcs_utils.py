import os
import json
import uuid
import logging
from google.cloud import storage, firestore
from google.oauth2 import service_account

# -----------------------------------
# Logging
# -----------------------------------
logger = logging.getLogger(__name__)

# -----------------------------------
# Global singleton clients
# -----------------------------------
_firestore_client = None
_storage_client = None

BUCKET_NAME = "vaani-audios-data-collection"

def get_clients():
    """Initialize and cache Firestore & Storage clients only once."""
    global _firestore_client, _storage_client

    if _firestore_client and _storage_client:
        logger.debug("Returning cached Firestore & Storage clients")
        return _firestore_client, _storage_client

    logger.info("Initializing Firestore & Storage clients...")
    _firestore_client = firestore.Client()
    _storage_client = storage.Client()
    logger.info("✅ Firestore & Storage clients initialized")

    return _firestore_client, _storage_client

# Get cached clients
firestore_client, storage_client = get_clients()

# -----------------------------------
# GCS Upload
# -----------------------------------
def upload_to_gcs(file_data, filename, content_type):
    blob_name = f"uploads/{uuid.uuid4()}_{filename}"
    logger.info(f"Uploading file '{filename}' to bucket '{BUCKET_NAME}' as '{blob_name}'")
    try:
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(blob_name)
        blob.upload_from_string(file_data, content_type=content_type)
        public_url = f"https://storage.googleapis.com/{BUCKET_NAME}/{blob_name}"
        logger.info(f"File uploaded successfully. URL: {public_url}")
        return public_url
    except Exception as e:
        logger.error(f"❌ Failed to upload file '{filename}' to GCS: {e}", exc_info=True)
        raise



# -----------------------------------
# Firestore Operations
# -----------------------------------
def save_recording_metadata(user_email, audio_url, transcript, user_name=None):
    logger.info(f"Saving recording metadata for user={user_email}, name={user_name}, transcript_len={len(transcript)}")
    try:
        doc_ref = firestore_client.collection("recordings").document()
        doc_ref.set({
            "user_email": user_email,
            "user_name": user_name,
            "audio_url": audio_url,
            "transcript": transcript,
            "timestamp": firestore.SERVER_TIMESTAMP,
        })
        logger.info(f"Metadata saved for user={user_email}")
    except Exception as e:
        logger.error(f"Error saving metadata for user={user_email}: {e}", exc_info=True)
        raise

def search_recordings_by_text(query_text: str):
    logger.info(f"Searching for recordings containing: '{query_text}'")
    results = []
    try:
        recordings_ref = firestore_client.collection("recordings")
        for doc in recordings_ref.stream():
            data = doc.to_dict()
            if query_text.lower() in data.get("transcript", "").lower():
                results.append(data)
        logger.info(f"Found {len(results)} result(s) for query '{query_text}'")
        return results
    except Exception as e:
        logger.error(f"❌ Error searching for text '{query_text}': {e}", exc_info=True)
        return []

def mark_text_as_recorded(text_id: str):
    if not text_id:
        logger.warning("⚠️ Cannot mark None text_id as recorded")
        return

    doc_ref = firestore_client.collection("texts").document(text_id)
    snapshot = doc_ref.get()
    if not snapshot.exists:
        logger.warning(f"⚠️ No Firestore document found for text_id={text_id}")
        return

    doc_ref.update({"recorded": True})
    logger.info(f"Marked text_id={text_id} as recorded")


def add_text_entries(text_list):
    logger.info(f"Adding {len(text_list)} text entries to Firestore")
    texts_ref = firestore_client.collection("texts")
    for t in text_list:
        t = t.strip()
        # Check if this text already exists
        existing = (
            texts_ref
            .where(filter=firestore.FieldFilter("text", "==", t))
            .limit(1)
            .stream()
        )
        if next(existing, None):
            logger.debug(f"Skipped duplicate text: {t}")
            continue

        texts_ref.add({"text": t, "recorded": False})
        logger.debug(f"Added text: {t}")


def get_recording_progress():
    logger.debug("Calculating recording progress")
    texts_ref = firestore_client.collection("texts")
    all_docs = list(texts_ref.stream())
    total = len(all_docs)
    recorded = sum(1 for d in all_docs if d.to_dict().get("recorded"))
    pending = total - recorded
    progress = {
        "total": total,
        "recorded": recorded,
        "pending": pending,
        "percent": (recorded / total * 100) if total > 0 else 0,
    }
    logger.info(f"Recording progress: {progress}")
    return progress

def ensure_user_text_exists(user_name: str):
    logger.info(f"Ensuring user text exists for: {user_name}")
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
        logger.info(f"✅ Added new user text entry: {user_name}")
    else:
        logger.debug(f"User text already exists: {user_name}")

def get_text_for_user(user_email: str, user_name: str):
    texts_ref = firestore_client.collection("texts")
    # own_name_recorded = has_user_recorded_own_name(user_email= user_email, user_name=user_name)
    # logger.info(f"[Text Fetch] User: {user_name} ({user_email}) | Own name recorded: {own_name_recorded}")

    # Check if this user already recorded their own name
    # if not own_name_recorded:
    #     ensure_user_text_exists(user_name)
    #     user_texts = (
    #         texts_ref
    #         .where(filter=firestore.FieldFilter("text", "==", user_name))
    #         .limit(1)
    #         .stream()
    #     )
    # else:
    #     user_texts = (
    #     texts_ref
    #     .where(filter=firestore.FieldFilter("recorded", "==", False))
    #     .limit(1)
    #     .stream()
    # )
        
    user_texts = (
        texts_ref
        .where(filter=firestore.FieldFilter("recorded", "==", False))
        .limit(1)
        .stream()
    )

    for doc in user_texts:
        data = doc.to_dict()
        data["id"] = doc.id
        logger.info(f"Fetched text for user {user_name}: {data['text']}")
        return data
    logger.info("No unrecorded texts left")
    return {"id": None, "text": None}


def has_user_recorded_own_name(user_email: str, user_name: str) -> bool:
    logger.debug(f"Checking if user {user_email} has recorded own name '{user_name}'")
    recordings_ref = firestore_client.collection("recordings")
    docs = (
        recordings_ref
        .where(filter=firestore.FieldFilter("user_email", "==", user_email))
        .where(filter=firestore.FieldFilter("transcript", "==", user_name))
        .limit(1)
        .stream()
    )
    recorded = any(True for _ in docs)
    logger.info(f"User {user_email} recorded own name? {recorded}")
    return recorded

import os
import uuid
from datetime import datetime
from azure.storage.blob import BlobServiceClient
from azure.cosmos import CosmosClient, exceptions

# -----------------------------------------------------
# Configuration
# -----------------------------------------------------
AZURE_STORAGE_CONN_STR = os.getenv("AZURE_STORAGE_CONNECTION_STRING")
AZURE_CONTAINER = os.getenv("AZURE_BLOB_CONTAINER", "voice-app-audios")
COSMOS_URL = os.getenv("AZURE_COSMOS_URL")
COSMOS_KEY = os.getenv("AZURE_COSMOS_KEY")
COSMOS_DB = os.getenv("AZURE_COSMOS_DB", "audio-database")

# -----------------------------------------------------
# Global singleton clients
# -----------------------------------------------------
_blob_service = None
_cosmos_client = None
_db = None


def get_clients():
    """Initialize and cache CosmosDB & Blob clients."""
    global _blob_service, _cosmos_client, _db

    if _blob_service and _db:
        return _db, _blob_service

    _blob_service = BlobServiceClient.from_connection_string(AZURE_STORAGE_CONN_STR)
    _cosmos_client = CosmosClient(COSMOS_URL, credential=COSMOS_KEY)
    _db = _cosmos_client.get_database_client(COSMOS_DB)

    # Ensure required containers exist
    for container in ["recordings", "texts"]:
        try:
            _db.create_container_if_not_exists(id=container, partition_key="/id")
        except exceptions.CosmosResourceExistsError:
            pass

    return _db, _blob_service


# Initialize clients
db, blob_service = get_clients()


# -----------------------------------------------------
# Blob upload
# -----------------------------------------------------
def upload_to_gcs(file_data, filename, content_type):
    """Upload file to Azure Blob Storage (same signature as GCP)."""
    container_client = blob_service.get_container_client(AZURE_CONTAINER)
    try:
        container_client.create_container()
    except Exception:
        pass  # Already exists

    blob_name = f"uploads/{uuid.uuid4()}_{filename}"
    blob_client = container_client.get_blob_client(blob_name)
    blob_client.upload_blob(file_data, overwrite=True, content_settings={"content_type": content_type})
    return f"https://{blob_service.account_name}.blob.core.windows.net/{AZURE_CONTAINER}/{blob_name}"


# -----------------------------------------------------
# CosmosDB operations
# -----------------------------------------------------
def save_recording_metadata(user_email, audio_url, transcript, user_name=None):
    recordings = db.get_container_client("recordings")
    recordings.create_item({
        "id": str(uuid.uuid4()),
        "user_email": user_email,
        "user_name": user_name,
        "audio_url": audio_url,
        "transcript": transcript,
        "timestamp": datetime.utcnow().isoformat()
    })


def search_recordings_by_text(query_text: str):
    recordings = db.get_container_client("recordings")
    query = f"SELECT * FROM recordings r WHERE CONTAINS(LOWER(r.transcript), LOWER(@query))"
    params = [{"name": "@query", "value": query_text}]
    return list(recordings.query_items(query=query, parameters=params, enable_cross_partition_query=True))


def get_next_unrecorded_text():
    texts = db.get_container_client("texts")
    query = "SELECT * FROM texts t WHERE t.recorded = false OFFSET 0 LIMIT 1"
    results = list(texts.query_items(query=query, enable_cross_partition_query=True))
    return results[0] if results else None


def mark_text_as_recorded(text_id: str):
    texts = db.get_container_client("texts")
    item = texts.read_item(item=text_id, partition_key=text_id)
    item["recorded"] = True
    texts.upsert_item(item)


def add_text_entries(text_list):
    texts = db.get_container_client("texts")
    for t in text_list:
        texts.create_item({"id": str(uuid.uuid4()), "text": t, "recorded": False})


def get_recording_progress():
    texts = db.get_container_client("texts")
    all_docs = list(texts.read_all_items())
    total = len(all_docs)
    recorded = sum(1 for d in all_docs if d.get("recorded"))
    pending = total - recorded
    return {
        "total": total,
        "recorded": recorded,
        "pending": pending,
        "percent": (recorded / total * 100) if total > 0 else 0,
    }


def ensure_user_text_exists(user_name: str):
    texts = db.get_container_client("texts")
    query = "SELECT * FROM texts t WHERE t.text = @name"
    params = [{"name": "@name", "value": user_name}]
    existing = list(texts.query_items(query=query, parameters=params, enable_cross_partition_query=True))
    if not existing:
        texts.create_item({"id": str(uuid.uuid4()), "text": user_name, "recorded": False})


def get_text_for_user(user_name: str):
    texts = db.get_container_client("texts")
    query = "SELECT * FROM texts t WHERE t.text = @name AND t.recorded = false OFFSET 0 LIMIT 1"
    params = [{"name": "@name", "value": user_name}]
    results = list(texts.query_items(query=query, parameters=params, enable_cross_partition_query=True))
    if results:
        return results[0]
    return get_next_unrecorded_text()


def has_user_recorded_own_name(user_email: str, user_name: str) -> bool:
    recordings = db.get_container_client("recordings")
    query = "SELECT * FROM recordings r WHERE r.user_email = @email AND r.transcript = @name OFFSET 0 LIMIT 1"
    params = [{"name": "@email", "value": user_email}, {"name": "@name", "value": user_name}]
    results = list(recordings.query_items(query=query, parameters=params, enable_cross_partition_query=True))
    return len(results) > 0

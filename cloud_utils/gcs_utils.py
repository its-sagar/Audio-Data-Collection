import os
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional, Tuple
from google.cloud import storage, firestore
from google.api_core import retry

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
# User Profile Management
# -----------------------------------
def ensure_user_profile(user_email: str, user_name: str = None):
    """Initialize user profile if it doesn't exist."""
    if not user_email:
        return
    
    user_ref = firestore_client.collection("users").document(user_email)
    user_doc = user_ref.get()
    
    if not user_doc.exists:
        logger.info(f"Creating new user profile for {user_email}")
        user_ref.set({
            "email": user_email,
            "name": user_name or user_email.split("@")[0],
            "created_at": firestore.SERVER_TIMESTAMP,
            "last_active": firestore.SERVER_TIMESTAMP,
            "stats": {
                "total_recordings": 0,
                "unique_texts_recorded": 0,
                "total_skips": 0,
                "total_recording_duration": 0,
                "total_storage_used": 0
            },
            "skipped_text_ids": [],
            "last_assigned_text_id": None,
            "last_assigned_at": None
        })
    else:
        # Update last active
        user_ref.update({"last_active": firestore.SERVER_TIMESTAMP})

# -----------------------------------
# Recording with Atomic Stats Updates (FIXED)
# -----------------------------------
def save_recording_with_stats(
    user_email: str,
    user_name: str,
    text_id: str,
    audio_url: str,
    transcript: str,
    file_size: int,
    duration: float
):
    """
    Save recording and atomically update all related statistics.
    FIXED: Read all documents FIRST, then perform all writes.
    """
    logger.info(f"Saving recording with stats for user={user_email}, text_id={text_id}")
    
    # Create recording document
    recording_data = {
        "user_email": user_email,
        "text_id": text_id,
        "audio_url": audio_url,
        "transcript": transcript,
        "duration": duration,
        "file_size": file_size,
        "created_at": firestore.SERVER_TIMESTAMP,
        "device_info": {}
    }
    
    recording_ref = firestore_client.collection("recordings").document()
    user_ref = firestore_client.collection("users").document(user_email)
    text_ref = firestore_client.collection("texts").document(text_id) if text_id else None
    
    # Get today's date for daily stats
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily_ref = firestore_client.collection("daily_stats").document(today)
    
    # Use transaction to update everything atomically
    @firestore.transactional
    def update_in_transaction(transaction):
        # ==========================================
        # STEP 1: READ ALL DOCUMENTS FIRST
        # ==========================================
        
        # Read user document
        user_doc = user_ref.get(transaction=transaction)
        user_data = user_doc.to_dict() if user_doc.exists else None
        
        # Read text document
        text_doc = text_ref.get(transaction=transaction) if text_ref else None
        text_data = text_doc.to_dict() if text_doc and text_doc.exists else None
        
        # Read daily stats document
        daily_doc = daily_ref.get(transaction=transaction)
        daily_data = daily_doc.to_dict() if daily_doc.exists else None
        
        # Query user's existing recordings (to check if text is unique)
        # Note: We can't do queries in transactions, so we'll use increment blindly
        # and rely on post-processing or background jobs for exact counts
        
        # ==========================================
        # STEP 2: CALCULATE UPDATES
        # ==========================================
        
        # For user: check if this is a new unique text (simple approximation)
        # In production, you'd track this separately or use a background job
        is_new_text_for_user = True  # Conservative assumption
        
        # For text: calculate new difficulty score
        if text_data:
            recording_count = text_data.get("recording_count", 0)
            skip_count = text_data.get("skip_count", 0)
            new_recording_count = recording_count + 1
            difficulty_score = skip_count / (new_recording_count + skip_count) if (new_recording_count + skip_count) > 0 else 0
        
        # ==========================================
        # STEP 3: PERFORM ALL WRITES
        # ==========================================
        
        # 1. Save recording
        transaction.set(recording_ref, recording_data)
        
        # 2. Update user stats
        if user_data:
            transaction.update(user_ref, {
                "stats.total_recordings": firestore.Increment(1),
                "stats.unique_texts_recorded": firestore.Increment(1 if is_new_text_for_user else 0),
                "stats.total_recording_duration": firestore.Increment(duration),
                "stats.total_storage_used": firestore.Increment(file_size),
                "last_active": firestore.SERVER_TIMESTAMP
            })
        else:
            # Create user if doesn't exist
            transaction.set(user_ref, {
                "email": user_email,
                "name": user_name or user_email.split("@")[0],
                "created_at": firestore.SERVER_TIMESTAMP,
                "last_active": firestore.SERVER_TIMESTAMP,
                "stats": {
                    "total_recordings": 1,
                    "unique_texts_recorded": 1,
                    "total_skips": 0,
                    "total_recording_duration": duration,
                    "total_storage_used": file_size
                },
                "skipped_text_ids": [],
                "last_assigned_text_id": None,
                "last_assigned_at": None
            })
        
        # 3. Update text stats
        if text_data:
            transaction.update(text_ref, {
                "recording_count": firestore.Increment(1),
                "unique_users_count": firestore.Increment(1),  # Approximate
                "difficulty_score": difficulty_score,
                "last_recorded_at": firestore.SERVER_TIMESTAMP,
                "stats.total_storage_bytes": firestore.Increment(file_size)
            })
        
        # 4. Update daily stats
        if daily_data:
            # Update existing daily stats
            transaction.update(daily_ref, {
                "recordings_count": firestore.Increment(1),
                "total_duration": firestore.Increment(duration),
                "total_storage": firestore.Increment(file_size)
            })
        else:
            # Create new daily stats document
            transaction.set(daily_ref, {
                "date": today,
                "recordings_count": 1,
                "unique_users": 1,
                "unique_texts": 1,
                "total_duration": duration,
                "total_storage": file_size,
                "skips_count": 0,
                "top_contributors": [{"email": user_email, "count": 1}]
            })
    
    # Execute transaction with retry
    try:
        transaction = firestore_client.transaction()
        update_in_transaction(transaction)
        logger.info(f"✅ Recording and stats saved for user={user_email}")
    except Exception as e:
        logger.error(f"❌ Transaction failed: {e}", exc_info=True)
        raise

# -----------------------------------
# Skip Management
# -----------------------------------
def record_skip(user_email: str, text_id: str):
    """Record a skip and update stats atomically."""
    user_ref = firestore_client.collection("users").document(user_email)
    text_ref = firestore_client.collection("texts").document(text_id)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily_ref = firestore_client.collection("daily_stats").document(today)
    
    @firestore.transactional
    def update_skip_in_transaction(transaction):
        # READ FIRST
        user_doc = user_ref.get(transaction=transaction)
        text_doc = text_ref.get(transaction=transaction)
        daily_doc = daily_ref.get(transaction=transaction)
        
        user_data = user_doc.to_dict() if user_doc.exists else None
        text_data = text_doc.to_dict() if text_doc.exists else None
        
        # CALCULATE
        if text_data:
            recording_count = text_data.get("recording_count", 0)
            skip_count = text_data.get("skip_count", 0)
            new_skip_count = skip_count + 1
            difficulty_score = new_skip_count / (recording_count + new_skip_count) if (recording_count + new_skip_count) > 0 else 0
        
        # WRITE
        if user_data:
            skipped_ids = user_data.get("skipped_text_ids", [])
            if text_id not in skipped_ids:
                skipped_ids.append(text_id)
                transaction.update(user_ref, {
                    "skipped_text_ids": skipped_ids,
                    "stats.total_skips": firestore.Increment(1)
                })
        
        if text_data:
            transaction.update(text_ref, {
                "skip_count": firestore.Increment(1),
                "difficulty_score": difficulty_score
            })
        
        if daily_doc.exists:
            transaction.update(daily_ref, {
                "skips_count": firestore.Increment(1)
            })
    
    try:
        transaction = firestore_client.transaction()
        update_skip_in_transaction(transaction)
    except Exception as e:
        logger.error(f"❌ Skip transaction failed: {e}", exc_info=True)
        raise

# -----------------------------------
# Text Assignment (Optimized)
# -----------------------------------
def get_next_text_for_user(user_email: str) -> Optional[Tuple[str, str]]:
    """
    Get next text for user - prioritizes texts with lowest recording_count
    and excludes skipped texts from user's profile.
    
    Returns: (text_id, text) or None
    """
    logger.info(f"Finding next text for user: {user_email}")
    
    # Get user's skipped texts
    user_ref = firestore_client.collection("users").document(user_email)
    user_doc = user_ref.get()
    skipped_ids = []
    last_assigned_id = None
    
    if user_doc.exists:
        user_data = user_doc.to_dict()
        skipped_ids = user_data.get("skipped_text_ids", [])
        last_assigned_id = user_data.get("last_assigned_text_id")
    
    # Query texts ordered by recording_count (ascending) - prioritize least recorded
    batch_size = 50
    texts_query = (
        firestore_client.collection("texts")
        .order_by("recording_count")
        .limit(batch_size)
    )
    
    for doc in texts_query.stream():
        text_id = doc.id
        text_data = doc.to_dict()
        text = text_data.get("text", "").strip()
        
        if not text:
            continue
        
        # Skip if in user's skip list or was just assigned
        if text_id in skipped_ids or text_id == last_assigned_id:
            continue
        
        # Update user's last assigned
        user_ref.update({
            "last_assigned_text_id": text_id,
            "last_assigned_at": firestore.SERVER_TIMESTAMP
        })
        
        logger.info(f"Assigned text_id={text_id} to user={user_email}")
        return (text_id, text)
    
    logger.info(f"No available texts for user={user_email}")
    return None

# -----------------------------------
# Search
# -----------------------------------
def search_recordings_by_text(query_text: str):
    """Search recordings by transcript text."""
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

# -----------------------------------
# Text Management
# -----------------------------------
def add_text_entries(text_list: list[str]):
    """Add multiple text entries with initial stats."""
    logger.info(f"Adding {len(text_list)} text entries to Firestore")
    texts_ref = firestore_client.collection("texts")
    
    for t in text_list:
        t = t.strip()
        if not t:
            continue
        
        # Check if exists
        existing = texts_ref.where("text", "==", t).limit(1).stream()
        if next(existing, None):
            logger.debug(f"Skipped duplicate text: {t}")
            continue
        
        # Add with initial stats
        texts_ref.add({
            "text": t,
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
        logger.debug(f"Added text: {t}")

# -----------------------------------
# Stats & Progress
# -----------------------------------
def get_recording_progress():
    """Get overall recording progress."""
    logger.debug("Calculating recording progress")
    
    texts_ref = firestore_client.collection("texts")
    all_docs = list(texts_ref.stream())
    
    total = len(all_docs)
    total_recordings = sum(d.to_dict().get("recording_count", 0) for d in all_docs)
    texts_with_recordings = sum(1 for d in all_docs if d.to_dict().get("recording_count", 0) > 0)
    
    progress = {
        "total": total,
        "recorded": texts_with_recordings,
        "pending": total - texts_with_recordings,
        "total_recordings": total_recordings,
        "percent": (texts_with_recordings / total * 100) if total > 0 else 0,
    }
    logger.info(f"Recording progress: {progress}")
    return progress

def get_comprehensive_stats():
    """Get comprehensive stats from all collections."""
    stats = {}
    
    # Get text stats
    texts_ref = firestore_client.collection("texts")
    text_docs = list(texts_ref.stream())
    
    total_texts = len(text_docs)
    total_recordings = sum(d.to_dict().get("recording_count", 0) for d in text_docs)
    texts_recorded = sum(1 for d in text_docs if d.to_dict().get("recording_count", 0) > 0)
    
    stats["total_texts"] = total_texts
    stats["total_unique_names"] = total_texts
    stats["total_recordings"] = total_recordings
    stats["pending_count"] = total_texts - texts_recorded
    
    # Get user stats
    users_ref = firestore_client.collection("users")
    user_docs = list(users_ref.stream())
    
    stats["total_contributors"] = len(user_docs)
    
    contributor_list = []
    for doc in user_docs:
        user_data = doc.to_dict()
        user_stats = user_data.get("stats", {})
        contributor_list.append({
            "email": user_data.get("email", "(unknown)"),
            "total_recordings": user_stats.get("total_recordings", 0),
            "unique_names_recorded": user_stats.get("unique_texts_recorded", 0)
        })
    
    contributor_list.sort(key=lambda x: x["total_recordings"], reverse=True)
    stats["contributors"] = contributor_list
    
    # Calculate coverage
    if total_texts > 0:
        coverage = (texts_recorded / total_texts) * 100
        stats["coverage_percent"] = round(coverage, 2)
    else:
        stats["coverage_percent"] = 0
    
    # Get daily trend from daily_stats collection
    daily_trend = []
    today = datetime.now(timezone.utc).date()
    
    from datetime import timedelta
    for i in range(30):
        date_str = (today - timedelta(days=29-i)).strftime("%Y-%m-%d")
        daily_ref = firestore_client.collection("daily_stats").document(date_str)
        daily_doc = daily_ref.get()
        
        if daily_doc.exists:
            daily_data = daily_doc.to_dict()
            daily_trend.append({
                "date": date_str,
                "count": daily_data.get("recordings_count", 0)
            })
        else:
            daily_trend.append({
                "date": date_str,
                "count": 0
            })
    
    stats["daily_trend"] = daily_trend
    
    return stats
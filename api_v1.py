import os
from datetime import datetime
from functools import wraps
from flask import Blueprint, current_app, jsonify, request, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from config import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    DESCRIPTION_SIMILARITY_THRESHOLD,
    IMAGE_SIMILARITY_THRESHOLD,
    METADATA_SIMILARITY_THRESHOLD,
)
from models import AppSettings, ChatMessage, ClaimRequest, Conversation, Item, Notification, User, db
from services import (
    ITEM_TYPES,
    allowed_file,
    delete_item_image,
    find_matching_found_items,
    find_matching_lost_items,
    generate_description_gemini,
    get_or_create_google_user,
    item_to_dict,
    save_found_image,
    save_uploaded_image,
    verify_google_id_token,
)

api_v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")

TOKEN_SALT = "findit-admin-auth-v1"
TOKEN_MAX_AGE_SECONDS = 86400  # 24 hours


def _get_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=TOKEN_SALT)


def _generate_admin_token(username):
    return _get_serializer().dumps({"username": username, "role": "admin"})


def _verify_admin_token(token):
    try:
        data = _get_serializer().loads(token, max_age=TOKEN_MAX_AGE_SECONDS)
        return data.get("role") == "admin"
    except (BadSignature, SignatureExpired):
        return False


def _verify_user_token(token):
    try:
        data = _get_serializer().loads(token, max_age=TOKEN_MAX_AGE_SECONDS)
        if data.get("role") == "user" and data.get("user_id"):
            return data["user_id"]
        return None
    except (BadSignature, SignatureExpired):
        return None


def _parse_optional_float(raw):
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _get_optional_user():
    """Returns the authenticated User if a valid Bearer token is provided, else None."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header.split(" ", 1)[1].strip()
    user_id = _verify_user_token(token) if token else None
    return db.session.get(User, user_id) if user_id else None


def api_user_required(f):
    """Protects JSON user endpoints using Bearer token authentication."""

    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Missing or invalid Authorization header."}), 401
        token = auth_header.split(" ", 1)[1].strip()
        user_id = _verify_user_token(token) if token else None
        if not user_id:
            return jsonify({"error": "Invalid or expired user token."}), 401
        user = db.session.get(User, user_id)
        if not user:
            return jsonify({"error": "User not found."}), 401
        return f(user, *args, **kwargs)

    return decorated


def api_admin_required(f):
    """Protects JSON admin endpoints using Bearer token authentication."""

    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Missing or invalid Authorization header."}), 401
        token = auth_header.split(" ", 1)[1].strip()
        if not token or not _verify_admin_token(token):
            return jsonify({"error": "Invalid or expired admin token."}), 401
        return f(*args, **kwargs)

    return decorated


def _build_image_url(filename):
    if not filename:
        return None
    if filename.startswith(("http://", "https://")):
        return filename
    return url_for("uploaded_file", filename=filename, _external=True)


def _get_app_settings():
    settings = db.session.get(AppSettings, 1)
    if not settings:
        settings = AppSettings(id=1, allow_direct_contact=True, allow_direct_chat=True)
        db.session.add(settings)
        db.session.commit()
    return settings


@api_v1.route("/health", methods=["GET"])
def health():
    """Lightweight health and configuration endpoint (also wakes Render cold starts)."""
    return jsonify({
        "status": "ok",
        "service": "lost-and-found-api",
        "item_types": ITEM_TYPES,
        "thresholds": {
            "metadata": METADATA_SIMILARITY_THRESHOLD,
            "description": DESCRIPTION_SIMILARITY_THRESHOLD,
            "image": IMAGE_SIMILARITY_THRESHOLD,
        },
        "settings": _get_app_settings().to_dict(),
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }), 200


@api_v1.route("/items", methods=["GET"])
def list_items():
    """Lists reported items with optional status/item_type filters and pagination."""
    status = request.args.get("status", "").strip().lower()
    item_type = request.args.get("item_type", "").strip()
    limit = min(max(request.args.get("limit", default=50, type=int), 1), 100)
    offset = max(request.args.get("offset", default=0, type=int), 0)

    query = Item.query
    if status in ("lost", "found"):
        query = query.filter_by(status=status)
    if item_type:
        query = query.filter(Item.item_type.ilike(item_type))

    total = query.count()
    items = query.order_by(Item.timestamp.desc()).offset(offset).limit(limit).all()

    return jsonify({
        "items": [item_to_dict(item, _build_image_url(item.image_filename)) for item in items],
        "total": total,
        "limit": limit,
        "offset": offset,
    }), 200


@api_v1.route("/items/<int:item_id>", methods=["GET"])
def get_item(item_id):
    """Fetches a single item by ID."""
    item = db.session.get(Item, item_id)
    if not item:
        return jsonify({"error": f"Item {item_id} not found."}), 404
    return jsonify({"item": item_to_dict(item, _build_image_url(item.image_filename))}), 200


@api_v1.route("/report-found", methods=["POST"])
def report_found():
    """Creates a new found-item report from multipart/form-data."""
    if "item_image" not in request.files:
        return jsonify({"error": "No 'item_image' file provided."}), 400
    file = request.files["item_image"]
    if not file or not file.filename:
        return jsonify({"error": "No image selected for uploading."}), 400

    allowed_exts = current_app.config["ALLOWED_EXTENSIONS"]
    if not allowed_file(file.filename, allowed_exts):
        return jsonify({"error": "Invalid file type. Allowed types: png, jpg, jpeg, gif."}), 400

    item_type = (request.form.get("item_type") or "").strip()
    location = (request.form.get("location") or "").strip()
    contact_info = (request.form.get("contact_info") or "").strip()
    color = (request.form.get("color") or "").strip() or None
    brand = (request.form.get("brand") or "").strip() or None
    user_description = (request.form.get("description") or "").strip()
    latitude = _parse_optional_float(request.form.get("latitude"))
    longitude = _parse_optional_float(request.form.get("longitude"))

    if not all([item_type, location, contact_info]):
        return jsonify({"error": "item_type, location, and contact_info are required."}), 400

    filepath = None
    stored_ref = None
    is_temp_local = False
    try:
        upload_folder = current_app.config["UPLOAD_FOLDER"]
        stored_ref, filepath, is_temp_local = save_found_image(file, upload_folder)

        ai_description = generate_description_gemini(filepath)
        ai_warning = None
        if ai_description.startswith("Error:"):
            ai_warning = ai_description
            ai_description = "AI description generation failed."

        if user_description:
            if ai_description == "AI description generation failed.":
                ai_description = user_description
            else:
                ai_description = f"{ai_description}\n\nFinder notes: {user_description}"

        current_user = _get_optional_user()
        new_item = Item(
            status="found",
            item_type=item_type,
            color=color,
            brand=brand,
            location=location,
            image_filename=stored_ref,
            ai_description=ai_description,
            contact_info=contact_info,
            user_id=current_user.id if current_user else None,
            latitude=latitude,
            longitude=longitude,
        )
        db.session.add(new_item)
        db.session.commit()

        # Check if this newly found item matches any previously reported lost items
        found_item_details = {
            "item_type": item_type.lower(),
            "color": (color or "").lower(),
            "brand": (brand or "").lower(),
            "location": location.lower(),
            "ai_description": ai_description,
            "image_path": filepath,
        }
        lost_matches = find_matching_lost_items(found_item_details, upload_folder)
        serialized_lost_matches = []
        item_label = f"{brand} {item_type}".strip() if brand else item_type

        for m in lost_matches:
            lost_item = m["matched_item"]
            serialized_lost_matches.append({
                "confidence": m["confidence"],
                "scores": m["scores"],
                "item": item_to_dict(
                    lost_item,
                    _build_image_url(lost_item.image_filename),
                ),
            })
            if lost_item.user_id:
                confidence_pct = round(m["confidence"] * 100)
                notif = Notification(
                    user_id=lost_item.user_id,
                    found_item_id=new_item.id,
                    lost_item_id=lost_item.id,
                    title=f"Possible Match Found: {item_label}",
                    message=(
                        f"Great news! A {item_label} matching your lost report was just "
                        f"found near {location} ({confidence_pct}% match). "
                        f"Tap to view details and contact the finder."
                    ),
                    confidence=m["confidence"],
                )
                db.session.add(notif)

        if lost_matches:
            db.session.commit()

        return jsonify({
            "message": "Found item reported successfully.",
            "ai_warning": ai_warning,
            "item": item_to_dict(new_item, _build_image_url(new_item.image_filename)),
            "lost_match_count": len(serialized_lost_matches),
            "lost_matches": serialized_lost_matches,
        }), 201
    except Exception as e:
        db.session.rollback()
        if stored_ref:
            delete_item_image(stored_ref, current_app.config["UPLOAD_FOLDER"])
        return jsonify({"error": f"Failed to report found item: {e}"}), 500
    finally:
        if is_temp_local and filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                pass


@api_v1.route("/search-lost", methods=["POST"])
def search_lost():
    """Searches for matching found items using the 3-tier AI pipeline."""
    if "item_image" not in request.files:
        return jsonify({"error": "No 'item_image' file provided."}), 400
    file = request.files["item_image"]
    if not file or not file.filename:
        return jsonify({"error": "No image selected for searching."}), 400

    allowed_exts = current_app.config["ALLOWED_EXTENSIONS"]
    if not allowed_file(file.filename, allowed_exts):
        return jsonify({"error": "Invalid file type. Allowed types: png, jpg, jpeg, gif."}), 400

    item_type = (request.form.get("item_type") or "").strip()
    location = (request.form.get("location") or "").strip()
    color = (request.form.get("color") or "").strip().lower()
    brand = (request.form.get("brand") or "").strip().lower()
    user_description = (request.form.get("description") or "").strip()
    latitude = _parse_optional_float(request.form.get("latitude"))
    longitude = _parse_optional_float(request.form.get("longitude"))
    current_user = _get_optional_user()
    contact_info = (request.form.get("contact_info") or "").strip()
    if not contact_info and current_user:
        contact_info = (current_user.phone or current_user.email or "").strip()
    if not contact_info:
        contact_info = "Not provided"

    if not all([item_type, location]):
        return jsonify({"error": "item_type and location are required."}), 400

    search_filepath = None
    stored_ref = None
    is_temp_local = False
    try:
        upload_folder = current_app.config["UPLOAD_FOLDER"]
        stored_ref, search_filepath, is_temp_local = save_found_image(file, upload_folder, prefix="lost")
        lost_ai_description = generate_description_gemini(search_filepath)
        ai_warning = None
        if lost_ai_description.startswith("Error:"):
            ai_warning = lost_ai_description
            lost_ai_description = ""

        if user_description:
            lost_ai_description = (
                f"{lost_ai_description}\nUser notes: {user_description}".strip()
                if lost_ai_description
                else user_description
            )

        lost_item = Item(
            status="lost",
            item_type=item_type,
            color=color or None,
            brand=brand or None,
            location=location,
            image_filename=stored_ref,
            ai_description=lost_ai_description or None,
            contact_info=contact_info,
            user_id=current_user.id if current_user else None,
            latitude=latitude,
            longitude=longitude,
        )
        db.session.add(lost_item)
        db.session.commit()

        lost_item_details = {
            "item_type": item_type.lower(),
            "color": color,
            "brand": brand,
            "location": location.lower(),
            "ai_description": lost_ai_description,
            "image_path": search_filepath,
        }

        matches = find_matching_found_items(lost_item_details, upload_folder)

        serialized_matches = [
            {
                "confidence": m["confidence"],
                "scores": m["scores"],
                "item": item_to_dict(
                    m["found_item"],
                    _build_image_url(m["found_item"].image_filename),
                ),
            }
            for m in matches
        ]

        return jsonify({
            "search_description": lost_ai_description or "N/A",
            "ai_warning": ai_warning,
            "match_count": len(serialized_matches),
            "matches": serialized_matches,
            "lost_item": item_to_dict(lost_item, _build_image_url(lost_item.image_filename)),
        }), 200
    except Exception as e:
        db.session.rollback()
        if stored_ref:
            delete_item_image(stored_ref, current_app.config["UPLOAD_FOLDER"])
        return jsonify({"error": f"Search failed: {e}"}), 500
    finally:
        if is_temp_local and search_filepath and os.path.exists(search_filepath):
            try:
                os.remove(search_filepath)
            except OSError:
                pass


@api_v1.route("/auth/register", methods=["POST"])
def user_register():
    """Registers a new user account and returns a signed Bearer token."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not name or not email or not password:
        return jsonify({"error": "Name, email, and password are required."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if User.query.filter_by(email=email).first():
        return jsonify({"error": "An account with this email already exists."}), 409

    user = User(
        name=name,
        email=email,
        password_hash=generate_password_hash(password),
    )
    db.session.add(user)
    db.session.commit()

    token = _get_serializer().dumps({"user_id": user.id, "email": user.email, "role": "user"})
    return jsonify({
        "token": token,
        "expires_in": TOKEN_MAX_AGE_SECONDS,
        "user": user.to_dict(),
    }), 201


@api_v1.route("/auth/login", methods=["POST"])
def user_login():
    """Authenticates a user account and returns a signed Bearer token."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    user = User.query.filter_by(email=email).first()
    if not user or not check_password_hash(user.password_hash, password):
        return jsonify({"error": "Invalid email or password."}), 401

    token = _get_serializer().dumps({"user_id": user.id, "email": user.email, "role": "user"})
    return jsonify({
        "token": token,
        "expires_in": TOKEN_MAX_AGE_SECONDS,
        "user": user.to_dict(),
    }), 200


@api_v1.route("/auth/google", methods=["POST"])
def user_google_login():
    """Verifies a Google ID token from Android/Web and returns a signed Bearer token."""
    data = request.get_json(silent=True) or {}
    id_token_str = (data.get("id_token") or "").strip()
    if not id_token_str:
        return jsonify({"error": "id_token is required."}), 400

    idinfo = verify_google_id_token(id_token_str)
    if not idinfo:
        return jsonify({"error": "Invalid or unverified Google ID token."}), 401

    user = get_or_create_google_user(idinfo)
    token = _get_serializer().dumps({"user_id": user.id, "email": user.email, "role": "user"})
    return jsonify({
        "token": token,
        "expires_in": TOKEN_MAX_AGE_SECONDS,
        "user": user.to_dict(),
    }), 200


@api_v1.route("/auth/profile", methods=["GET", "PUT"])
@api_user_required
def user_profile_api(user):
    """Fetches or updates the signed-in user's private profile details."""
    if request.method == "GET":
        return jsonify({"user": user.to_dict()}), 200

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    address = (data.get("address") or "").strip()
    city = (data.get("city") or "").strip() or None
    alternate_contact = (data.get("alternate_contact") or "").strip() or None

    if not name or not phone or not address:
        return jsonify({"error": "Name, mobile number, and stay address are required."}), 400

    user.name = name
    user.phone = phone
    user.address = address
    user.city = city
    user.alternate_contact = alternate_contact
    db.session.commit()

    return jsonify({
        "message": "Your profile has been saved securely.",
        "user": user.to_dict(),
    }), 200


@api_v1.route("/admin/login", methods=["POST"])
def admin_login():
    """Authenticates admin credentials and returns a signed Bearer token."""
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
        return jsonify({
            "token": _generate_admin_token(username),
            "expires_in": TOKEN_MAX_AGE_SECONDS,
        }), 200
    return jsonify({"error": "Invalid username or password."}), 401


@api_v1.route("/admin/items/<int:item_id>", methods=["DELETE"])
@api_admin_required
def admin_delete_item(item_id):
    """Deletes a single item and its uploaded image."""
    item = db.session.get(Item, item_id)
    if not item:
        return jsonify({"error": f"Item {item_id} not found."}), 404

    try:
        delete_item_image(item.image_filename, current_app.config["UPLOAD_FOLDER"])
        Notification.query.filter(
            (Notification.found_item_id == item.id) | (Notification.lost_item_id == item.id)
        ).delete(synchronize_session=False)
        conv_ids = [c.id for c in Conversation.query.filter_by(item_id=item.id).all()]
        if conv_ids:
            ChatMessage.query.filter(ChatMessage.conversation_id.in_(conv_ids)).delete(
                synchronize_session=False
            )
            Conversation.query.filter(Conversation.id.in_(conv_ids)).delete(
                synchronize_session=False
            )
        ClaimRequest.query.filter_by(item_id=item.id).delete(synchronize_session=False)
        db.session.delete(item)
        db.session.commit()
        return jsonify({"message": f"Item #{item_id} deleted successfully."}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": f"Error deleting item #{item_id}: {e}"}), 500


@api_v1.route("/admin/clear-all", methods=["POST"])
@api_admin_required
def admin_clear_all():
    """Deletes all items and their uploaded images."""
    try:
        items = Item.query.all()
        deleted_files_count = 0
        upload_folder = current_app.config["UPLOAD_FOLDER"]

        for item in items:
            if delete_item_image(item.image_filename, upload_folder):
                deleted_files_count += 1

        ClaimRequest.query.delete()
        ChatMessage.query.delete()
        Conversation.query.delete()
        Notification.query.delete()
        num_deleted = Item.query.delete()
        db.session.commit()
        return jsonify({
            "message": f"Cleared {num_deleted} items and {deleted_files_count} images.",
            "deleted_items": num_deleted,
            "deleted_files": deleted_files_count,
        }), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": f"Error clearing database: {e}"}), 500


@api_v1.route("/notifications", methods=["GET"])
@api_user_required
def list_notifications(user):
    """Returns match notifications for the authenticated user, newest first."""
    notifs = (
        Notification.query.filter_by(user_id=user.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(50)
        .all()
    )
    found_ids = {n.found_item_id for n in notifs if n.found_item_id}
    found_map = {}
    if found_ids:
        for item in Item.query.filter(Item.id.in_(found_ids)).all():
            found_map[item.id] = item_to_dict(item, _build_image_url(item.image_filename))

    serialized = [n.to_dict(found_item=found_map.get(n.found_item_id)) for n in notifs]
    unread_count = sum(1 for n in notifs if not n.is_read)
    return jsonify({
        "notifications": serialized,
        "unread_count": unread_count,
    }), 200


@api_v1.route("/notifications/<int:notif_id>/read", methods=["POST"])
@api_user_required
def mark_notification_read(user, notif_id):
    """Marks a single notification as read for the authenticated user."""
    notif = Notification.query.filter_by(id=notif_id, user_id=user.id).first()
    if not notif:
        return jsonify({"error": "Notification not found."}), 404
    notif.is_read = True
    db.session.commit()
    return jsonify({"message": "Notification marked as read."}), 200


@api_v1.route("/notifications/read-all", methods=["POST"])
@api_user_required
def mark_all_notifications_read(user):
    """Marks all notifications as read for the authenticated user."""
    Notification.query.filter_by(user_id=user.id, is_read=False).update({"is_read": True})
    db.session.commit()
    return jsonify({"message": "All notifications marked as read."}), 200


@api_v1.route("/my-items", methods=["GET"])
@api_user_required
def list_my_items(user):
    """Returns lost and found items reported by the authenticated user, newest first."""
    status = request.args.get("status", "").strip().lower()
    query = Item.query.filter_by(user_id=user.id)
    if status in ("lost", "found"):
        query = query.filter(Item.status == status)
    items = query.order_by(Item.timestamp.desc(), Item.id.desc()).limit(100).all()
    serialized = [item_to_dict(item, _build_image_url(item.image_filename)) for item in items]
    return jsonify({
        "items": serialized,
        "total": len(serialized),
        "limit": 100,
        "offset": 0,
    }), 200


def _serialize_conversation(conv, current_user):
    other_id = conv.owner_user_id if conv.starter_user_id == current_user.id else conv.starter_user_id
    other_user = db.session.get(User, other_id)
    item = db.session.get(Item, conv.item_id)
    last_msg = (
        ChatMessage.query.filter_by(conversation_id=conv.id)
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .first()
    )
    unread_count = ChatMessage.query.filter(
        ChatMessage.conversation_id == conv.id,
        ChatMessage.sender_id != current_user.id,
        ChatMessage.is_read == False,  # noqa: E712
    ).count()
    return {
        "id": conv.id,
        "item_id": conv.item_id,
        "other_user": {
            "id": other_user.id,
            "name": other_user.name,
            "avatar_url": other_user.avatar_url,
        } if other_user else None,
        "item": item_to_dict(item, _build_image_url(item.image_filename)) if item else None,
        "last_message": last_msg.to_dict() if last_msg else None,
        "unread_count": unread_count,
        "updated_at": conv.updated_at.isoformat() + "Z" if conv.updated_at else None,
    }


@api_v1.route("/conversations", methods=["POST"])
@api_user_required
def start_or_get_conversation(user):
    """Creates or returns an existing 1-to-1 conversation for an item."""
    data = request.get_json(silent=True) or {}
    item_id = data.get("item_id")
    if item_id is None:
        return jsonify({"error": "item_id is required."}), 400
    try:
        item_id = int(item_id)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid item_id."}), 400

    item = db.session.get(Item, item_id)
    if not item:
        return jsonify({"error": "Item not found."}), 404
    if item.user_id is None:
        return jsonify({"error": "This reporter doesn't have an in-app chat account—use Contact instead."}), 400
    if item.user_id == user.id:
        return jsonify({"error": "You cannot start a chat about your own item."}), 400

    conv = Conversation.query.filter_by(item_id=item.id, starter_user_id=user.id).first()
    created = False
    if not conv:
        conv = Conversation(
            item_id=item.id,
            starter_user_id=user.id,
            owner_user_id=item.user_id,
        )
        db.session.add(conv)
        db.session.commit()
        created = True

    return jsonify({"conversation": _serialize_conversation(conv, user)}), 201 if created else 200


@api_v1.route("/conversations", methods=["GET"])
@api_user_required
def list_conversations(user):
    """Lists conversations involving the authenticated user, sorted by updated_at DESC."""
    convs = (
        Conversation.query.filter(
            (Conversation.starter_user_id == user.id) | (Conversation.owner_user_id == user.id)
        )
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .all()
    )
    return jsonify({
        "conversations": [_serialize_conversation(c, user) for c in convs],
    }), 200


@api_v1.route("/conversations/<int:conv_id>/messages", methods=["GET"])
@api_user_required
def get_conversation_messages(user, conv_id):
    """Returns chronological messages for a conversation and marks incoming messages as read."""
    conv = db.session.get(Conversation, conv_id)
    if not conv:
        return jsonify({"error": "Conversation not found."}), 404
    if user.id not in (conv.starter_user_id, conv.owner_user_id):
        return jsonify({"error": "Access denied."}), 403

    ChatMessage.query.filter(
        ChatMessage.conversation_id == conv.id,
        ChatMessage.sender_id != user.id,
        ChatMessage.is_read == False,  # noqa: E712
    ).update({"is_read": True}, synchronize_session=False)
    db.session.commit()

    messages = (
        ChatMessage.query.filter_by(conversation_id=conv.id)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        .all()
    )
    return jsonify({
        "conversation": _serialize_conversation(conv, user),
        "messages": [m.to_dict() for m in messages],
    }), 200


@api_v1.route("/conversations/<int:conv_id>/messages", methods=["POST"])
@api_user_required
def send_conversation_message(user, conv_id):
    """Sends a new message in a conversation and bumps updated_at."""
    conv = db.session.get(Conversation, conv_id)
    if not conv:
        return jsonify({"error": "Conversation not found."}), 404
    if user.id not in (conv.starter_user_id, conv.owner_user_id):
        return jsonify({"error": "Access denied."}), 403

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Message body cannot be empty."}), 400

    msg = ChatMessage(
        conversation_id=conv.id,
        sender_id=user.id,
        body=body,
    )
    conv.updated_at = datetime.utcnow()
    db.session.add(msg)
    db.session.commit()

    return jsonify({"message": msg.to_dict()}), 201


def _serialize_claim(claim):
    item = db.session.get(Item, claim.item_id)
    claimant = db.session.get(User, claim.claimant_user_id)
    return {
        "id": claim.id,
        "item_id": claim.item_id,
        "proof_note": claim.proof_note,
        "status": claim.status,
        "admin_note": claim.admin_note,
        "created_at": claim.created_at.isoformat() + "Z" if claim.created_at else None,
        "item": item_to_dict(item, _build_image_url(item.image_filename)) if item else None,
        "claimant": {
            "id": claimant.id,
            "name": claimant.name,
            "email": claimant.email,
            "phone": claimant.phone,
        } if claimant else None,
    }


@api_v1.route("/settings", methods=["GET"])
def get_public_settings():
    """Returns global admin-controlled item interaction settings."""
    return jsonify(_get_app_settings().to_dict()), 200


@api_v1.route("/admin/settings", methods=["PUT"])
@api_admin_required
def update_admin_settings():
    """Updates global item interaction switches (Direct Contact & Direct Chat)."""
    data = request.get_json(silent=True) or {}
    settings = _get_app_settings()
    if "allow_direct_contact" in data:
        settings.allow_direct_contact = bool(data["allow_direct_contact"])
    if "allow_direct_chat" in data:
        settings.allow_direct_chat = bool(data["allow_direct_chat"])
    settings.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify(settings.to_dict()), 200


@api_v1.route("/items/<int:item_id>/claim", methods=["POST"])
@api_user_required
def submit_item_claim(user, item_id):
    """Submits a product claim to the Admin for verification (always active)."""
    item = db.session.get(Item, item_id)
    if not item:
        return jsonify({"error": "Item not found."}), 404
    if item.user_id is not None and item.user_id == user.id:
        return jsonify({"error": "You cannot claim your own reported item."}), 400

    data = request.get_json(silent=True) or {}
    proof_note = (data.get("proof_note") or "").strip()
    if not proof_note:
        return jsonify({"error": "Please provide identifying details to verify your claim."}), 400

    existing = ClaimRequest.query.filter_by(
        item_id=item.id,
        claimant_user_id=user.id,
        status="pending",
    ).first()
    if existing:
        return jsonify({"error": "You already have a pending claim for this item."}), 409

    claim = ClaimRequest(
        item_id=item.id,
        claimant_user_id=user.id,
        proof_note=proof_note,
        status="pending",
    )
    db.session.add(claim)
    db.session.commit()
    return jsonify({
        "message": "Claim submitted to Admin for verification.",
        "claim": _serialize_claim(claim),
    }), 201


@api_v1.route("/admin/claims", methods=["GET"])
@api_admin_required
def admin_list_claims():
    """Lists all product claims newest first for Admin review."""
    claims = ClaimRequest.query.order_by(ClaimRequest.created_at.desc(), ClaimRequest.id.desc()).all()
    return jsonify({"claims": [_serialize_claim(c) for c in claims]}), 200


@api_v1.route("/admin/claims/<int:claim_id>/decision", methods=["POST"])
@api_admin_required
def admin_decide_claim(claim_id):
    """Approves or rejects a claim and notifies the claimant."""
    claim = db.session.get(ClaimRequest, claim_id)
    if not claim:
        return jsonify({"error": "Claim not found."}), 404

    data = request.get_json(silent=True) or {}
    decision = (data.get("decision") or "").strip().lower()
    if decision not in ("approved", "rejected"):
        return jsonify({"error": "Decision must be 'approved' or 'rejected'."}), 400

    admin_note = (data.get("admin_note") or "").strip() or None
    claim.status = decision
    claim.admin_note = admin_note
    claim.updated_at = datetime.utcnow()

    item = db.session.get(Item, claim.item_id)
    item_label = f"{item.item_type} ({item.reference_id or f'#{item.id}'})" if item else f"Item #{claim.item_id}"
    notif = Notification(
        user_id=claim.claimant_user_id,
        found_item_id=item.id if item else None,
        title=f"Claim {decision.capitalize()}: {item_label}",
        message=admin_note or f"Your claim for {item_label} was {decision} by the admin.",
    )
    db.session.add(notif)
    db.session.commit()

    return jsonify({
        "message": f"Claim #{claim.id} {decision}.",
        "claim": _serialize_claim(claim),
    }), 200

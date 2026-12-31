"""Community board: language check, image pipeline, permissions, API,
moderation and retention."""

import io
import json
from datetime import datetime, timedelta

import pytest
from PIL import Image
from sqlalchemy import text
from werkzeug.security import generate_password_hash

from database import db
from database.models import (
    ActiveSession,
    CommunityComment,
    CommunityImage,
    CommunityMention,
    CommunityNotification,
    CommunityPost,
    CommunityReport,
    CommunityVote,
    User,
)
from services import community_media, community_retention, community_search
from services import community_service as cs
from services.community_media import ImageRejected, process_image
from utils.display_name_rules import is_reserved_display_name
from utils.language_check import check_english


# ── Helpers ──────────────────────────────────────────────────────────────────

def make_user(email, *, name="Player One", admin=False, age_days=30, verified=True, **extra):
    user = User(id=email, password_hash=generate_password_hash("Password123!"), display_name=name,
                is_admin=admin, is_banned=False, force_password_reset=False, email_verified=verified,
                created_at=datetime.utcnow() - timedelta(days=age_days), **extra)
    db.session.add(user)
    db.session.commit()
    return user


def login(client, user):
    token = f"tok-{user.id}"
    ActiveSession.query.filter_by(session_token=token).delete()
    db.session.add(ActiveSession(session_token=token, user_id=user.id, ip_address="127.0.0.1", user_agent="pytest",
                                 login_at=datetime.utcnow(), last_active=datetime.utcnow()))
    db.session.commit()
    with client.session_transaction() as sess:
        sess["_user_id"] = user.id
        sess["_fresh"] = True
        sess["session_token"] = token
    return client


class _FreshUserClient:
    """The app fixture holds one app context open for the whole test, and
    Flask reuses it for every request, so flask-login's cached ``g._login_user``
    would leak from one client to the next. Drop it before each request."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if name in ("get", "post", "patch", "delete", "put", "open"):
            def call(*args, **kwargs):
                from flask import g
                g.pop("_login_user", None)
                return attr(*args, **kwargs)
            return call
        return attr


def as_user(app, user):
    return _FreshUserClient(login(app.test_client(), user))


QUESTION = {"flair": "question", "title": "How do I enable rain in a T20 match?",
            "body": "I want to simulate a rain-affected game with DLS but I cannot find the setting."}
BUG = {"flair": "bug", "title": "Scorecard shows the wrong bowler after rain",
       "steps": ["Start a T20 match with rain enabled", "Simulate to the 12th over", "Open the scorecard"],
       "expected": "The bowler of the last over is listed", "actual": "A bowler who did not bowl is listed",
       "match_format": "T20", "body": ""}


def jpeg_bytes(w=800, h=600, exif=None):
    im = Image.new("RGB", (w, h), (30, 120, 200))
    buf = io.BytesIO()
    kw = {"exif": exif.tobytes()} if exif is not None else {}
    im.save(buf, "JPEG", quality=90, **kw)
    return buf.getvalue()


@pytest.fixture
def media_dir(app, tmp_path):
    app.config["COMMUNITY_MEDIA_DIR"] = str(tmp_path / "media")
    app.config["COMMUNITY_MIN_FREE_BYTES"] = 0
    return tmp_path / "media"


@pytest.fixture
def fts(app):
    with db.engine.begin() as conn:
        community_search.ensure_fts(conn)
    yield
    with db.engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS community_posts_fts"))


@pytest.fixture
def alice(app):
    return make_user("alice@example.com", name="Alice")


@pytest.fixture
def bob(app):
    return make_user("bob@example.com", name="Bob")


@pytest.fixture
def boss(app):
    return make_user("boss@example.com", name="Boss", admin=True)


def create(app, user, payload=None, **overrides):
    client = as_user(app, user)
    resp = client.post("/api/community/posts", json={**(payload or QUESTION), **overrides})
    return resp


# ── Language check ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "The match crashed after the 15th over when I clicked next ball.",
    "Kohli got out LBW but the scorecard showed caught by Starc at Wankhede.",
    "pls fix the powerplay bug, dont know why it happens",
    "Error: `KeyError: 'batting_rating'` shows on /match/setup when I pick FC",
    "App crashes",
])
def test_english_accepted(text):
    assert check_english(text).ok


@pytest.mark.parametrize("text,reason", [
    ("bhai match nahi chal raha hai, kya karu", "vocabulary"),
    ("Bhai Match Nahi Chal Raha Hai Kya Karu", "vocabulary"),
    ("BHAI MATCH NAHI CHAL RAHA", "vocabulary"),
    ("मैच नहीं चल रहा है भाई", "script"),
    ("మ్యాచ్ పని చేయడం లేదు", "script"),
    ("La app no funciona cuando juego el partido", "vocabulary"),
])
def test_non_english_rejected(text, reason):
    result = check_english(text)
    assert not result.ok
    assert result.reason == reason
    assert result.message()


def test_lowercase_player_names_accepted_via_extra_words():
    assert not check_english("kohli bumrah jadeja pant").ok
    assert check_english("kohli bumrah jadeja pant", extra_words={"kohli", "bumrah", "jadeja", "pant"}).ok


@pytest.mark.parametrize("name,reserved", [
    ("Admin", True), ("S1mCricketX Official", True), ("@dm1n", True), ("Moderator Joe", True),
    ("CSKSupporter", False), ("Virat Fan", False),
])
def test_reserved_display_names(name, reserved):
    assert is_reserved_display_name(name) is reserved


# ── Image pipeline ───────────────────────────────────────────────────────────

def test_image_exif_stripped_and_orientation_applied():
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"   # Make
    exif[0x0112] = 6              # Orientation: rotate 90
    out = process_image(jpeg_bytes(800, 600, exif))
    img = Image.open(io.BytesIO(out["full"]))
    assert img.format == "WEBP"
    assert dict(img.getexif()) == {}
    assert (out["width"], out["height"]) == (600, 800)


def test_image_resized_and_under_target():
    out = process_image(jpeg_bytes(4000, 3000))
    assert max(out["width"], out["height"]) <= community_media.MAX_EDGE
    assert len(out["full"]) <= community_media.TARGET_BYTES
    assert len(out["thumb"]) <= community_media.THUMB_TARGET_BYTES


@pytest.mark.parametrize("data,needle", [
    (b"<html><script>alert(1)</script></html>", "supported image"),
    (b"", "Empty"),
])
def test_image_rejects_non_images(data, needle):
    with pytest.raises(ImageRejected) as exc:
        process_image(data)
    assert needle in exc.value.message


def test_image_rejects_gif_and_bombs():
    buf = io.BytesIO()
    Image.new("RGB", (40, 40)).save(buf, "GIF")
    with pytest.raises(ImageRejected):
        process_image(buf.getvalue())
    buf = io.BytesIO()
    Image.new("L", (10000, 10000)).save(buf, "PNG")
    with pytest.raises(ImageRejected) as exc:
        process_image(buf.getvalue())
    assert "too large" in exc.value.message


def test_image_alpha_only_kept_when_used():
    buf = io.BytesIO()
    im = Image.new("RGBA", (200, 200), (255, 0, 0, 0))
    im.paste((0, 0, 255, 255), (50, 50, 150, 150))
    im.save(buf, "PNG")
    assert Image.open(io.BytesIO(process_image(buf.getvalue())["full"])).mode == "RGBA"
    buf = io.BytesIO()
    Image.new("RGBA", (200, 200), (255, 0, 0, 255)).save(buf, "PNG")
    assert Image.open(io.BytesIO(process_image(buf.getvalue())["full"])).mode == "RGB"


# ── Posting rules ────────────────────────────────────────────────────────────

def test_create_question_and_view(app, alice, bob):
    resp = create(app, alice)
    assert resp.status_code == 201, resp.get_json()
    pid = resp.get_json()["post"]["id"]
    page = as_user(app, bob).get(f"/community/p/{pid}")
    assert page.status_code == 200
    assert b"How do I enable rain" in page.data
    assert b"alice@example.com" not in page.data  # never leak emails to users


def test_bug_requires_steps_expected_actual_format(app, alice):
    resp = create(app, alice, BUG, steps=["only one step"], expected="", match_format="")
    assert resp.status_code == 400
    fields = resp.get_json()["fields"]
    assert {"steps", "expected", "match_format"} <= set(fields)
    ok = create(app, alice, BUG)
    assert ok.status_code == 201
    post = CommunityPost.query.filter_by(public_id=ok.get_json()["post"]["id"]).one()
    assert json.loads(post.steps_json)[0] == "Start a T20 match with rain enabled"


def test_non_english_post_rejected(app, alice):
    resp = create(app, alice, title="bhai match nahi chal raha hai",
                  body="kya karu bhai, match nahi chal raha hai yaar, jaldi fix karo")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "not_english"


def test_profanity_rejected(app, alice):
    resp = create(app, alice, body="This fucking match engine keeps crashing on me every time.")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "profanity"


def test_announcement_is_admin_only(app, alice, boss):
    assert create(app, alice, flair="announcement").status_code == 400
    resp = create(app, boss, flair="announcement", title="Scheduled maintenance tonight",
                  body="The site will be down for thirty minutes for an upgrade.")
    assert resp.status_code == 201
    assert resp.get_json()["post"]["is_pinned"] is True


@pytest.mark.parametrize("attrs,code", [
    ({"age_days": 0}, "new_account"),
    ({"verified": False}, "unverified"),
    ({"name": None}, "no_display_name"),
    ({"name": "Admin Helper"}, "reserved_name"),
    ({"community_muted_until": datetime.utcnow() + timedelta(hours=5)}, "muted"),
])
def test_posting_blocks(app, attrs, code):
    user = make_user("blocked@example.com", **attrs)
    resp = create(app, user)
    assert resp.status_code == 403
    assert resp.get_json()["code"] == code


def test_new_account_can_still_vote(app, alice):
    pid = create(app, alice).get_json()["post"]["id"]
    newbie = make_user("newbie@example.com", name="Newbie", age_days=0)
    resp = as_user(app, newbie).post(f"/api/community/posts/{pid}/vote")
    assert resp.status_code == 200 and resp.get_json()["vote"] == 1


# ── Visibility ───────────────────────────────────────────────────────────────

def test_private_post_hidden_from_others(app, alice, bob, boss, media_dir):
    alice_client = as_user(app, alice)
    up = alice_client.post("/api/community/images", data={"image": (io.BytesIO(jpeg_bytes()), "shot.jpg")},
                           content_type="multipart/form-data")
    assert up.status_code == 201, up.get_json()
    image = up.get_json()["image"]
    resp = alice_client.post("/api/community/posts", json={**QUESTION, "visibility": "private", "image_ids": [image["id"]]})
    assert resp.status_code == 201
    pid = resp.get_json()["post"]["id"]

    bob_client = as_user(app, bob)
    assert bob_client.get(f"/community/p/{pid}").status_code == 404
    assert bob_client.post(f"/api/community/posts/{pid}/vote").status_code == 404
    assert bob_client.get(image["url"]).status_code == 404
    assert pid.encode() not in bob_client.get("/community").data

    assert alice_client.get(image["url"]).status_code == 200
    admin = as_user(app, boss)
    assert admin.get(f"/community/p/{pid}").status_code == 200
    assert admin.get(image["url"]).headers["Content-Type"] == "image/webp"


def test_unattached_upload_only_visible_to_uploader(app, alice, bob, media_dir):
    up = as_user(app, alice).post("/api/community/images", data={"image": (io.BytesIO(jpeg_bytes()), "a.jpg")},
                                  content_type="multipart/form-data")
    url = up.get_json()["image"]["url"]
    assert as_user(app, bob).get(url).status_code == 404


def test_cannot_attach_someone_elses_upload(app, alice, bob, media_dir):
    up = as_user(app, bob).post("/api/community/images", data={"image": (io.BytesIO(jpeg_bytes()), "b.jpg")},
                                content_type="multipart/form-data")
    image_id = up.get_json()["image"]["id"]
    create(app, alice, image_ids=[image_id])
    assert CommunityImage.query.filter_by(public_id=image_id).one().post_id is None


def test_upload_rejects_fake_image(app, alice, media_dir):
    resp = as_user(app, alice).post("/api/community/images",
                                    data={"image": (io.BytesIO(b"<svg onload=alert(1)>"), "x.jpg")},
                                    content_type="multipart/form-data")
    assert resp.status_code == 400


def test_non_admin_cannot_edit_others_post(app, alice, bob):
    pid = create(app, alice).get_json()["post"]["id"]
    resp = as_user(app, bob).patch(f"/api/community/posts/{pid}", json={**QUESTION, "title": "Hijacked title here"})
    assert resp.status_code == 403
    assert as_user(app, bob).delete(f"/api/community/posts/{pid}").status_code == 403


# ── Votes ────────────────────────────────────────────────────────────────────

def test_vote_toggle_and_own_post(app, alice, bob):
    pid = create(app, alice, BUG).get_json()["post"]["id"]
    bob_client = as_user(app, bob)
    assert bob_client.post(f"/api/community/posts/{pid}/vote").get_json() == {"vote": 1, "up": 1, "down": 0, "score": 1}
    assert bob_client.post(f"/api/community/posts/{pid}/vote").get_json() == {"vote": 0, "up": 0, "down": 0, "score": 0}
    own = as_user(app, alice).post(f"/api/community/posts/{pid}/vote")
    assert own.status_code == 400


def test_downvote_switch_and_clear(app, alice, bob):
    pid = create(app, alice, BUG).get_json()["post"]["id"]
    carol = make_user("carol@example.com", name="Carol")
    as_user(app, carol).post(f"/api/community/posts/{pid}/vote", json={"value": 1})
    bob_client = as_user(app, bob)
    url = f"/api/community/posts/{pid}/vote"
    assert bob_client.post(url, json={"value": -1}).get_json() == {"vote": -1, "up": 1, "down": 1, "score": 0}
    assert bob_client.post(url, json={"value": 1}).get_json() == {"vote": 1, "up": 2, "down": 0, "score": 2}
    assert bob_client.post(url, json={"value": -1}).get_json()["score"] == 0
    assert bob_client.post(url, json={"value": -1}).get_json() == {"vote": 0, "up": 1, "down": 0, "score": 1}
    assert bob_client.post(url, json={"value": 5}).status_code == 400
    assert CommunityVote.query.count() == 1


def test_top_sort_uses_score(app, alice, bob):
    carol = make_user("carol@example.com", name="Carol")
    liked = create(app, alice, title="A post everyone agrees with here").get_json()["post"]["id"]
    disliked = create(app, alice, title="A post everyone disagrees with here").get_json()["post"]["id"]
    for user in (bob, carol):
        c = as_user(app, user)
        c.post(f"/api/community/posts/{disliked}/vote", json={"value": -1})
        c.post(f"/api/community/posts/{liked}/vote", json={"value": 1})
    page = as_user(app, bob).get("/community?sort=top").get_data(as_text=True)
    assert page.index("agrees with") < page.index("disagrees with")
    assert 'aria-pressed="true"' in page  # the viewer's own votes are highlighted in the list


def test_duplicate_merge_ignores_downvotes_and_fixed_notifies_upvoters_only(app, alice, bob, boss):
    carol = make_user("carol@example.com", name="Carol")
    original = create(app, alice, BUG).get_json()["post"]["id"]
    dupe = create(app, alice, BUG, title="Wrong bowler listed after the rain break").get_json()["post"]["id"]
    as_user(app, carol).post(f"/api/community/posts/{dupe}/vote", json={"value": -1})
    as_user(app, bob).post(f"/api/community/posts/{original}/vote", json={"value": -1})
    admin = as_user(app, boss)
    admin.post(f"/api/admin/community/posts/{dupe}/moderate", json={"action": "duplicate", "value": original})
    orig = CommunityPost.query.filter_by(public_id=original).one()
    assert {(v.user_id, v.value) for v in CommunityVote.query.filter_by(post_id=orig.id)} == {("bob@example.com", -1)}
    admin.post(f"/api/admin/community/posts/{original}/moderate", json={"action": "status", "value": "fixed"})
    assert CommunityNotification.query.filter_by(user_id="bob@example.com", kind="status_change").count() == 0


# ── Comments ─────────────────────────────────────────────────────────────────

def test_nested_replies_flatten_to_one_level(app, alice, bob):
    pid = create(app, alice).get_json()["post"]["id"]
    bob_client = as_user(app, bob)
    top = bob_client.post(f"/api/community/posts/{pid}/comments", json={"body": "Open the match settings page first."})
    assert top.status_code == 201
    top_id = top.get_json()["comment"]["id"]
    alice_client = as_user(app, alice)
    reply = alice_client.post(f"/api/community/posts/{pid}/comments",
                              json={"body": "Thanks, where exactly is that?", "parent_id": top_id}).get_json()["comment"]
    deeper = bob_client.post(f"/api/community/posts/{pid}/comments",
                             json={"body": "It is under the gear icon.", "parent_id": reply["id"]}).get_json()["comment"]
    assert reply["parent_id"] == top_id
    assert deeper["parent_id"] == top_id  # reply-to-reply joins the top thread
    assert deeper["body"].startswith("@Alice ")
    kinds = {n.kind for n in CommunityNotification.query.filter_by(user_id="bob@example.com").all()}
    assert "reply" in kinds or "comment" in kinds
    assert CommunityPost.query.filter_by(public_id=pid).one().comment_count == 3


def test_locked_post_rejects_comments(app, alice, bob, boss):
    pid = create(app, alice).get_json()["post"]["id"]
    admin = as_user(app, boss)
    assert admin.post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "lock"}).status_code == 200
    resp = as_user(app, bob).post(f"/api/community/posts/{pid}/comments", json={"body": "Can I still add this comment?"})
    assert resp.status_code == 403
    # Admins can still answer on a locked thread.
    assert admin.post(f"/api/community/posts/{pid}/comments", json={"body": "Locked, see the FAQ."}).status_code == 201


def test_deleted_comment_with_replies_becomes_tombstone(app, alice, bob):
    pid = create(app, alice).get_json()["post"]["id"]
    bob_client = as_user(app, bob)
    top_id = bob_client.post(f"/api/community/posts/{pid}/comments",
                             json={"body": "First answer that will be deleted."}).get_json()["comment"]["id"]
    as_user(app, alice).post(f"/api/community/posts/{pid}/comments", json={"body": "Replying to that answer.", "parent_id": top_id})
    assert bob_client.delete(f"/api/community/comments/{top_id}").status_code == 200
    page = as_user(app, alice).get(f"/community/p/{pid}").data
    assert b"[deleted]" in page
    assert b"First answer that will be deleted" not in page
    assert b"Replying to that answer" in page


# ── Moderation ───────────────────────────────────────────────────────────────

def test_admin_status_change_notifies_author_and_voters(app, alice, bob, boss):
    pid = create(app, alice, BUG).get_json()["post"]["id"]
    as_user(app, bob).post(f"/api/community/posts/{pid}/vote")
    resp = as_user(app, boss).post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "status", "value": "fixed"})
    assert resp.status_code == 200
    for uid in ("alice@example.com", "bob@example.com"):
        assert CommunityNotification.query.filter_by(user_id=uid, kind="status_change").count() == 1
    # Fixed is terminal: comments close for users.
    bob_resp = as_user(app, bob).post(f"/api/community/posts/{pid}/comments", json={"body": "Still broken for me today."})
    assert bob_resp.status_code == 403


def test_admin_reply_email_not_swallowed_by_other_comments(app, alice, bob, boss, monkeypatch):
    sent = []
    monkeypatch.setattr("utils.email_service.send_email", lambda to, subject, html: sent.append((to, subject)) or True)
    pid = create(app, alice).get_json()["post"]["id"]
    as_user(app, bob).post(f"/api/community/posts/{pid}/comments", json={"body": "I have the same question as you."})
    admin = as_user(app, boss)
    admin.post(f"/api/community/posts/{pid}/comments", json={"body": "Here is the answer to that."})
    assert sent == [(alice.id, "An admin replied to your post")]
    admin.post(f"/api/community/posts/{pid}/comments", json={"body": "One more detail for you."})
    assert len(sent) == 1  # at most one email per post per hour


def test_mark_duplicate_moves_votes(app, alice, bob, boss):
    original = create(app, alice, BUG).get_json()["post"]["id"]
    carol = make_user("carol@example.com", name="Carol")
    dupe = create(app, bob, BUG, title="Wrong bowler in scorecard after rain delay").get_json()["post"]["id"]
    as_user(app, carol).post(f"/api/community/posts/{dupe}/vote")
    resp = as_user(app, boss).post(f"/api/admin/community/posts/{dupe}/moderate", json={"action": "duplicate", "value": original})
    assert resp.status_code == 200, resp.get_json()
    orig = CommunityPost.query.filter_by(public_id=original).one()
    voters = {v.user_id for v in CommunityVote.query.filter_by(post_id=orig.id)}
    assert voters == {"carol@example.com", "bob@example.com"}
    assert orig.vote_count == 2
    d = CommunityPost.query.filter_by(public_id=dupe).one()
    assert d.status == "duplicate" and d.duplicate_of_id == orig.id


def test_admin_delete_restore_purge(app, alice, boss, media_dir):
    alice_client = as_user(app, alice)
    image_id = alice_client.post("/api/community/images", data={"image": (io.BytesIO(jpeg_bytes()), "a.jpg")},
                                 content_type="multipart/form-data").get_json()["image"]["id"]
    pid = alice_client.post("/api/community/posts", json={**QUESTION, "image_ids": [image_id]}).get_json()["post"]["id"]
    admin = as_user(app, boss)
    assert admin.delete(f"/api/community/posts/{pid}", json={"reason": "Spam"}).status_code == 200
    assert alice_client.get(f"/community/p/{pid}").status_code == 404
    assert admin.post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "restore"}).status_code == 200
    assert alice_client.get(f"/community/p/{pid}").status_code == 200
    # Purge requires a soft delete first.
    assert admin.post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "purge"}).status_code == 400
    admin.delete(f"/api/community/posts/{pid}")
    img = CommunityImage.query.filter_by(public_id=image_id).one()
    path = community_media.file_path_for(img, "full")
    assert admin.post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "purge"}).status_code == 200
    assert CommunityPost.query.filter_by(public_id=pid).first() is None
    import os
    assert not os.path.exists(path)


def test_mute_blocks_posting(app, alice, boss):
    admin = as_user(app, boss)
    assert admin.post("/api/admin/community/users/mute", json={"email": alice.id, "hours": 24}).status_code == 200
    assert create(app, alice).get_json()["code"] == "muted"
    admin.post("/api/admin/community/users/mute", json={"email": alice.id, "hours": 0})
    assert create(app, alice).status_code == 201


def test_non_admin_cannot_moderate(app, alice, bob):
    pid = create(app, alice).get_json()["post"]["id"]
    resp = as_user(app, bob).post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "pin"})
    assert resp.status_code == 403


def test_reports_and_pending_count(app, alice, bob, boss):
    pid = create(app, alice, visibility="private").get_json()["post"]["id"]
    public = create(app, alice, title="Another question about the scorecard page").get_json()["post"]["id"]
    assert as_user(app, bob).post("/api/community/reports", json={"post_id": public, "reason": "spam"}).status_code == 200
    as_user(app, bob).post("/api/community/reports", json={"post_id": public, "reason": "spam"})  # deduped
    assert CommunityReport.query.count() == 1
    admin = as_user(app, boss)
    assert admin.get("/api/admin/community/pending-count").get_json()["count"] == 2  # 1 private + 1 report
    admin.post(f"/api/community/posts/{pid}/comments", json={"body": "Looking into your account now."})
    assert admin.get("/api/admin/community/pending-count").get_json()["count"] == 1
    assert admin.get("/admin/community").status_code == 200


# ── Search ───────────────────────────────────────────────────────────────────

def test_similar_posts_via_fts(app, alice, bob, fts):
    create(app, alice, BUG)
    create(app, alice, visibility="private", title="Private rain scorecard problem here")
    resp = as_user(app, bob).get("/api/community/similar?q=wrong bowler scorecard")
    titles = [p["title"] for p in resp.get_json()["posts"]]
    assert titles == ["Scorecard shows the wrong bowler after rain"]


def test_search_falls_back_without_fts(app, alice, bob):
    create(app, alice, BUG)
    page = as_user(app, bob).get("/community?q=bowler")
    assert b"Scorecard shows the wrong bowler" in page.data


# ── Retention ────────────────────────────────────────────────────────────────

def test_retention_rules(app, alice, boss, media_dir):
    alice_client = as_user(app, alice)
    orphan_id = alice_client.post("/api/community/images", data={"image": (io.BytesIO(jpeg_bytes()), "o.jpg")},
                                  content_type="multipart/form-data").get_json()["image"]["id"]
    private = create(app, alice, visibility="private").get_json()["post"]["id"]
    deleted = create(app, alice, title="This post will be deleted soon").get_json()["post"]["id"]
    alice_client.delete(f"/api/community/posts/{deleted}")
    as_user(app, boss).post(f"/api/admin/community/posts/{private}/moderate", json={"action": "status", "value": "closed"})

    pinned = create(app, alice, title="Pinned post that outlives the window").get_json()["post"]["id"]
    CommunityPost.query.filter_by(public_id=pinned).one().is_pinned = True
    db.session.commit()

    # Nothing is due yet.
    community_retention.run_cleanup()
    assert CommunityImage.query.filter_by(public_id=orphan_id).count() == 1
    assert CommunityPost.query.count() == 3
    community_retention.run_cleanup(now=datetime.utcnow() + timedelta(days=29))
    assert CommunityPost.query.count() == 3

    later = datetime.utcnow() + timedelta(days=31)
    stats = community_retention.run_cleanup(now=later)
    assert stats["aged_posts"] == 2
    assert [p.public_id for p in CommunityPost.query.all()] == [pinned]
    assert CommunityImage.query.count() == 0


def test_posts_of_deleted_accounts_follow_the_normal_window(app, boss):
    temp = make_user("temp@example.com", name="Temp")
    private = create(app, temp, visibility="private").get_json()["post"]["id"]
    public = create(app, temp, title="Public question from a leaving user").get_json()["post"]["id"]
    db.session.delete(db.session.get(User, "temp@example.com"))
    db.session.commit()
    community_retention.run_cleanup()
    remaining = CommunityPost.query.all()
    assert {p.public_id for p in remaining} == {private, public}
    assert all(p.author_id is None for p in remaining)
    page = as_user(app, boss).get(f"/community/p/{public}")
    assert b"[deleted user]" in page.data
    community_retention.run_cleanup(now=datetime.utcnow() + timedelta(days=31))
    assert CommunityPost.query.count() == 0


# ── Migrations ───────────────────────────────────────────────────────────────

def test_community_board_migration_dry_run_apply_and_boot(app, capsys):
    from migrations.community_board import inspect_plan, run_migration, run_on_boot
    with db.engine.begin() as conn:
        conn.execute(text("DROP TABLE community_votes"))
        conn.execute(text("CREATE TABLE support_conversation (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE support_message (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO support_message (id) VALUES (1)"))

    def names():
        with db.engine.connect() as conn:
            return {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}

    run_migration(db, app)  # dry run
    assert "DRY RUN" in capsys.readouterr().out
    assert "community_votes" not in names() and "support_message" in names()

    run_on_boot(db, app)  # additive only
    out = capsys.readouterr().out
    assert "community_votes" in names() and "community_posts_fts" in names()
    assert "support_message" in names() and "--apply" in out

    run_migration(db, app, apply=True)
    # Only the old chat tables go; later `support_*` tables (e.g. the
    # support-prompt events) are unrelated and must survive.
    from migrations.community_board import SUPPORT_TABLES
    assert not set(SUPPORT_TABLES) & set(names())
    capsys.readouterr()
    run_migration(db, app, apply=True)  # idempotent
    assert "Nothing to do" in capsys.readouterr().out
    with db.engine.connect() as conn:
        plan = inspect_plan(conn)
        conn.execute(text("DROP TABLE IF EXISTS community_posts_fts"))  # later tests build their own
        conn.commit()
    assert not (plan["create_tables"] or plan["add_columns"] or plan["support_tables"])


def test_precheck_registry_no_longer_recreates_support():
    from migrations.precheck import MIGRATIONS
    names = [n for n, _ in MIGRATIONS]
    assert "add_support_messaging" not in names
    assert "community_board" in names


def test_status_change_counts_as_triage(app, alice, boss):
    pid = create(app, alice, BUG).get_json()["post"]["id"]
    admin = as_user(app, boss)
    admin.post(f"/api/admin/community/posts/{pid}/moderate", json={"action": "status", "value": "under_review"})
    assert CommunityPost.query.filter_by(public_id=pid).one().needs_admin is False


def test_private_posts_cannot_be_voted_on(app, alice, boss):
    pid = create(app, alice, visibility="private").get_json()["post"]["id"]
    resp = as_user(app, boss).post(f"/api/community/posts/{pid}/vote")
    assert resp.status_code == 400 and resp.get_json()["code"] == "private"


# ── Live search / autocomplete ───────────────────────────────────────────────

def test_autocomplete_matches_half_typed_words_and_ranks_all_terms_first(app, alice, bob, fts):
    create(app, alice, BUG)  # "Scorecard shows the wrong bowler after rain"
    create(app, alice, title="Wrong team name shown on the home page",
           body="The home page greets me with the wrong team name after I rename a team.")
    create(app, alice, title="Private scorecard wrong bowler question", visibility="private")
    data = as_user(app, bob).get("/api/community/search?q=wrong bowl").get_json()
    titles = [s["title"] for s in data["suggestions"]]
    assert titles[0] == "Scorecard shows the wrong bowler after rain"   # both terms, "bowl" as a prefix
    assert "Wrong team name shown on the home page" in titles          # any-term match tops up
    assert all("Private" not in t for t in titles)                     # other people's private posts never leak
    assert data["terms"] == ["wrong", "bowl"]
    assert as_user(app, bob).get("/api/community/search?q=w").get_json()["suggestions"] == []


def test_autocomplete_snippet_and_own_private_post(app, alice, fts):
    create(app, alice, title="Cannot change my account email", visibility="private",
           body="Every time I try to verify the new address the link has already expired, even when I click at once.")
    data = as_user(app, alice).get("/api/community/search?q=expired link").get_json()
    assert len(data["suggestions"]) == 1
    hit = data["suggestions"][0]
    assert hit["visibility"] == "private" and "expired" in hit["snippet"]


def test_did_you_mean_for_typos(app, alice, bob, fts, monkeypatch):
    monkeypatch.setattr(cs, "_vocab_cache", (0.0, frozenset()))
    create(app, alice, BUG)
    data = as_user(app, bob).get("/api/community/search?q=scorcard").get_json()
    # prefix search misses the typo, so the dropdown offers a correction
    assert data["suggestions"] == [] and data["did_you_mean"] == "scorecard"
    page = as_user(app, bob).get("/community?q=scorcard").get_data(as_text=True)
    assert "Did you mean" in page and 'data-dym="scorecard"' in page


def test_partial_results_fragment(app, alice, bob, fts):
    create(app, alice, BUG)
    frag = as_user(app, bob).get("/community?q=bowler&partial=1").get_data(as_text=True)
    assert "Scorecard shows the wrong bowler" in frag
    assert "<html" not in frag and "cm-hero" not in frag  # just the results block
    full = as_user(app, bob).get("/community?q=bowler").get_data(as_text=True)
    assert 'role="combobox"' in full and 'id="cm-results"' in full


def test_search_ranks_duplicates_last(app, alice, bob, boss, fts):
    original = create(app, alice, BUG, title="Bowler credited wrongly after a rain break").get_json()["post"]["id"]
    dupe = create(app, bob, BUG, title="Wrong bowler after rain").get_json()["post"]["id"]
    as_user(app, boss).post(f"/api/admin/community/posts/{dupe}/moderate", json={"action": "duplicate", "value": original})
    ids = [s["id"] for s in as_user(app, bob).get("/api/community/search?q=wrong bowler rain").get_json()["suggestions"]]
    assert ids == [original, dupe]
    similar = as_user(app, bob).get("/api/community/similar?q=wrong bowler after rain").get_json()["posts"]
    assert [p["id"] for p in similar] == [original]


# ── @-tags ───────────────────────────────────────────────────────────────────

@pytest.fixture
def carol(app):
    return make_user("carol@example.com", name="Carol")


def make_member(user, **overrides):
    """A public post makes ``user`` a community member (taggable by users)."""
    return cs.create_post(user, {**QUESTION, "title": f"Rain question from {user.display_name}", **overrides})


def tagged_ids(**where):
    return {m.user_id for m in CommunityMention.query.filter_by(**where).all()}


def notes_for(user, kind=None):
    q = CommunityNotification.query.filter_by(user_id=user.id)
    return q.filter_by(kind=kind).all() if kind else q.all()


def suggest(app, user, q, **params):
    resp = as_user(app, user).get("/api/community/mentions/suggest", query_string={"q": q, **params})
    assert resp.status_code == 200
    return resp.get_json()["people"]


def test_tag_member_in_post_notifies_and_renders(app, alice, bob):
    make_member(bob)
    resp = create(app, alice, body="Rain never starts for me. Maybe @Bob knows where the setting is?",
                  mentions=[bob.stable_id])
    assert resp.status_code == 201
    pid = resp.get_json()["post"]["id"]
    post = CommunityPost.query.filter_by(public_id=pid).one()
    assert tagged_ids(post_id=post.id, comment_id=None) == {bob.id}
    assert len(notes_for(bob, "mention")) == 1
    html = as_user(app, bob).get(f"/community/p/{pid}").get_data(as_text=True)
    assert 'class="cm-mention cm-mention--me">@Bob</span>' in html
    # Everyone else sees the tag, not highlighted as theirs.
    html = as_user(app, alice).get(f"/community/p/{pid}").get_data(as_text=True)
    assert 'class="cm-mention">@Bob</span>' in html


def test_users_cannot_tag_admins_but_admins_can_tag_anyone(app, alice, boss):
    boss2 = make_user("boss2@example.com", name="Deputy", admin=True)
    make_member(alice)
    make_member(boss)
    pid = create(app, alice, body="Could @Boss please look at the rain settings for T20 matches?",
                 mentions=[boss.stable_id]).get_json()["post"]["id"]
    post = CommunityPost.query.filter_by(public_id=pid).one()
    assert tagged_ids(post_id=post.id) == set()  # dropped silently, stays plain text
    assert not notes_for(boss, "mention")
    assert "cm-mention" not in as_user(app, alice).get(f"/community/p/{pid}").get_data(as_text=True)
    assert suggest(app, alice, "Bo") == []

    resp = as_user(app, boss).post(f"/api/community/posts/{pid}/comments", json={
        "body": "@Alice thanks, @Deputy can you check this one?", "mentions": [alice.stable_id, boss2.stable_id]})
    assert resp.status_code == 201
    assert tagged_ids(post_id=post.id, comment_id=resp.get_json()["comment"]["id"]) == {alice.id, boss2.id}
    assert len(notes_for(boss2, "mention")) == 1


def test_suggest_offers_members_to_users_and_everyone_to_admins(app, alice, bob, carol, boss):
    make_member(alice)
    cs.create_post(carol, {**QUESTION, "visibility": "private"})  # private-only activity isn't membership
    assert suggest(app, alice, "b") == []
    assert suggest(app, alice, "car") == []
    people = suggest(app, boss, "b")
    assert [p["name"] for p in people] == ["Bob"]
    assert set(people[0]) == {"id", "name", "is_admin", "in_thread", "hue"}  # no email
    assert people[0]["id"] == bob.stable_id
    make_member(bob)
    assert [p["name"] for p in suggest(app, alice, "ob")] == ["Bob"]
    assert suggest(app, alice, "Alice") == []  # never yourself


def test_suggest_puts_thread_people_first_and_empty_query_lists_them(app, alice, bob, boss):
    zed = make_user("zed@example.com", name="Bobby Zed")
    make_member(zed)
    post = make_member(alice)
    cs.add_comment(post, bob, "Check the match settings page, it has the rain toggle.")
    people = suggest(app, alice, "bob", post=post.public_id)
    assert [p["name"] for p in people] == ["Bob", "Bobby Zed"]
    assert people[0]["in_thread"] and not people[1]["in_thread"]
    assert [p["name"] for p in suggest(app, alice, "", post=post.public_id)] == ["Bob"]


def test_admin_audience_suggestions_are_composer_only(app, alice, boss):
    people = suggest(app, boss, "", audiences="1")
    assert [p["name"] for p in people] == ["everyone", "community"]
    assert all(p["is_audience"] for p in people)
    assert all(p["id"].startswith("audience:") for p in people)
    assert suggest(app, alice, "", audiences="1") == []
    assert suggest(app, boss, "", audiences="1", private="1") == []


def test_admin_everyone_notifies_each_registered_user_once(app, alice, bob, carol, boss):
    deputy = make_user("deputy@example.com", name="Deputy", admin=True)
    post = cs.create_post(boss, {
        **QUESTION,
        "body": "@everyone Please read this community announcement about match settings.",
    })
    recipients = {n.user_id for n in CommunityNotification.query.filter_by(
        post_id=post.id, kind="mention").all()}
    assert recipients == {alice.id, bob.id, carol.id, deputy.id}
    assert CommunityNotification.query.filter_by(post_id=post.id, user_id=boss.id).count() == 0

    html = as_user(app, alice).get(f"/community/p/{post.public_id}").get_data(as_text=True)
    assert 'class="cm-mention cm-mention--audience">@everyone</span>' in html


def test_admin_community_targets_every_kind_of_engagement(app, alice, bob, carol, boss):
    voter_down = make_user("down@example.com", name="Down Voter")
    idle = make_user("idle@example.com", name="Idle User")
    source = make_member(alice)
    cs.add_comment(source, bob, "The weather panel contains the rain controls.")
    cs.cast_vote(source, carol, 1)
    cs.cast_vote(source, carol, 1)  # removing the vote must not erase past engagement
    cs.cast_vote(source, voter_down, -1)

    broadcast = cs.create_post(boss, {
        **QUESTION,
        "body": "@community Thanks to everyone taking part in the community board.",
    })
    recipients = {n.user_id for n in CommunityNotification.query.filter_by(
        post_id=broadcast.id, kind="mention").all()}
    assert recipients == {alice.id, bob.id, carol.id, voter_down.id}
    assert idle.id not in recipients


def test_audience_mentions_are_admin_public_only_and_do_not_repeat_on_edit(app, alice, bob, boss):
    payload = {
        **QUESTION,
        "body": "@everyone Please read this community announcement about match settings.",
    }
    plain = cs.create_post(alice, payload)
    assert CommunityNotification.query.filter_by(post_id=plain.id, kind="mention").count() == 0

    with pytest.raises(cs.CommunityError, match="public posts"):
        cs.create_post(boss, {**payload, "visibility": "private"})
    db.session.rollback()

    broadcast = cs.create_post(boss, payload)
    first_count = CommunityNotification.query.filter_by(post_id=broadcast.id, kind="mention").count()
    cs.update_post(broadcast, boss, {**payload, "body": payload["body"] + " Updated details."})
    assert CommunityNotification.query.filter_by(post_id=broadcast.id, kind="mention").count() == first_count

    cs.update_post(broadcast, boss, {**payload, "body": "No audience alias in this edit, only match settings."})
    cs.update_post(broadcast, boss, payload)
    assert CommunityNotification.query.filter_by(post_id=broadcast.id, kind="mention").count() == first_count * 2


def test_private_post_tags_only_people_who_can_see_it(app, alice, bob, boss):
    boss2 = make_user("boss2@example.com", name="Deputy", admin=True)
    make_member(bob)
    pid = create(app, alice, body="My saved teams vanished after the update, can @Bob confirm?",
                 visibility="private", mentions=[bob.stable_id]).get_json()["post"]["id"]
    post = CommunityPost.query.filter_by(public_id=pid).one()
    assert tagged_ids(post_id=post.id) == set()
    assert suggest(app, alice, "", post=pid) == []
    assert suggest(app, alice, "b", private="1") == []
    assert {p["name"] for p in suggest(app, boss, "", post=pid)} == {"Alice"}
    assert {p["name"] for p in suggest(app, boss, "e", post=pid)} == {"Alice", "Deputy"}

    resp = as_user(app, boss).post(f"/api/community/posts/{pid}/comments", json={
        "body": "@Alice looking now. @Deputy and @Bob fyi.",
        "mentions": [alice.stable_id, boss2.stable_id, bob.stable_id]})
    cid = resp.get_json()["comment"]["id"]
    assert tagged_ids(comment_id=cid) == {alice.id, boss2.id}
    # An explicit mention takes priority over thread-author activity.
    assert [n.kind for n in notes_for(alice) if n.comment_id == cid] == ["mention"]
    assert not notes_for(bob)


def test_tag_rules_name_in_text_self_and_cap(app, alice, bob):
    make_member(bob)
    post = cs.create_post(alice, {**QUESTION, "mentions": [bob.stable_id, alice.stable_id]})
    assert tagged_ids(post_id=post.id) == set()  # @Bob not written; self never

    fans = []
    for i in range(12):
        fan = make_user(f"fan{i}@example.com", name=f"Fan{chr(65 + i)}")
        make_member(fan)
        fans.append(fan)
    body = "Question for " + " ".join(f"@{f.display_name}" for f in fans) + " about the rain settings."
    post = cs.create_post(alice, {**QUESTION, "body": body, "mentions": [f.stable_id for f in fans]})
    assert len(tagged_ids(post_id=post.id)) == cs.MAX_MENTIONS


def test_tagged_name_does_not_fail_english_check(app, alice):
    odd = make_user("odd@example.com", name="chintu pintoo wala")
    make_member(odd)
    post = cs.create_post(alice, {**QUESTION})
    body = "thanks @chintu pintoo wala for the help"
    with pytest.raises(cs.CommunityError) as exc:
        cs.add_comment(post, alice, body)  # not a tag -> judged as text
    assert exc.value.code == "not_english"
    comment = cs.add_comment(post, alice, body, mentions=[odd.stable_id])
    assert tagged_ids(comment_id=comment.id) == {odd.id}


def test_edit_comment_notifies_only_new_tags_and_drops_removed(app, alice, bob, carol):
    make_member(bob)
    make_member(carol)
    post = make_member(alice)
    client = as_user(app, alice)
    cid = client.post(f"/api/community/posts/{post.public_id}/comments",
                      json={"body": "@Bob have a look at this please", "mentions": [bob.stable_id]}
                      ).get_json()["comment"]["id"]
    resp = client.patch(f"/api/community/comments/{cid}",
                        json={"body": "@Bob and @Carol have a look at this please", "mentions": [carol.stable_id]})
    assert resp.status_code == 200
    assert tagged_ids(comment_id=cid) == {bob.id, carol.id}  # Bob kept without resending
    assert len(notes_for(bob, "mention")) == 1 and len(notes_for(carol, "mention")) == 1
    client.patch(f"/api/community/comments/{cid}", json={"body": "@Carol have a look at this please"})
    assert tagged_ids(comment_id=cid) == {carol.id}
    assert len(notes_for(carol, "mention")) == 1


def test_reply_to_reply_tags_the_person_answered_once(app, alice, bob, carol):
    post = make_member(alice)
    top = cs.add_comment(post, bob, "Open the match settings page first.")
    reply = cs.add_comment(post, carol, "Which tab is it on?", parent_id=top.id)
    deeper = cs.add_comment(post, alice, "It is under the weather tab.", parent_id=reply.id)
    assert deeper.body.startswith("@Carol ")
    assert tagged_ids(comment_id=deeper.id) == {carol.id}
    per_user = {}
    for n in CommunityNotification.query.filter_by(comment_id=deeper.id):
        per_user.setdefault(n.user_id, []).append(n.kind)
    assert per_user == {carol.id: ["reply"]}


def test_reply_to_admin_reply_stays_plain_but_notifies(app, alice, bob, boss):
    post = make_member(alice)
    top = cs.add_comment(post, bob, "Open the match settings page first.")
    reply = cs.add_comment(post, boss, "The setting moved in the last update.", parent_id=top.id)
    deeper = cs.add_comment(post, bob, "Thanks, found it now.", parent_id=reply.id)
    assert deeper.body.startswith("@Boss ")
    assert tagged_ids(comment_id=deeper.id) == set()
    assert [n.kind for n in notes_for(boss) if n.comment_id == deeper.id] == ["reply"]


def test_tags_in_bug_fields_render(app, alice, bob):
    make_member(bob)
    steps = ["Start a T20 match with rain enabled", "Ask @Bob to open the scorecard", "Compare the bowlers"]
    pid = create(app, alice, BUG, steps=steps, mentions=[bob.stable_id]).get_json()["post"]["id"]
    assert tagged_ids(post_id=CommunityPost.query.filter_by(public_id=pid).one().id) == {bob.id}
    html = as_user(app, alice).get(f"/community/p/{pid}").get_data(as_text=True)
    assert 'Ask <span class="cm-mention">@Bob</span> to open the scorecard' in html


def test_mentions_filter_lists_posts_where_you_are_tagged(app, alice, bob, carol):
    make_member(bob)
    tagged = cs.create_post(alice, {**QUESTION, "title": "Tagged in the post itself",
                                    "body": "Hey @Bob, how do I enable rain in a T20 match?",
                                    "mentions": [bob.stable_id]})
    other = cs.create_post(carol, {**QUESTION, "title": "Tagged in a comment that is gone"})
    gone = cs.add_comment(other, alice, "@Bob might know this one", mentions=[bob.stable_id])
    cs.soft_delete_comment(gone, alice)
    untouched = cs.create_post(carol, {**QUESTION, "title": "Nobody tagged anybody here"})
    html = as_user(app, bob).get("/community?mentions=1").get_data(as_text=True)
    assert tagged.public_id in html
    assert other.public_id not in html and untouched.public_id not in html
    html = as_user(app, carol).get("/community?mentions=1&partial=1").get_data(as_text=True)
    assert "Nobody has tagged you yet" in html


def test_linkify_mentions_are_escaped_and_never_touch_urls():
    from routes.community_routes import linkify
    out = str(linkify("hi @<b>x</b> and @<b>x</b>y see https://a.b/@<b>x</b>", [{"name": "<b>x</b>"}]))
    assert "<b>" not in out
    assert out.count('<span class="cm-mention">@&lt;b&gt;x&lt;/b&gt;</span>') == 1
    assert '<a href="https://a.b/@&lt;b&gt;x' in out and out.count("cm-mention") == 1
    assert str(linkify("mail me at me@Bob.com", [{"name": "Bob"}])).count("cm-mention") == 0


def test_add_community_mentions_migration_dry_run_apply_and_prerequisites(app, capsys):
    from migrations.add_community_mentions import run_migration

    def tables():
        with db.engine.connect() as conn:
            return {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master"))}

    with db.engine.begin() as conn:
        conn.execute(text("DROP TABLE community_mentions"))
    run_migration(db, app)  # dry run
    assert "DRY RUN" in capsys.readouterr().out and "community_mentions" not in tables()
    run_migration(db, app, apply=True)
    assert {"community_mentions", "ix_community_mentions_user", "ix_community_mentions_target"} <= tables()
    capsys.readouterr()
    run_migration(db, app, apply=True)  # idempotent
    assert "Nothing to do" in capsys.readouterr().out

    with db.engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(text("DROP TABLE community_mentions"))
        conn.execute(text("DROP TABLE community_comments"))
    with pytest.raises(SystemExit):
        run_migration(db, app, apply=True)
    assert "BLOCKED" in capsys.readouterr().out and "community_mentions" not in tables()

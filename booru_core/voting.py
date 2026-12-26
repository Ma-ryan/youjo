"""
Post voting — Moebooru ``Post::VoteMethods``.

Moebooru semantics (parity): a user's vote on a post is a single row with a
score of 1 (good), 2 (great) or 3 (favourite); voting again changes the
score, and a score of 0 removes the vote. ``Post.score`` is the sum of the
post's votes (Moebooru clamps the *displayed* sum to a config range, but the
raw sum is what order:score uses — youjo keeps the raw sum).

youjo modernizations (documented):

* the ``Post.score`` counter cache is maintained with atomic ``F()`` updates
  in the same transaction as the vote row, instead of Moebooru's raw-SQL
  ``UPDATE ... SELECT SUM`` recomputation;
* non-mods may only vote 1–3 (Moebooru's mod-only negative "dislike" is not
  exposed, so there is no /disliked/ page here).
"""
from __future__ import annotations

from django.db import transaction
from django.db.models import F

from booru_core.models import Post, PostVote

__all__ = ["VoteError", "cast_vote", "vote_score_for"]


class VoteError(ValueError):
    """Invalid vote score."""


#: Moebooru CONFIG["vote_record_min"/"vote_record_max"].
MIN_SCORE, MAX_SCORE = 0, 3


def vote_score_for(user, post_id: int) -> int:
    """The user's current vote score for a post (0 when unvoted)."""
    if user is None:
        return 0
    vote = PostVote.objects.filter(user=user, post_id=post_id).first()
    return vote.score if vote is not None else 0


def cast_vote(user, post: Post, score: int) -> int:
    """Moebooru ``Post#vote!`` — record (or change / remove) the user's
    vote and keep ``Post.score`` in sync. Returns the user's new vote
    score (0 when removed). Raises :class:`VoteError` on an invalid
    score."""
    try:
        score = int(score)
    except (TypeError, ValueError):
        raise VoteError("Invalid score")
    if score < MIN_SCORE or score > MAX_SCORE:
        raise VoteError("Invalid score")

    with transaction.atomic():
        # Serialize every vote on this post by locking the Post row: the
        # read of ``vote`` + the ``Post.score`` F() update is a
        # read-modify-write that concurrent first-time votes (unique
        # constraint race), score changes (double delta) and removals
        # (double subtract) otherwise corrupt. Locking the *vote* row
        # alone would not work — it does not exist yet on first vote, so
        # two first-time voters would both see nothing and both insert.
        locked = Post.objects.select_for_update().filter(id=post.id).first()
        if locked is None:
            raise VoteError("post not found")
        vote = PostVote.objects.filter(user=user, post=post).first()
        old = vote.score if vote is not None else 0
        if score <= 0:
            if vote is not None:
                deleted, _ = PostVote.objects.filter(pk=vote.pk).delete()
                if deleted:
                    Post.objects.filter(id=post.id).update(score=F("score") - old)
            post.refresh_from_db(fields=["score"])
            return 0
        if vote is None:
            PostVote.objects.create(user=user, post=post, score=score)
            Post.objects.filter(id=post.id).update(score=F("score") + score)
        elif score != old:
            vote.score = score
            vote.save(update_fields=["score", "updated_at"])
            Post.objects.filter(id=post.id).update(
                score=F("score") + (score - old)
            )
        post.refresh_from_db(fields=["score"])
        return score

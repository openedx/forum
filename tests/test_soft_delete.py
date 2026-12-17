"""
Tests for soft deleting and restoring discussion content.
"""

from importlib.util import find_spec, module_from_spec
from typing import Any, Callable
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import User  # pylint: disable=E5142

from forum import api
from forum.backends.mysql.api import MySQLBackend as backend
from forum.backends.mysql.models import (
    AbuseFlagger,
    Comment,
    CommentThread,
    CourseStat,
    Subscription,
)
from forum.search.es import ElasticsearchIndexBackend
from forum.search.meilisearch import MeilisearchIndexBackend
from forum.utils import ForumV2RequestError, is_soft_delete_enabled

pytestmark = pytest.mark.django_db

COURSE_ID = "course-v1:edX+DemoX+Demo"
AUTHOR, LEARNER, MODERATOR = "1", "2", "3"


@pytest.fixture(autouse=True)
def setup_users(soft_delete_flag: Mock) -> None:
    """Enable soft delete, and create the users."""
    soft_delete_flag.return_value = True
    for user_id, username in (
        (AUTHOR, "author"),
        (LEARNER, "learner"),
        (MODERATOR, "moderator"),
    ):
        backend.find_or_create_user(user_id, username=username)


def make_thread(author_id: str = AUTHOR, **kwargs: Any) -> str:
    """Create a thread and return its ID."""
    return str(
        api.create_thread(
            title="Title",
            body="Body",
            course_id=COURSE_ID,
            user_id=author_id,
            **kwargs,
        )["id"]
    )


def make_response(thread_id: str, author_id: str = LEARNER) -> str:
    """Create a response and return its ID."""
    return str(
        api.create_parent_comment(
            thread_id, "Response", author_id, COURSE_ID, False, False
        )["id"]
    )


def make_reply(response_id: str, author_id: str = LEARNER) -> str:
    """Create a reply to a response and return its ID."""
    return str(
        api.create_child_comment(
            response_id, "Reply", author_id, COURSE_ID, False, False
        )["id"]
    )


def get_stats(user_id: str) -> dict[str, int]:
    """Return the content stats of a user, leaving out those that are 0."""
    stats = CourseStat.objects.get(user_id=user_id, course_id=COURSE_ID).to_dict()
    names = ["threads", "responses", "replies"]
    names += [f"deleted_{name}" for name in names] + ["active_flags"]
    return {name: stats[name] for name in names if stats[name]}


def list_thread_ids(**kwargs: Any) -> list[str]:
    """Return the IDs of the threads in the course."""
    threads = api.get_user_threads(course_id=COURSE_ID, **kwargs)
    return [thread["id"] for thread in threads["collection"]]


class TestDelete:
    """Tests for soft deleting content."""

    def test_flag_disabled_removes_content(self, soft_delete_flag: Mock) -> None:
        """Nothing changes for courses that don't enable soft delete."""
        soft_delete_flag.return_value = False
        thread_id = make_thread()
        response_id = make_response(thread_id)

        api.delete_comment(response_id, COURSE_ID, deleted_by=MODERATOR)
        assert not Comment.objects.exists()
        make_response(thread_id)
        api.delete_thread(thread_id, COURSE_ID, deleted_by=MODERATOR)
        assert not CommentThread.objects.exists()
        assert not Comment.objects.exists()

        make_thread()
        assert api.delete_user_posts(AUTHOR, COURSE_ID, deleted_by=MODERATOR) == {
            "thread_count": 1,
            "comment_count": 0,
        }
        assert not CommentThread.objects.exists()

    def test_delete_thread(self) -> None:
        """Deleting a thread also deletes its responses and replies."""
        thread_id = make_thread()
        reply_id = make_reply(make_response(thread_id))

        deleted = api.delete_thread(thread_id, COURSE_ID, deleted_by=MODERATOR)

        assert deleted["id"] == thread_id
        for content in (
            CommentThread.objects.get(pk=thread_id),
            *Comment.objects.filter(comment_thread_id=thread_id),
        ):
            assert content.is_deleted
            assert content.deleted_at
            assert content.to_dict()["deleted_by"] == MODERATOR
        assert Comment.objects.filter(pk=reply_id).exists()
        assert get_stats(AUTHOR) == {"deleted_threads": 1}
        assert get_stats(LEARNER) == {"deleted_responses": 1, "deleted_replies": 1}

    def test_delete_response(self) -> None:
        """Deleting a response also deletes the replies to it, but not its siblings."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        make_reply(response_id, author_id=AUTHOR)
        other_id = make_response(thread_id)

        api.delete_comment(response_id, COURSE_ID, deleted_by=MODERATOR)

        active = Comment.objects.filter(is_deleted=False)
        assert [str(comment.pk) for comment in active] == [other_id]
        assert Comment.objects.get(pk=response_id).child_count == 0
        assert get_stats(LEARNER) == {"responses": 1, "deleted_responses": 1}
        assert get_stats(AUTHOR) == {"threads": 1, "deleted_replies": 1}

    def test_delete_reply_updates_child_count(self) -> None:
        """Deleting a reply updates the number of replies to the response."""
        response_id = make_response(make_thread())
        make_reply(response_id)
        reply_id = make_reply(response_id)

        api.delete_comment(reply_id, COURSE_ID)

        assert Comment.objects.get(pk=response_id).child_count == 1
        assert Comment.objects.get(pk=reply_id).deleted_by is None

    def test_content_cannot_be_deleted_twice(self) -> None:
        """Deleting content again fails, and keeps who deleted it and when."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        api.delete_comment(response_id, COURSE_ID, deleted_by=LEARNER)
        api.delete_thread(thread_id, COURSE_ID, deleted_by=MODERATOR)

        with pytest.raises(ForumV2RequestError):
            api.delete_thread(thread_id, COURSE_ID, deleted_by=AUTHOR)
        with pytest.raises(ForumV2RequestError):
            api.delete_comment(response_id, COURSE_ID, deleted_by=AUTHOR)

        assert (
            CommentThread.objects.get(pk=thread_id).to_dict()["deleted_by"] == MODERATOR
        )
        assert Comment.objects.get(pk=response_id).to_dict()["deleted_by"] == LEARNER
        assert get_stats(LEARNER) == {"deleted_responses": 1}

    def test_flags_on_deleted_content_are_not_active(self) -> None:
        """Reported content that is deleted doesn't count as reported."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        api.update_comment_flag(response_id, "flag", user_id=AUTHOR)
        api.update_thread_flag(thread_id, "flag", user_id=LEARNER)
        api.update_users_in_course(COURSE_ID)
        assert get_stats(LEARNER)["active_flags"] == 1
        assert list_thread_ids(flagged=True) == [thread_id]

        api.delete_thread(thread_id, COURSE_ID)

        assert "active_flags" not in get_stats(LEARNER)
        assert "active_flags" not in get_stats(AUTHOR)
        assert not list_thread_ids(flagged=True)
        assert AbuseFlagger.objects.count() == 2

    def test_outdated_stats_do_not_become_negative(self) -> None:
        """The stats stay valid if they were out of date before deleting a thread."""
        thread_id = make_thread()
        make_response(thread_id)
        CourseStat.objects.filter(user_id=LEARNER).update(responses=0)
        api.delete_thread(thread_id, COURSE_ID)
        assert get_stats(LEARNER) == {"deleted_responses": 1}


class TestDeletedContentIsHidden:
    """Soft-deleted content must look like it doesn't exist."""

    def test_thread_is_not_found(self) -> None:
        """A deleted thread can't be read or changed, even with its ID."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        api.delete_thread(thread_id, COURSE_ID)

        calls: tuple[Callable[[], Any], ...] = (
            lambda: api.get_thread(thread_id, {"user_id": LEARNER}, COURSE_ID),
            lambda: api.update_thread(thread_id, title="New", course_id=COURSE_ID),
            lambda: api.create_parent_comment(
                thread_id, "Body", LEARNER, COURSE_ID, False, False
            ),
            lambda: api.create_child_comment(
                response_id, "Body", LEARNER, COURSE_ID, False, False
            ),
            lambda: api.update_thread_flag(thread_id, "flag", user_id=LEARNER),
            lambda: api.get_parent_comment(response_id, COURSE_ID),
            lambda: api.update_comment(response_id, body="New", course_id=COURSE_ID),
            lambda: api.update_comment_flag(response_id, "flag", user_id=AUTHOR),
            lambda: api.update_thread_votes(thread_id, LEARNER, "up", COURSE_ID),
            lambda: api.update_comment_votes(response_id, AUTHOR, "up", COURSE_ID),
        )
        for call in calls:
            with pytest.raises(ForumV2RequestError):
                call()

    def test_thread_lists(self) -> None:
        """Deleted threads are left out of every list and count."""
        kept_id, deleted_id = make_thread(), make_thread()
        for thread_id in (kept_id, deleted_id):
            api.create_subscription(LEARNER, thread_id, COURSE_ID)
        api.delete_thread(deleted_id, COURSE_ID)

        assert list_thread_ids() == [kept_id]
        assert list_thread_ids(author_id=AUTHOR) == [kept_id]
        active = api.get_user_active_threads(AUTHOR, COURSE_ID)
        assert [thread["id"] for thread in active["collection"]] == [kept_id]
        subscribed = api.get_user_subscriptions(LEARNER, COURSE_ID)
        assert [thread["id"] for thread in subscribed["collection"]] == [kept_id]
        topics: Any = api.get_commentables_stats(COURSE_ID)
        assert topics == {"course": {"discussion": 1, "question": 0}}
        user = backend.user_to_hash(AUTHOR, {"course_id": COURSE_ID})
        assert user["threads_count"] == 1
        assert api.get_user_post_counts(AUTHOR, COURSE_ID)["thread_count"] == 1

    def test_comments(self) -> None:
        """Deleted comments are left out of their thread and of every count."""
        thread_id = make_thread(thread_type="question")
        response_id = make_response(thread_id)
        kept_reply_id, reply_id = make_reply(response_id), make_reply(response_id)
        deleted_id = make_response(thread_id)
        api.update_comment(deleted_id, endorsed=True, endorsement_user_id=AUTHOR)
        assert not list_thread_ids(unanswered=True)

        api.delete_comment(reply_id, COURSE_ID)
        api.delete_comment(deleted_id, COURSE_ID)

        params = {
            "with_responses": True,
            "recursive": True,
            "merge_question_type_responses": True,
            "user_id": AUTHOR,
        }
        thread = api.get_thread(thread_id, params, COURSE_ID)
        assert [child["id"] for child in thread["children"]] == [response_id]
        replies = thread["children"][0]["children"]
        assert [child["id"] for child in replies] == [kept_reply_id]
        assert thread["resp_total"] == 1
        assert thread["comments_count"] == 2
        assert not thread["endorsed"]
        assert list_thread_ids(unanswered=True) == [thread_id]
        assert api.get_user_comments(LEARNER, COURSE_ID)["comment_count"] == 2

    def test_unresponded(self) -> None:
        """A thread is unresponded if all the responses to it are deleted."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        assert not list_thread_ids(unresponded=True)
        api.delete_comment(response_id, COURSE_ID)
        assert list_thread_ids(unresponded=True) == [thread_id]

    def test_thread_with_deleted_comment(self) -> None:
        """A thread isn't reported, or active for a user, because of a deleted comment."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        api.update_comment_flag(response_id, "flag", user_id=AUTHOR)

        def get_activity() -> tuple[list[str], int, list[str]]:
            threads = api.get_user_threads(course_id=COURSE_ID, count_flagged=True)
            active = api.get_user_active_threads(LEARNER, COURSE_ID)
            return (
                list_thread_ids(flagged=True),
                threads["collection"][0].get("abuse_flagged_count", 0),
                [thread["id"] for thread in active["collection"]],
            )

        assert get_activity() == ([thread_id], 1, [thread_id])
        api.delete_comment(response_id, COURSE_ID)
        assert get_activity() == ([], 0, [])

    def test_unread_count(self) -> None:
        """Deleted comments are not counted as unread."""
        thread_id = make_thread()
        api.mark_thread_as_read(AUTHOR, thread_id)
        response_id = make_response(thread_id)
        assert (
            backend.get_read_states([thread_id], AUTHOR, COURSE_ID)[thread_id][1] == 1
        )
        api.delete_comment(response_id, COURSE_ID)
        assert (
            backend.get_read_states([thread_id], AUTHOR, COURSE_ID)[thread_id][1] == 0
        )

    def test_show_deleted(self) -> None:
        """Deleted content is returned if it is asked for, without marking it as read."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        reply_id = make_reply(response_id)
        api.delete_thread(thread_id, COURSE_ID, deleted_by=MODERATOR)

        params = {
            "with_responses": True,
            "recursive": True,
            "show_deleted": True,
            "user_id": MODERATOR,
        }
        thread = api.get_thread(thread_id, params, COURSE_ID)

        assert thread["is_deleted"]
        assert thread["deleted_at"]
        assert thread["deleted_by"] == MODERATOR
        response = thread["children"][0]
        assert (response["id"], response["is_deleted"]) == (response_id, True)
        assert response["children"][0]["id"] == reply_id
        assert not backend.get_read_states([thread_id], MODERATOR, COURSE_ID)
        comment = api.get_parent_comment(response_id, COURSE_ID, show_deleted=True)
        assert (comment["id"], comment["is_deleted"]) == (response_id, True)


class TestSearchIndex:
    """Soft-deleted content must not be searchable."""

    def test_delete_and_restore(self) -> None:
        """Content is removed from the index when deleted, and added when restored."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        with patch(
            "forum.backends.mysql.api.get_document_search_backend"
        ) as get_search_backend:
            search = get_search_backend.return_value
            api.delete_thread(thread_id, COURSE_ID)
            assert {call.args for call in search.delete_document.call_args_list} == {
                ("comment_threads", int(thread_id)),
                ("comments", int(response_id)),
            }
            api.restore_thread(thread_id, COURSE_ID)
            (index_name, content_id, document), _ = search.index_document.call_args
            assert (index_name, content_id) == ("comment_threads", int(thread_id))
            assert document["title"] == "Title"

    def test_updating_deleted_content_does_not_index_it(self) -> None:
        """Retiring a user changes their deleted content, but must not index it."""
        thread_id = make_thread()
        api.delete_thread(thread_id, COURSE_ID)
        with patch("forum.handlers.get_document_search_backend") as get_search_backend:
            api.retire_user(AUTHOR, "retired")
        assert not get_search_backend.return_value.method_calls
        # Personal data must be removed from deleted content too.
        assert CommentThread.objects.get(pk=thread_id).body != "Body"
        assert CommentThread.objects.get(pk=thread_id).author_username == "retired"

    def test_rebuild(self) -> None:
        """Deleted content is not indexed when the indices are rebuilt."""
        kept_id, deleted_id = make_thread(), make_thread()
        api.delete_thread(deleted_id, COURSE_ID)
        with patch("forum.search.es.helpers.bulk") as bulk:
            # pylint: disable=protected-access
            list(
                ElasticsearchIndexBackend()._import_to_es_from_mysql(
                    CommentThread, "comment_threads"
                )
            )
        assert [action["_id"] for action in bulk.call_args.args[1]] == [kept_id]

    def test_rebuild_meilisearch(self) -> None:
        """Deleted content is not added to the Meilisearch indices either."""
        kept_id, deleted_id = make_thread(), make_thread()
        make_response(deleted_id)
        api.delete_thread(deleted_id, COURSE_ID)
        index = Mock()
        with (
            patch.object(MeilisearchIndexBackend, "initialize_indices"),
            patch.object(MeilisearchIndexBackend, "get_index", return_value=index),
        ):
            MeilisearchIndexBackend().rebuild_indices()
        documents = [
            document
            for call in index.add_documents.call_args_list
            for document in call.args[0]
        ]
        assert [document["id"] for document in documents] == [kept_id]


class TestRestore:
    """Tests for restoring soft-deleted content."""

    def test_restore_thread(self) -> None:
        """Restoring a thread doesn't restore its comments, and keeps its followers."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        api.create_subscription(LEARNER, thread_id, COURSE_ID)
        updated_at = CommentThread.objects.get(pk=thread_id).updated_at
        api.delete_thread(thread_id, COURSE_ID, deleted_by=MODERATOR)

        restored = api.restore_thread(thread_id, COURSE_ID)

        assert restored["id"] == thread_id
        assert not restored["is_deleted"]
        thread = CommentThread.objects.get(pk=thread_id)
        data = thread.to_dict()
        assert (data["deleted_at"], data["deleted_by"]) == (None, None)
        assert thread.updated_at == updated_at
        assert Comment.objects.get(pk=response_id).is_deleted
        assert Subscription.objects.filter(source_object_id=thread_id).exists()
        assert list_thread_ids() == [thread_id]
        assert get_stats(AUTHOR) == {"threads": 1}
        assert get_stats(LEARNER) == {"deleted_responses": 1}

    def test_restore_response_and_replies(self) -> None:
        """Replies are counted once, when they are restored and not with the response."""
        response_id = make_response(make_thread())
        reply_ids = [make_reply(response_id), make_reply(response_id)]
        api.delete_comment(response_id, COURSE_ID)

        api.restore_comment(response_id, COURSE_ID)
        assert Comment.objects.get(pk=response_id).child_count == 0
        assert get_stats(LEARNER) == {"responses": 1, "deleted_replies": 2}

        api.restore_comment(reply_ids[0], COURSE_ID)
        assert Comment.objects.get(pk=response_id).child_count == 1
        assert get_stats(LEARNER) == {
            "responses": 1,
            "replies": 1,
            "deleted_replies": 1,
        }

    def test_restored_comment_is_hidden_while_thread_is_deleted(self) -> None:
        """Restoring a comment doesn't make a deleted thread visible."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        api.delete_thread(thread_id, COURSE_ID)

        api.restore_comment(response_id, COURSE_ID)

        assert not list_thread_ids()
        assert not api.get_user_comments(LEARNER, COURSE_ID)["collection"]
        with pytest.raises(ForumV2RequestError):
            api.get_thread(thread_id, course_id=COURSE_ID)

    def test_restoring_clears_spam(self) -> None:
        """A moderator who restores content has decided that it isn't spam."""
        thread_id = make_thread()
        backend.flag_content_as_spam("CommentThread", thread_id)
        api.delete_thread(thread_id, COURSE_ID)
        assert not api.restore_thread(thread_id, COURSE_ID)["is_spam"]

    def test_only_deleted_content_can_be_restored(self) -> None:
        """Restoring active or unknown content fails."""
        thread_id = make_thread()
        response_id = make_response(thread_id)
        for content_id in (thread_id, "999999"):
            with pytest.raises(ForumV2RequestError):
                api.restore_thread(content_id, COURSE_ID)
        for content_id in (response_id, "999999"):
            with pytest.raises(ForumV2RequestError):
                api.restore_comment(content_id, COURSE_ID)

    def test_restore_when_flag_is_disabled_later(self, soft_delete_flag: Mock) -> None:
        """Disabling soft delete doesn't affect content that was already deleted."""
        thread_id = make_thread()
        api.delete_thread(thread_id, COURSE_ID)
        soft_delete_flag.return_value = False
        assert not list_thread_ids()
        api.restore_thread(thread_id, COURSE_ID)
        assert list_thread_ids() == [thread_id]


class TestUserPosts:
    """Tests for deleting and restoring all the content of a user."""

    def test_delete_and_restore(self) -> None:
        """All of the user's content is deleted and restored, and the stats are right."""
        own_thread_id = make_thread(LEARNER)
        make_response(own_thread_id, AUTHOR)
        anonymous_id = make_thread(LEARNER, anonymous=True)
        other_thread_id = make_thread()
        response_id = make_response(other_thread_id)
        make_reply(response_id)
        counts = {"thread_count": 2, "comment_count": 2}

        assert api.delete_user_posts(LEARNER, COURSE_ID, deleted_by=MODERATOR) == counts

        assert list_thread_ids() == [other_thread_id]
        assert get_stats(LEARNER) == {
            "deleted_threads": 1,
            "deleted_responses": 1,
            "deleted_replies": 1,
        }
        assert get_stats(AUTHOR) == {"threads": 1, "deleted_responses": 1}
        assert api.get_user_post_counts(LEARNER, COURSE_ID, is_deleted=True) == counts
        assert api.get_user_post_counts(LEARNER, COURSE_ID) == {
            "thread_count": 0,
            "comment_count": 0,
        }

        assert api.restore_user_posts(LEARNER, COURSE_ID) == counts

        assert set(list_thread_ids()) == {own_thread_id, anonymous_id, other_thread_id}
        assert Comment.objects.get(pk=response_id).child_count == 1
        assert get_stats(LEARNER) == {"threads": 1, "responses": 1, "replies": 1}
        assert get_stats(AUTHOR) == {"threads": 1, "deleted_responses": 1}

    def test_restore_for_unknown_user(self) -> None:
        """Restoring the content of an unknown user fails."""
        with pytest.raises(ForumV2RequestError):
            api.restore_user_posts("999999", COURSE_ID)


class TestGetDeletedContents:
    """Tests for listing soft-deleted content."""

    def test_pagination(self) -> None:
        """Threads and comments are sorted together, most recently deleted first."""
        thread_id = make_thread(LEARNER)
        response_id = make_response(make_thread())
        other_id = make_thread(LEARNER)
        make_thread(LEARNER)
        api.delete_comment(response_id, COURSE_ID, deleted_by=MODERATOR)
        api.delete_thread(thread_id, COURSE_ID, deleted_by=MODERATOR)
        api.delete_thread(other_id, COURSE_ID, deleted_by=LEARNER)
        api.delete_thread(make_thread(), COURSE_ID)

        first = api.get_deleted_contents(COURSE_ID, LEARNER, page=1, per_page=2)
        second = api.get_deleted_contents(COURSE_ID, LEARNER, page=2, per_page=2)

        assert (first["count"], first["num_pages"], first["page"]) == (3, 2, 1)
        assert [
            (item["type"], item["id"])
            for item in first["collection"] + second["collection"]
        ] == [
            ("thread", other_id),
            ("thread", thread_id),
            ("comment", response_id),
        ]
        # Threads have the same fields as in the list of active threads.
        active_thread = api.get_user_threads(course_id=COURSE_ID)["collection"][0]
        assert set(first["collection"][0]) >= set(active_thread)
        comment = second["collection"][0]
        assert comment["deleted_by"] == MODERATOR
        assert comment["thread_title"] == "Title"
        assert api.get_deleted_contents(COURSE_ID)["count"] == 4
        assert api.get_deleted_contents("course-v1:edX+Other+1")["count"] == 0

    def test_author_of_anonymous_content_is_not_revealed(self) -> None:
        """Anonymous content is listed for the course, but not for its author."""
        thread_id = make_thread(LEARNER, anonymous=True)
        api.delete_thread(thread_id, COURSE_ID)
        assert api.get_deleted_contents(COURSE_ID, LEARNER)["count"] == 0
        contents = api.get_deleted_contents(COURSE_ID)["collection"]
        assert [(item["id"], item["anonymous"]) for item in contents] == [
            (thread_id, True)
        ]

    def test_sort_learners_by_deleted_count(self) -> None:
        """Learners can be sorted by how much of their content is deleted."""
        api.delete_thread(make_thread(LEARNER), COURSE_ID)
        make_thread()
        CourseStat.objects.create(
            user_id=AUTHOR, course_id="course-v1:edX+Other+1", deleted_threads=5
        )

        def get_deleted_counts(sort_key: str) -> list[tuple[str, int]]:
            stats = api.get_user_course_stats(COURSE_ID, sort_key=sort_key)
            return [
                (stat["username"], stat["deleted_threads"])
                for stat in stats["user_stats"]
            ]

        assert get_deleted_counts("deleted") == [("learner", 1), ("author", 0)]
        # By default, the learners with the most active content are first.
        assert get_deleted_counts("") == [("author", 0), ("learner", 1)]


class TestToggle:
    """Tests for checking the waffle flag."""

    def test_waffle_flag(self) -> None:
        """The waffle flag is a course flag, so courses can override it."""
        waffle_utils = Mock()
        modules = {
            "openedx": Mock(),
            "openedx.core": Mock(),
            "openedx.core.djangoapps": Mock(),
            "openedx.core.djangoapps.waffle_utils": waffle_utils,
        }
        spec = find_spec("forum.toggles")
        assert spec and spec.loader
        # Load a separate copy, to not affect how other tests import the module.
        toggles = module_from_spec(spec)
        with patch.dict("sys.modules", modules):
            spec.loader.exec_module(toggles)

        flag = waffle_utils.CourseWaffleFlag
        assert "discussions.enable_soft_delete" in [
            call.args[0] for call in flag.call_args_list
        ]
        result = toggles.is_soft_delete_enabled(COURSE_ID)
        flag.return_value.is_enabled.assert_called_once_with(COURSE_ID)
        assert result == flag.return_value.is_enabled.return_value

    def test_checks_flag_for_course(self) -> None:
        """The flag is checked for the course that the content is in."""
        toggles = Mock()
        toggles.is_soft_delete_enabled.side_effect = lambda key: str(key) == COURSE_ID
        with (
            patch.dict("sys.modules", {"forum.toggles": toggles}),
            patch("forum.toggles", toggles, create=True),
        ):
            assert is_soft_delete_enabled(COURSE_ID)
            assert not is_soft_delete_enabled("course-v1:edX+Other+1")
            assert not is_soft_delete_enabled(None)

    @pytest.mark.parametrize("module", ["openedx", "openedx.core.djangoapps"])
    def test_disabled_outside_the_lms(self, module: str) -> None:
        """Soft delete needs the LMS, because the waffle flag is defined there."""
        error = ModuleNotFoundError(name=module)
        with patch("builtins.__import__", side_effect=error):
            assert not is_soft_delete_enabled(COURSE_ID)

    def test_other_import_errors_are_raised(self) -> None:
        """Content must not be deleted permanently because of an unrelated error."""
        error = ModuleNotFoundError(name="something_else")
        with patch("builtins.__import__", side_effect=error):
            with pytest.raises(ModuleNotFoundError):
                is_soft_delete_enabled(COURSE_ID)


def test_ai_moderation_soft_deletes() -> None:
    """Spam that is deleted automatically can be restored by a moderator."""
    from forum.ai_moderation.service import (  # pylint: disable=import-outside-toplevel
        AIModerationService,
    )

    thread_id = make_thread()
    service = AIModerationService()
    with patch.object(AIModerationService, "ai_moderation_user_id", MODERATOR):
        # pylint: disable=protected-access
        service._delete_content(backend.get_thread(thread_id))

    assert CommentThread.objects.get(pk=thread_id).deleted_by == User.objects.get(
        pk=MODERATOR
    )
    assert api.restore_thread(thread_id, COURSE_ID)["id"] == thread_id

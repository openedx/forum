"""
Native Python APIs for soft-deleted content.
"""

import math
from typing import Any, Optional

from forum.api.comments import get_parent_comment, prepare_comment_api_response
from forum.api.threads import get_thread, prepare_thread_api_response
from forum.backend import get_backend
from forum.constants import FORUM_DEFAULT_PAGE, FORUM_DEFAULT_PER_PAGE
from forum.utils import ForumV2RequestError


def restore_thread(thread_id: str, course_id: Optional[str] = None) -> dict[str, Any]:
    """
    Restore a soft-deleted thread.

    The comments that were deleted with the thread stay deleted. Restore them one by one.

    Parameters:
        thread_id: The ID of the thread to restore.
        course_id: The ID of the course the thread is in.
    Response:
        The details of the restored thread.
    """
    backend = get_backend(course_id)()
    if not backend.restore_thread(thread_id):
        raise ForumV2RequestError(f"Deleted thread does not exist with Id: {thread_id}")
    return get_thread(thread_id, course_id=course_id)


def restore_comment(comment_id: str, course_id: Optional[str] = None) -> dict[str, Any]:
    """
    Restore a soft-deleted response or reply.

    The replies that were deleted with a response stay deleted. Restore them one by one.
    The restored comment is not visible while its thread, or its response, is deleted.

    Parameters:
        comment_id: The ID of the comment to restore.
        course_id: The ID of the course the comment is in.
    Response:
        The details of the restored comment.
    """
    backend = get_backend(course_id)()
    if not backend.restore_comment(comment_id):
        raise ForumV2RequestError(
            f"Deleted comment does not exist with Id: {comment_id}"
        )
    return get_parent_comment(comment_id, course_id=course_id)


def restore_user_posts(user_id: str, course_id: str) -> dict[str, int]:
    """
    Restore all soft-deleted threads and comments authored by user in course.

    Returns the number of threads and comments restored.
    """
    backend = get_backend(course_id)()
    if not backend.get_user(user_id):
        raise ForumV2RequestError(f"user not found with id: {user_id}")
    return backend.restore_user_posts(user_id, course_id)


def get_deleted_contents(
    course_id: str,
    author_id: Optional[str] = None,
    page: int = FORUM_DEFAULT_PAGE,
    per_page: int = FORUM_DEFAULT_PER_PAGE,
) -> dict[str, Any]:
    """
    Get the soft-deleted threads and comments in a course, most recently deleted first.

    The caller must check that the requester is allowed to see deleted content.

    Parameters:
        course_id: The ID of the course.
        author_id: Only include content written by this user. Anonymous content is left
            out, because including it would reveal who wrote it.
        page: The page number, starting at 1.
        per_page: The number of items per page.
    Response:
        The serialized threads and comments, with pagination details. Comments include
        the title of their thread as "thread_title".
    """
    backend = get_backend(course_id)()
    page = max(1, int(page))
    per_page = max(1, int(per_page))
    contents, total = backend.get_deleted_contents(course_id, author_id, page, per_page)
    return {
        "collection": [_serialize_content(content, backend) for content in contents],
        "count": total,
        "num_pages": max(1, math.ceil(total / per_page)),
        "page": page,
    }


def _serialize_content(content: dict[str, Any], backend: Any) -> dict[str, Any]:
    """Serialize a deleted thread or comment."""
    if content["_type"] == "CommentThread":
        return prepare_thread_api_response(content, backend, include_context=True)

    thread = backend.get_thread(content["comment_thread_id"], include_deleted=True)
    return {
        **prepare_comment_api_response(content, backend, exclude_fields=["sk"]),
        "thread_title": thread["title"],
    }

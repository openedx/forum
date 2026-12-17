Enable soft delete
##################

By default, deleting a thread, response or reply removes it permanently. With
soft delete, forum hides the content instead, so that a discussion moderator can
restore it.


Turn it on
**********

Soft delete is controlled by a course waffle flag that is off by default:
``discussions.enable_soft_delete``.

Enable it site-wide in Django admin under ``waffle/flag``, or per course with a
"Waffle flag course override" at
``/admin/waffle_utils/waffleflagcourseoverridemodel/``.

If you disable the flag later, content that was already soft deleted stays
hidden and can still be restored with the Python API. New deletions are permanent.


What to expect
**************

- Deleting a thread also deletes its responses and replies. Deleting a response
  also deletes the replies to it.
- Deleted content is left out of threads, lists, search results and counts, and
  can't be opened with its URL.
- Restoring a thread or a response doesn't restore what was deleted with it.
  Restore those responses and replies separately.
- Spam that AI moderation deletes automatically can also be restored. Restoring
  content clears its spam status.
- Retiring a user also removes their personal data from their deleted content.


Python API
**********

``forum.api`` provides these functions. The caller must check that the requester
is allowed to see or restore deleted content.

``get_deleted_contents(course_id, author_id, page, per_page)``
    List deleted threads and comments, most recently deleted first. Anonymous
    content is left out if you pass ``author_id``.

``restore_thread(thread_id, course_id)``, ``restore_comment(comment_id, course_id)``
    Restore one item.

``restore_user_posts(user_id, course_id)``
    Restore everything a user wrote in a course.

``get_thread(thread_id, {"show_deleted": True}, course_id)``, ``get_parent_comment(comment_id, course_id, show_deleted=True)``
    Open a thread together with its deleted content, or a deleted comment.

Pass ``deleted_by`` to ``delete_thread``, ``delete_comment`` and
``delete_user_posts`` to record who deleted the content.

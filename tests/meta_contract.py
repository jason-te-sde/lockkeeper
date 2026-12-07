"""The behaviour every MetaStore must have; each implementation subclasses this."""

from __future__ import annotations

from lockkeeper.meta import MetaStore, TaskMeta


class MetaContract:
    """Contract tests; a subclass provides the `meta` fixture."""

    def test_tasks_round_trip_and_list_newest_first(self, meta: MetaStore) -> None:
        meta.add_task(TaskMeta("t1", "dana", "req", 1))
        meta.add_task(TaskMeta("t2", "lee", "other", 3))
        meta.add_task(TaskMeta("t3", "sam", "third", 2))
        assert meta.task("t1") == TaskMeta("t1", "dana", "req", 1)
        assert meta.task("nope") is None
        assert [m.task_id for m in meta.tasks()] == ["t2", "t3", "t1"]
        assert [m.task_id for m in meta.tasks(limit=2)] == ["t2", "t3"]

    def test_tasks_can_be_limited_to_one_requester_before_the_limit_applies(
        self, meta: MetaStore
    ) -> None:
        meta.add_task(TaskMeta("old", "dana", "mine", 1))
        for i in range(5):
            meta.add_task(TaskMeta(f"lee{i}", "lee", "theirs", 10 + i))
        assert [m.task_id for m in meta.tasks(limit=3)] == ["lee4", "lee3", "lee2"]
        assert [m.task_id for m in meta.tasks(limit=3, requester="dana")] == ["old"]
        assert [m.task_id for m in meta.tasks(limit=2, requester="lee")] == ["lee4", "lee3"]
        assert meta.tasks(requester="nobody") == []

    def test_requests_are_idempotent_and_close_by_effect_id(self, meta: MetaStore) -> None:
        meta.add_task(TaskMeta("t1", "dana", "req", 1))
        meta.open_request("t1", "e1", "h1", 5)
        meta.open_request("t1", "e1", "h1", 6)
        assert meta.pending_requests() == [("t1", "h1")]
        meta.open_request("t1", "e2", "h2", 6)
        assert meta.pending_requests() == [("t1", "h1"), ("t1", "h2")]
        meta.close_request("e1", 7)
        meta.close_request("e1", 8)
        meta.close_request("nope", 8)
        assert meta.pending_requests() == [("t1", "h2")]
        meta.close_request("e2", 9)
        meta.open_request("t1", "e1", "h1", 9)
        assert meta.pending_requests() == []

    def test_pending_requests_are_oldest_first(self, meta: MetaStore) -> None:
        meta.open_request("t2", "e2", "h2", 20)
        meta.open_request("t1", "e1", "h1", 10)
        meta.open_request("t3", "e3", "h3", 30)
        assert meta.pending_requests() == [("t1", "h1"), ("t2", "h2"), ("t3", "h3")]

    def test_notifications_are_idempotent_and_oldest_first(self, meta: MetaStore) -> None:
        meta.add_notification("n2", "t1", "info", "later", 20)
        meta.add_notification("n1", "t1", "finish", "done", 10)
        meta.add_notification("n1", "t1", "finish", "changed", 11)
        meta.add_notification("n3", "t2", "finish", "elsewhere", 5)
        notes = meta.notifications("t1")
        assert [(n.effect_id, n.kind, n.text, n.at) for n in notes] == [
            ("n1", "finish", "done", 10),
            ("n2", "info", "later", 20),
        ]
        assert all(n.task_id == "t1" for n in notes)
        assert meta.notifications("none") == []

    def test_feedback_replaces_the_earlier_one(self, meta: MetaStore) -> None:
        assert meta.feedback("t1") is None
        meta.set_feedback("t1", "dana", 3, "a", 12)
        meta.set_feedback("t1", "dana", 5, "b", 13)
        fb = meta.feedback("t1")
        assert fb is not None
        assert (fb.task_id, fb.user, fb.score, fb.correction, fb.at) == ("t1", "dana", 5, "b", 13)

    def test_text_survives_unusual_characters(self, meta: MetaStore) -> None:
        text = 'it\'s "quoted"; DROP TABLE lk_tasks; -- é ü \n\ttabs'
        meta.add_task(TaskMeta("t1", "dana", text, 1))
        meta.add_notification("n1", "t1", "finish", text, 2)
        meta.set_feedback("t1", "dana", 4, text, 3)
        assert meta.task("t1") == TaskMeta("t1", "dana", text, 1)
        assert meta.notifications("t1")[0].text == text
        fb = meta.feedback("t1")
        assert fb is not None
        assert fb.correction == text

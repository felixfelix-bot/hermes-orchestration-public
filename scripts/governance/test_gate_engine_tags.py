import sqlite3

import gate_engine as ge


def test_board_tags_reads_completion_comment_when_result_and_body_are_untagged():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        create table tasks (id text primary key, result text, body text);
        create table task_comments (
            task_id text, author text, body text, created_at integer
        );
        insert into tasks values ('t1', '', 'work without a tier declaration');
        insert into task_comments values
            ('t1', 'worker', 'done: shipped the fix\ntags: code', 1);
        """
    )

    assert ge.board_tags(conn, "t1", {"tag_tiers": {"code": {}}}) == ["code"]

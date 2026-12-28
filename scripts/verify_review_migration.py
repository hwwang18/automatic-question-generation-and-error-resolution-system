"""在项目根目录运行 python scripts/verify_review_migration.py，仅使用临时 SQLite 文件。"""
import os
import sys
import tempfile
from pathlib import Path

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def verify(connection):
    from django.db.migrations.executor import MigrationExecutor
    from django.utils.timezone import now
    old = [('db', '0002_attempt_reviewed_in')]
    engine = MigrationExecutor(connection)
    engine.migrate(old)
    app = engine.loader.project_state(old).apps

    def new(model, **kw):
        return app.get_model('db', model).objects.create(**kw)

    u = new('User', id='s', username='s')
    c = new('Course', id='c', name='c')
    cl = new('Classroom', class_id='cls', course=c, teacher=u, name='test')
    kp = new('KnowledgePoint', kp_id='kp', classroom=cl, course=c, title='kp', sources=[])
    w = new('WrongItem', wrong_id='w', student=u, classroom=cl, kp=kp,
            first_wrong_at=now(), last_event_at=now())
    for i in range(4):
        q = new('Question', q_id=f'q{i}', kp=kp, answer='A', stem='s', evidence={},
                status='rejected' if i == 2 else 'active')
        new('VariantAssignment', assignment_id=f'a{i}', wrong=w, question=q, consumed=i == 3)
    engine = MigrationExecutor(connection)
    engine.migrate(engine.loader.graph.leaf_nodes())
    from app.db.models import VariantAssignment
    rows = list(VariantAssignment.objects.order_by('pk').values_list('pk', 'consumed', 'revoked'))
    print(rows)
    assert rows == [('a0', False, True), ('a1', False, False),
                    ('a2', False, True), ('a3', True, False)]
    with connection.cursor() as cur:
        cur.execute("PRAGMA integrity_check")
        assert cur.fetchone() == ("ok",)
        cur.execute("PRAGMA journal_mode")
        assert cur.fetchone() == ("wal",)
    print('0002 -> 0003 PASS; integrity_check=ok; journal_mode=wal')


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d) / 'verify.sqlite3')
        os.environ.update(DJANGO_SETTINGS_MODULE='config.settings', DJANGO_DB_PATH=db,
                          DJANGO_DEBUG='true', LLM_MODE='mock')
        import django
        django.setup()
        from django.db import connection
        if str(connection.settings_dict['NAME']) != db:
            raise RuntimeError("数据库不是预期临时库")
        try:
            verify(connection)
        finally:
            connection.close()

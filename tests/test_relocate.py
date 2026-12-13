import sqlite3


def test_rebase_only_local_copies(tmp_path):
    from app.relocate import relocate
    data = tmp_path / 'data'
    data.mkdir()
    db = sqlite3.connect(data / 'tracker.db')
    db.executescript("""CREATE TABLE document(id INTEGER PRIMARY KEY, pdf_path TEXT, tex_path TEXT);
    CREATE TABLE applyrun(id INTEGER PRIMARY KEY, screenshot TEXT);
    INSERT INTO document VALUES(1,'/old/data/docs/5/test.pdf','/old/data/docs/5/test.tex');
    INSERT INTO applyrun VALUES(2,'/old/data/apply/2/missing.png');""")
    db.commit()
    got = data / 'docs/5/test.pdf'
    got.parent.mkdir(parents=True)
    got.write_bytes(b'%PDF-test')
    assert relocate(db, data, '/old/data', apply=False) == (1, 2)
    assert db.execute('select pdf_path from document').fetchone()[0].startswith('/old/')
    assert relocate(db, data, '/old/data', apply=True) == (1, 2)
    assert db.execute('select pdf_path, tex_path from document').fetchone() == (str(got), None)
    assert db.execute('select screenshot from applyrun').fetchone() == (None,)
    assert relocate(db, data, '/old/data', apply=True) == (0, 0)

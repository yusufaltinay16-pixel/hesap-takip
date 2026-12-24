"""Regression tests. SQLite-backed query contract tests are not PostgreSQL migration tests."""
import sqlite3
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
import katlama_tam_sistem_server as appmod


def record(wid, qty, **kw):
    r=dict(id=wid,worker_id=wid,worker_name=f'Çalışan {wid}',work_date='2026-12-24',
           firm_id_snapshot=1,product_id=1,work_type_id=1,firm_name='Firma',
           product_name='Eşarp',work_name='Katlama',unit='adet',package_size=1,
           counts_product=1,qty=qty,approval_status='pending',approval_note='',approval_revision=0,worker_price=1)
    r.update(kw)
    return r


class ProductionControlTests(unittest.TestCase):
    def setUp(self):
        self.con=sqlite3.connect(':memory:',check_same_thread=False)
        self.con.row_factory=sqlite3.Row
        self.con.executescript("""
            CREATE TABLE entries(id INTEGER PRIMARY KEY, work_date TEXT, worker_id INT, work_type_id INT,
                qty INT, worker_price REAL, approval_status TEXT DEFAULT 'approved',approval_revision INT DEFAULT 0,approval_note TEXT DEFAULT '');
            CREATE VIEW approved_entries AS SELECT * FROM entries WHERE approval_status='approved';
            CREATE TABLE work_types(id INT, counts_product INT);
            CREATE TABLE products(id INT);
            CREATE TABLE deliveries(product_id INT,deliv_date TEXT,firm_qty INT,firm_price REAL);
            CREATE TABLE expenses(exp_date TEXT,amount REAL);
            CREATE TABLE advances(worker_id INT,adv_date TEXT,amount REAL);
            CREATE TABLE payments(worker_id INT,pay_date TEXT,amount REAL);
            CREATE TABLE workers(id INT,name TEXT);
            INSERT INTO workers VALUES(1,'Esen');
            INSERT INTO products VALUES(1);
            INSERT INTO work_types VALUES(1,1);
            INSERT INTO entries(id,work_date,worker_id,work_type_id,qty,worker_price) VALUES(1,'2026-11-30',1,1,100,1);
            INSERT INTO entries(id,work_date,worker_id,work_type_id,qty,worker_price) VALUES(2,'2026-12-24',1,1,200,1);
            INSERT INTO entries VALUES(3,'2026-12-24',1,1,450,1,'pending',0,'');
            INSERT INTO entries VALUES(4,'2026-12-24',1,1,70,1,'rejected',0,'');
            INSERT INTO payments VALUES(1,'2026-12-24',100);
            INSERT INTO advances VALUES(1,'2026-12-24',25);
            INSERT INTO expenses VALUES('2026-12-24',50);
            INSERT INTO deliveries VALUES(1,'2026-12-24',500,2);
        """)
        self.patches=[patch.object(appmod,'rows',self.rows),patch.object(appmod,'one',self.one),patch.object(appmod,'exec_db',self.execute)]
        for p in self.patches:p.start()
    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.con.close()
    def sql(self,q):
        return q.replace('%s','?').replace('::double precision','')
    def rows(self,q,p=()):
        return [dict(r) for r in self.con.execute(self.sql(q),p).fetchall()]
    def one(self,q,p=()):
        result=self.rows(q,p)
        return result[0] if result else None
    def execute(self,q,p=()):
        cur=self.con.execute(self.sql(q),p)
        result=cur.fetchone() if cur.description else None
        self.con.commit()
        return result[0] if result else None
    def review(self,decision='approved',revision=0,eid=3,note=''):
        return appmod.production_review(eid,decision,revision,note,'2026-12-24','day',0,0)
    def test_periods(self):
        self.assertEqual(appmod.production_period('2026-12-24','day'),('2026-12-24','2026-12-25'))
        self.assertEqual(appmod.production_period('2026-12-24','week'),('2026-12-21','2026-12-28'))
        self.assertEqual(appmod.production_period('2026-12-24','month'),('2026-12-01','2027-01-01'))
    def test_historical_balances_and_approval(self):
        before=appmod.calc_summary('2026-12')
        self.assertEqual((before['hakedis'],before['net']),(200,750))
        b=appmod.worker_month_summary_rows('2026-12',1)[0]
        self.assertEqual((b['opening'],b['earned'],b['paid'],b['advance'],b['balance']),(100,200,100,25,175))
        self.review()
        a=appmod.calc_summary('2026-12')
        self.assertEqual((a['hakedis'],a['net']),(650,300))
        self.assertEqual(appmod.worker_month_summary_rows('2026-12',1)[0]['balance'],625)
        self.review() # retry same revision cannot add a second credit
        self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],650)
    def test_reject_retry_and_stale_approval(self):
        self.review('rejected',note='Tekrar say')
        self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],200)
        self.review(revision=0) # stale approval ignored
        self.assertEqual(self.one('SELECT approval_status FROM entries WHERE id=3')['approval_status'],'rejected')
        self.review(revision=1)
        self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],650)
    def test_worker_cannot_review_without_admin(self):
        client=TestClient(appmod.app,base_url='https://testserver')
        response=client.post('/production-control/3/review',data={'decision':'approved','revision':0,'day':'2026-12-24'},follow_redirects=False)
        self.assertEqual(response.status_code,303)
        self.assertEqual(response.headers['location'],'/login')
        self.assertEqual(self.one('SELECT approval_status FROM entries WHERE id=3')['approval_status'],'pending')
    def test_stats_peer_duplicates_and_units(self):
        records=[record(1,1500),record(2,800),record(3,750),record(4,20,unit='paket',package_size=6),
                 record(3,5,id=6),record(7,9999,approval_status='rejected')]
        totals,people,alerts=appmod.production_stats(records)
        self.assertEqual(sum(totals.values()),3075)
        self.assertTrue(any(r['worker_id']==1 and 'medyan' in reason for r,_,reason in alerts))
        self.assertTrue(any(r['worker_id']==3 and 'mükerrer' in reason for r,_,reason in alerts))
        self.assertFalse(any(r['worker_id']==4 for r,_,reason in alerts))
    def test_comparison_packages_and_missing_stage(self):
        inputs=[record(1,100),record(2,10,work_type_id=2,work_name='Paket',unit='paket',package_size=6,counts_product=0)]
        delivered=[dict(firm_id_snapshot=1,product_id=1,firm_name='Firma',product_name='Eşarp',qty=80)]
        configured=[dict(id=3,product_id=1,name='Cırt')]
        output=appmod.production_comparison(inputs,delivered,configured)
        self.assertIn(('Firma','Eşarp','Paket',100,60),output)
        self.assertIn(('Firma','Eşarp','Firma teslimi',100,80),output)
        self.assertIn(('Firma','Eşarp','Cırt',100,0),output)
        inputs[1]['package_size']=1
        self.assertIn(('Firma','Eşarp','Paket',100,None),appmod.production_comparison(inputs,delivered))
    def test_control_page(self):
        fixtures=[record(1,1500),record(2,800),record(3,750)]
        def mock_rows(q,p=()):
            if q.startswith('SELECT id,name FROM firms'): return [{'id':1,'name':'Firma'}]
            if q.startswith('SELECT id,name FROM workers'): return [{'id':1,'name':'Esen'}]
            if 'FROM entries e JOIN workers' in q:return fixtures
            return []
        with patch.object(appmod,'rows',mock_rows),patch.object(appmod,'one',return_value={'n':3,'first':'2026-12-24'}):
            html=appmod.production_control('2026-12-24','day')
        self.assertIn('Üretim ve Çalışan Kontrolü',html)
        self.assertIn('Onay bekliyor',html)
        self.assertIn('3.050',html)
        self.assertIn('name=\'csrf\'',html)
        self.assertIn('name="revision"',html)


# Run against a DISPOSABLE database if TEST_DATABASE_URL is explicitly set.
# Each test creates its own schema and drops only that schema after the test.
import os
import secrets

@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'TEST_DATABASE_URL gerekli (ayrı test veritabanı)')
class PostgresMigrationTests(unittest.TestCase):
    def test_migration_and_real_audit(self):
        import psycopg2
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor
        url=os.environ['TEST_DATABASE_URL']
        schema='production_test_'+secrets.token_hex(8)
        base=psycopg2.connect(url)
        base.autocommit=True
        with base.cursor() as c:c.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        def connection():
            return psycopg2.connect(url,options='-c search_path='+schema,cursor_factory=RealDictCursor)
        try:
            with patch.object(appmod,'db',connection):
                with patch.object(appmod,'initialize_production_control',lambda c:None):
                    appmod.init_db() # unchanged pre-upgrade database
                worker=appmod.exec_db("INSERT INTO workers(name,token,active,created_at) VALUES(%s,%s,1,%s) RETURNING id",('Test çalışan','testtoken',appmod.now_iso()))
                product=appmod.one("SELECT id FROM products WHERE name='Eşarp'")['id']
                work=appmod.exec_db("INSERT INTO work_types(product_id,name,worker_price,counts_product,created_at) VALUES(%s,%s,1,1,%s) RETURNING id",(product,'Katlama',appmod.now_iso()))
                appmod.exec_db("INSERT INTO entries(work_date,worker_id,product_id,work_type_id,qty,firm_price,worker_price,created_at) VALUES(%s,%s,%s,%s,200,0,1,%s)",('2026-12-24',worker,product,work,appmod.now_iso()))
                appmod.init_db()
                appmod.init_db() # migration is repeatable
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],200)
                self.assertEqual(appmod.one('SELECT COUNT(*) AS n FROM entries')['n'],1)
                appmod.worker_add('testtoken','2026-12-24',work,450,1,'')
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],200)
                r=appmod.one("SELECT * FROM entries WHERE approval_status='pending'")
                appmod.production_review(r['id'],'approved',r['approval_revision'],'','2026-12-24','day',0,0)
                appmod.production_review(r['id'],'approved',r['approval_revision'],'','2026-12-24','day',0,0)
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],650)
                self.assertEqual(appmod.worker_month_summary_rows('2026-12',worker)[0]['balance'],650)
                appmod.worker_delete('testtoken',r['id'])
                self.assertEqual(appmod.one('SELECT COUNT(*) AS n FROM entries')['n'],2)
                self.assertEqual(appmod.one("SELECT COUNT(*) AS n FROM audit_log WHERE table_name='entries' AND row_id=%s AND operation='UPDATE' AND after_data->>'approval_status'='approved'",(r['id'],))['n'],1)
        finally:
            with base.cursor() as c:c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
            base.close()

if __name__=='__main__':
    unittest.main()

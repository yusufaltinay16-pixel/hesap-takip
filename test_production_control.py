"""Read-only production versus delivery reporting regression tests."""
import os
import secrets
import unittest
from unittest.mock import patch

import katlama_tam_sistem_server as appmod


def entry(qty,work_type_id=1,name='Katlama',**kw):
    r=dict(day='2026-12-24',firm_id_snapshot=1,product_id=1,firm_name='Firma',
           product_name='Eşarp',work_type_id=work_type_id,work_name=name,
           unit='piece',package_size=1,qty=qty)
    r.update(kw)
    return r


def delivery(qty,**kw):
    r=dict(day='2026-12-24',firm_id_snapshot=1,product_id=1,firm_name='Firma',product_name='Eşarp',qty=qty)
    r.update(kw)
    return r


def work(wid,name,main=0,active=1,product=1):
    return dict(id=wid,product_id=product,name=name,counts_product=main,active=active)


class ComparisonTests(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(appmod.comparison_period('2026-12-24','day'),('2026-12-24','2026-12-25'))
        self.assertEqual(appmod.comparison_period('2026-12-24','week'),('2026-12-21','2026-12-28'))
        self.assertEqual(appmod.comparison_period('2026-12-24','month'),('2026-12-01','2027-01-01'))
        self.assertEqual(appmod.comparison_period('2026-12-24','custom','2026-12-20','2026-12-24'),('2026-12-20','2026-12-25'))
        with self.assertRaises(appmod.HTTPException):
            appmod.comparison_period('2026-12-24','custom','2026-12-24','2026-12-20')
    def test_equal_and_more(self):
        p,o=appmod.compare_work_delivery([entry(800),entry(400),entry(1000,2,'Cırt')],[delivery(1000)],[work(1,'Katlama',1),work(2,'Cırt')])
        self.assertEqual((p[0]['made'],p[0]['delivered'],p[0]['difference']),(1200,1000,200))
        self.assertEqual({r['work']:r['difference'] for r in o},{'Katlama':200,'Cırt':0})
    def test_missing_and_less(self):
        p,o=appmod.compare_work_delivery([], [delivery(1000)], [work(1,'Katlama',1),work(2,'Cırt')])
        self.assertEqual(p[0]['difference'],-1000)
        self.assertEqual([r['difference'] for r in o],[-1000,-1000])
    def test_package_unknown_and_known(self):
        p,o=appmod.compare_work_delivery([entry(10,2,'Paket',unit='package',package_size=6)],[delivery(60)],[work(2,'Paket',1)])
        self.assertEqual(p[0]['difference'],0)
        p,o=appmod.compare_work_delivery([entry(10,2,'Paket',unit='package')],[delivery(60)],[work(2,'Paket',1)])
        self.assertIsNone(p[0]['difference'])
        self.assertEqual(o[0]['unknown'],10)
    def test_firm_snapshot(self):
        e=[entry(100),entry(500,firm_id_snapshot=2,firm_name='Başka firma')]
        p,o=appmod.compare_work_delivery(e,[delivery(200),delivery(500,firm_id_snapshot=2,firm_name='Başka firma')],[work(1,'Katlama',1)])
        self.assertEqual({r['firm']:r['difference'] for r in p},{'Firma':-100,'Başka firma':0})
    def test_ambiguous_main(self):
        p,o=appmod.compare_work_delivery([entry(100),entry(100,2,'Cırt')],[delivery(100)],[work(1,'Katlama'),work(2,'Cırt')])
        self.assertIsNone(p[0]['made'])
        self.assertEqual([r['difference'] for r in o],[0,0])
    def test_period_page(self):
        def mock_rows(q,p=()):
            if 'FROM entries e JOIN firms' in q:
                self.assertEqual(p[:2],('2026-12-20','2026-12-25'))
                self.assertNotIn('approval',q)
                return [entry(1000),entry(200,day='2026-12-23')]
            if 'FROM deliveries d JOIN firms' in q:return [delivery(1000)]
            if 'FROM work_types' in q:return [work(1,'Katlama',1)]
            return []
        with patch.object(appmod,'rows',mock_rows):
            html=appmod.production_control('2026-12-24','custom','2026-12-20','2026-12-24')
        self.assertIn('Gün gün üretim / teslim farkı',html)
        self.assertIn('YAZILAN FAZLA',html)
        self.assertIn('1.200',html)
        self.assertNotIn('Onayla',html)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'Ayrı PostgreSQL test veritabanı gerekli')
class PostgresTests(unittest.TestCase):
    def test_existing_schema_and_employee_crud(self):
        import psycopg2
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor
        url=os.environ['TEST_DATABASE_URL']
        schema='comparison_test_'+secrets.token_hex(8)
        base=psycopg2.connect(url)
        base.autocommit=True
        with base.cursor() as c:c.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        def connection():return psycopg2.connect(url,options='-c search_path='+schema,cursor_factory=RealDictCursor)
        try:
            with patch.object(appmod,'db',connection):
                appmod.init_db()
                # Simulate schema left by the earlier approval release.
                with connection() as con:
                    with con.cursor() as c:
                        c.execute("""ALTER TABLE entries ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'approved';
                          ALTER TABLE entries ADD COLUMN approval_revision BIGINT NOT NULL DEFAULT 0;
                          ALTER TABLE entries ADD COLUMN approval_note TEXT NOT NULL DEFAULT '';
                          CREATE VIEW approved_entries AS SELECT * FROM entries WHERE approval_status='approved'""")
                worker=appmod.exec_db("INSERT INTO workers(name,token,active,created_at) VALUES(%s,%s,1,%s) RETURNING id",('Test çalışan','testtoken',appmod.now_iso()))
                product=appmod.one("SELECT id FROM products WHERE name='Eşarp'")['id']
                work_id=appmod.exec_db("INSERT INTO work_types(product_id,name,worker_price,counts_product,created_at) VALUES(%s,%s,1,1,%s) RETURNING id",(product,'Katlama',appmod.now_iso()))
                appmod.exec_db("INSERT INTO entries(work_date,worker_id,product_id,work_type_id,qty,firm_price,worker_price,created_at,approval_status) VALUES(%s,%s,%s,%s,200,0,1,%s,'pending')",('2026-12-24',worker,product,work_id,appmod.now_iso()))
                appmod.init_db()
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],200)
                appmod.worker_add('testtoken','2026-12-24',work_id,1000,1,'')
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],1200)
                appmod.add_delivery('2026-12-24',product,1000,'')
                html=appmod.production_control('2026-12-24','day')
                self.assertIn('1.200',html)
                self.assertIn('YAZILAN FAZLA',html)
                r=appmod.one("SELECT id FROM entries WHERE qty=1000")
                appmod.worker_edit('testtoken',r['id'],'2026-12-24',work_id,800,1,'')
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],1000)
                self.assertIn('EŞİT',appmod.production_control('2026-12-24','day'))
                appmod.worker_delete('testtoken',r['id'])
                self.assertEqual(appmod.calc_summary('2026-12')['hakedis'],200)
                self.assertIn('YAZILAN EKSİK',appmod.production_control('2026-12-24','day'))
                self.assertEqual(appmod.one('SELECT COUNT(*) AS n FROM entries')['n'],1)
                self.assertEqual(appmod.one("SELECT COUNT(*) AS n FROM audit_log WHERE table_name='entries' AND row_id=%s AND operation='DELETE'",(r['id'],))['n'],1)
        finally:
            with base.cursor() as c:c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
            base.close()


if __name__=='__main__':
    unittest.main()

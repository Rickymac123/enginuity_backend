"""Two simultaneous email campaign signups against a disposable PostgreSQL server."""
from pathlib import Path
import subprocess, tempfile, os
import pytest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlmodel import SQLModel, Session, create_engine, select
from fastapi_users import exceptions
from auth.models import User
from auth.schemas import UserCreate
from auth.registration import create_account
from models.registration_metrics import RegistrationEvent
from models.marketing_attribution import RegistrationAttribution

def test_concurrent_postgres_email_signups_count_once(monkeypatch):
    configured=os.environ.get('MIA_TEST_POSTGRES_ROOT')
    if not configured: pytest.skip('Set MIA_TEST_POSTGRES_ROOT for disposable PostgreSQL acceptance')
    runtime=Path(configured)
    bins=runtime/'lib/postgresql/16/bin'
    monkeypatch.setenv('LD_LIBRARY_PATH',str(runtime/'lib/x86_64-linux-gnu'))
    assert (bins/'initdb').is_file(), 'Disposable PostgreSQL runtime required'
    with tempfile.TemporaryDirectory(prefix='mia-pg-') as td:
        root=Path(td);data=root/'data';sock=root/'sock';sock.mkdir()
        subprocess.run([str(bins/'initdb'),'-D',str(data),'-L',str(runtime/'share/postgresql/16'),'--username=mia_test','--auth=trust','--no-locale','--encoding=UTF8'],check=True,capture_output=True,timeout=20)
        subprocess.run([str(bins/'pg_ctl'),'-D',str(data),'-l',str(root/'pg.log'),'-o',f"-h '' -k {sock} -p 38766",'-w','start'],check=True,capture_output=True,timeout=20)
        engine=None
        try:
            user='mia_test'
            engine=create_engine(f'postgresql+psycopg://{user}@/postgres',connect_args={'host':str(sock),'port':38766})
            SQLModel.metadata.create_all(engine)
            barrier=Barrier(2)
            class RacingSession(Session):
                def exec(self, statement, *args, **kwargs):
                    result=super().exec(statement,*args,**kwargs)
                    if not self.info.get('initial_lookup_done'):
                        self.info['initial_lookup_done']=True
                        barrier.wait(timeout=10)
                    return result
            def signup(campaign):
                payload=UserCreate(email='simultaneous@example.com',password='test-password-long',role='company',first_name='Test',last_name='Person',phone='000',address_line1='Test',address_line2='',city='Test',postcode='TEST',country='UK',marketing_consent=True,marketing_campaign=campaign)
                with RacingSession(engine) as s:
                    try:
                        create_account(s,payload,'synthetic');s.commit();return 'created'
                    except exceptions.UserAlreadyExists:
                        s.rollback();return 'duplicate'
            campaigns=['cp-contractor-introduction-v1','cp-business-introduction-v1']
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(signup,campaigns))
            assert sorted(results)==['created','duplicate']
            with Session(engine) as s:
                assert len(s.exec(select(User)).all())==1
                assert len(s.exec(select(RegistrationEvent)).all())==1
                events=s.exec(select(RegistrationAttribution)).all()
                assert len(events)==1 and events[0].channel in campaigns
                payload=UserCreate(email='rolled-back@example.com',password='test-password-long',role='company',first_name='Test',last_name='Person',phone='000',address_line1='Test',address_line2='',city='Test',postcode='TEST',country='UK',marketing_consent=True,marketing_campaign=campaigns[0])
                create_account(s,payload,'synthetic');s.rollback()
                assert len(s.exec(select(RegistrationAttribution)).all())==1
        finally:
            if engine is not None: engine.dispose()
            subprocess.run([str(bins/'pg_ctl'),'-D',str(data),'-m','immediate','-w','stop'],check=True,capture_output=True,timeout=15)

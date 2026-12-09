import pytest
import httpx
from pydantic import ValidationError
from app import work_radius as wr
from app.routers.company_matches import _match_details
from models.talent import TalentUpdate
from tests.test_search_matching import job, talent

CARDIFF=(51.4816,-3.1791)
LONDON=(51.5074,-0.1278)
COORDS={'CF10 1AA':CARDIFF,'SW1A 1AA':LONDON}

def test_realistic_distance_and_boundary_without_rounding():
    distance=wr.miles_between(CARDIFF,LONDON)
    assert 130 < distance < 135
    j=job(postcode='cf101aa');p=talent(postcode='SW1A 1AA',work_radius_miles=100)
    assert wr.radius_details(j,p,COORDS)['radius_status']=='outside'
    p.work_radius_miles=150
    assert wr.radius_details(j,p,COORDS)['within_work_radius'] is True
    p.work_radius_miles=distance
    assert wr.radius_details(j,p,COORDS)['within_work_radius'] is True
    p.work_radius_miles=distance-0.001
    assert wr.radius_details(j,p,COORDS)['within_work_radius'] is False

def test_zero_same_postcode_and_unknowns():
    j=job(postcode='CF10 1AA');p=talent(postcode='CF10 1AA',work_radius_miles=0)
    assert wr.radius_details(j,p,COORDS)['within_work_radius'] is True
    assert wr.radius_details(j,p,{})['within_work_radius'] is None
    p.postcode=None
    assert wr.radius_details(j,p,COORDS)['radius_status']=='unknown'
    p.work_radius_miles=None
    assert wr.radius_details(j,p,COORDS)['radius_status']=='not_set'

@pytest.mark.parametrize('value',[-1,1001,True,1.5,'10'])
def test_invalid_radius_rejected(value):
    with pytest.raises(ValidationError):TalentUpdate(work_radius_miles=value)

@pytest.mark.parametrize('value',[0,1,1000,None])
def test_valid_radius(value):
    assert TalentUpdate(work_radius_miles=value).work_radius_miles==value

def test_scoring_uses_distance_not_same_town_text():
    j=job(postcode='CF10 1AA',location='Cardiff');p=talent(postcode='SW1A 1AA',work_radius_miles=10)
    assert _match_details(j,p,coordinates=COORDS)['match_percentage']==0
    p.work_radius_miles=150
    assert _match_details(j,p,coordinates=COORDS)['match_percentage']==100
    assert _match_details(j,p,coordinates={})['match_percentage']==0

def test_lookup_caches_normalises_and_does_not_send_identity(monkeypatch):
    wr._cache.clear();calls=[]
    def handler(request):
        import json
        body=json.loads(request.content);calls.append(body)
        assert set(body)=={'postcodes'}
        return httpx.Response(200,json={'result':[{'query':'CF10 1AA','result':{'latitude':CARDIFF[0],'longitude':CARDIFF[1]}}]})
    original=httpx.Client
    monkeypatch.setattr(wr.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    assert wr.lookup_postcodes(['cf101aa','CF10 1AA',None,'invalid'])=={'CF10 1AA':CARDIFF}
    assert wr.lookup_postcodes(['CF10 1AA'])=={'CF10 1AA':CARDIFF}
    assert calls==[{'postcodes':['CF10 1AA']}]
    wr._cache.clear()

@pytest.mark.parametrize('payload',[{'result':None},{'result':[{'query':'CF10 1AA','result':None}]},{'result':[{'query':'CF10 1AA','result':{'latitude':None,'longitude':1}}]}])
def test_malformed_or_unknown_lookup_never_matches(monkeypatch,payload):
    wr._cache.clear();original=httpx.Client
    monkeypatch.setattr(wr.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(lambda r:httpx.Response(200,json=payload)),**kw))
    coords=wr.lookup_postcodes(['CF10 1AA'])
    assert wr.radius_details(job(postcode='CF10 1AA'),talent(postcode='CF10 1AA',work_radius_miles=50),coords)['within_work_radius'] is None
    wr._cache.clear()

def test_timeout_is_unknown_not_failure_or_match(monkeypatch):
    wr._cache.clear();original=httpx.Client
    def timeout(request):raise httpx.ReadTimeout('test')
    monkeypatch.setattr(wr.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(timeout),**kw))
    assert wr.lookup_postcodes(['CF10 1AA'])=={}

from tests.test_agency_assurance import agency_context
from app.routers import company_matches
from auth.models import User
from models.talent import Talent

def test_search_endpoint_and_permissions(agency_context,monkeypatch):
    c,s,active,users=agency_context
    c.app.include_router(company_matches.router)
    active[0]=users[1]
    j=job(postcode='CF10 1AA');s.add(j)
    for ident,code,radius in [(10,'CF10 1AA',10),(11,'SW1A 1AA',10),(12,None,50)]:
        s.add(User(id=ident,email=f'radius-{ident}@example.com',hashed_password='unused',role='professional',is_active=True,is_verified=True))
        s.add(Talent(id=ident,user_id=ident,first_name='Test',last_name=str(ident),profession_category='engineering',profession='Engineer',location='Cardiff',postcode=code,work_radius_miles=radius))
    s.commit();calls=[]
    def lookup(values):calls.append(values);return COORDS
    monkeypatch.setattr(company_matches,'lookup_postcodes',lookup)
    r=c.get('/company/jobs/1/matches');assert r.status_code==200
    results={v['talent_id']:v for v in r.json()}
    assert results[10]['within_work_radius'] is True
    assert results[11]['within_work_radius'] is False
    assert results[12]['within_work_radius'] is None
    assert len(calls)==1
    active[0]=users[0]
    assert c.get('/company/jobs/1/matches').status_code==403
    active[0]=users[1];j.company_id=999;s.add(j);s.commit()
    assert c.get('/company/jobs/1/matches').status_code==403
    j.company_id=2;j.is_archived=True;s.add(j);s.commit()
    assert c.get('/company/jobs/1/matches').status_code==409

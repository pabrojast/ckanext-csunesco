"""Mail is emitted by a new request, never by opening an inbox."""
from types import SimpleNamespace as NS
import hashlib
import pytest
from ckanext.csunesco.logic import reviewer_mail as mail


@pytest.fixture()
def reviewers(monkeypatch):
    rows = [NS(id='a', email=' Admin@example.test ', language='es'),
            NS(id='b', email='admin@example.test', language='en'),
            NS(id='c', email='wrong-address'), NS(id='d', email=None),
            NS(id='e', email='reviewer@example.test', language='ar')]

    class Query:
        def filter_by(self, **kw):
            assert kw == dict(state='active', sysadmin=True)
            return self

        def order_by(self, *args):
            return rows

    monkeypatch.setattr(mail.model.Session, 'query', lambda *_: Query())
    monkeypatch.setattr(mail.model.User, 'get', lambda key: NS(name='qa', fullname='<Alex>'))
    monkeypatch.setattr(mail.db, 'ensure_mappers', lambda: None)
    monkeypatch.setitem(mail.tk.config, 'ckan.site_url', 'https://portal.test/')
    receipts = {}

    class Redis:
        def set(self, key, value, **kw):
            if key in receipts:
                return False
            receipts[key] = value
            return True

        def setex(self, key, ttl, value):
            receipts[key] = value

        def delete(self, key):
            receipts.pop(key, None)

    monkeypatch.setattr(mail.notify, '_recipient_language', lambda uid: 'es' if uid == 'a' else 'ar')
    monkeypatch.setattr(mail, 'connect_to_redis', Redis)
    return rows


@pytest.mark.parametrize('kind,link', [
    ('manager_access', '?tab=managers&q=qa'), ('join_request', '?tab=joins'),
    ('manager_join_request', '?tab=manager_joins'),
    ('project_review', '/citizen-science/projects/p')])
def test_unique_reviewer_per_event_localized_and_escaped(reviewers, monkeypatch, kind, link):
    monkeypatch.setattr(mail, '_pending', lambda n: 'A & B')
    keys = list(mail._recipients('event'))
    assert len(keys) == 2
    assert keys[0] == hashlib.sha256(b'event\0admin@example.test').hexdigest()
    notice = dict(event_id='event', kind=kind, user_id='x', project_id='p', ckan_reviewer_keys=keys)
    sent = []
    monkeypatch.setattr(mail.notify, 'notify_user', lambda *args: sent.append(args) or True)
    mail.deliver(notice)
    mail.deliver(notice)
    assert [x[0] for x in sent] == ['a', 'e']
    assert 'https://portal.test/es/colab/admin' + link in sent[0][2]
    assert 'Revisar solicitud' in sent[0][3] and '&lt;Alex&gt;' in sent[0][3]
    assert 'dir="rtl"' in sent[1][3] and 'A &amp; B' in sent[1][3]


def test_resolved_and_failed_deliveries_are_isolated(reviewers, monkeypatch):
    keys = list(mail._recipients('event'))
    notice = dict(event_id='event', kind='join_request', user_id='x',
                  project_id='p', ckan_reviewer_keys=keys)
    sent = []
    monkeypatch.setattr(mail, '_send', lambda a, *_: sent.append(a.id) or len(sent) > 1)
    monkeypatch.setattr(mail, '_pending', lambda n: None)
    mail.deliver(notice)
    assert not sent
    monkeypatch.setattr(mail, '_pending', lambda n: 'Project')
    with pytest.raises(RuntimeError):
        mail.deliver(notice)
    mail.deliver(notice)
    assert sent == ['a', 'e', 'a']


def test_manager_gate_and_reapplication(monkeypatch):
    queued = []
    monkeypatch.setattr(mail, 'prepare', lambda *args, **kw: kw['event_id'])
    monkeypatch.setattr(mail, 'enqueue', queued.append)
    profile = NS(profile_type='manager', email_verified=False, manager_decision=None,
                 user_id='u', responsibilities_accepted_at='first')
    mail.manager_submitted(profile)
    profile.email_verified = True
    mail.manager_submitted(profile)
    profile.manager_decision = 'rejected'
    mail.manager_submitted(profile)
    profile.manager_decision = None
    profile.responsibilities_accepted_at = 'second'
    mail.manager_submitted(profile)
    assert queued == ['pm:u:first', 'pm:u:second']

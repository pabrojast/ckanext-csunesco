"""Notify active CKAN sysadmins when an item enters a Colab review queue."""
import hashlib
import logging
import re
import uuid
from urllib.parse import urlencode

import ckan.model as model
import ckan.plugins.toolkit as tk
from ckan.lib.redis import connect_to_redis
from rq import Retry

from ckanext.csunesco import db
from ckanext.csunesco.logic import email_templates, notify
from ckanext.csunesco.logic.verification_copy import COPY as BRAND

log = logging.getLogger(__name__)

TABS = {'manager_access': 'managers', 'project_review': 'projects',
        'join_request': 'joins', 'manager_join_request': 'manager_joins'}
COPY = {
    'en': {
        'manager_access': 'New Project Manager application',
        'project_review': 'New project proposal',
        'join_request': 'New request to join a project',
        'manager_join_request': 'New request to join as Project Manager',
        'applicant': 'Requested by', 'organization': 'Organization', 'project': 'Project',
        'cta': 'Review request', 'footer': 'You receive this notice as an IHP-WINS administrator.'},
    'es': {
        'manager_access': 'Nueva solicitud de acceso como gestor de proyectos',
        'project_review': 'Nueva propuesta de proyecto',
        'join_request': 'Nueva solicitud de ingreso a un proyecto',
        'manager_join_request': 'Nueva solicitud de ingreso como gestor de proyecto',
        'applicant': 'Solicitante', 'organization': 'Organización', 'project': 'Proyecto',
        'cta': 'Revisar solicitud', 'footer': 'Recibes este aviso por administrar IHP-WINS.'},
    'fr': {
        'manager_access': 'Nouvelle demande d’accès comme responsable de projet',
        'project_review': 'Nouvelle proposition de projet',
        'join_request': 'Nouvelle demande de participation à un projet',
        'manager_join_request': 'Nouvelle demande de participation comme responsable de projet',
        'applicant': 'Demande de', 'organization': 'Organisation', 'project': 'Projet',
        'cta': 'Examiner la demande', 'footer': 'Vous recevez cet avis en tant qu’administrateur IHP-WINS.'},
    'ar': {
        'manager_access': 'طلب جديد للحصول على صلاحيات مدير مشروع',
        'project_review': 'مقترح مشروع جديد',
        'join_request': 'طلب جديد للانضمام إلى مشروع',
        'manager_join_request': 'طلب جديد للانضمام بصفة مدير مشروع',
        'applicant': 'مقدم الطلب', 'organization': 'المؤسسة', 'project': 'المشروع',
        'cta': 'مراجعة الطلب', 'footer': 'تلقيت هذا الإشعار بصفتك مسؤولاً في IHP-WINS.'},
}


def _recipients(event_id):
    # Same per-event delivery key as Toolbox. Never include the directory
    # in project metadata, queue arguments or callback bodies.
    targets = {}
    admins = model.Session.query(model.User).filter_by(sysadmin=True, state='active')
    for admin in admins.order_by(model.User.id):
        email = (admin.email or '').strip().lower()
        if re.fullmatch(r'[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+', email):
            key = hashlib.sha256((event_id + '\0' + email).encode()).hexdigest()
            targets.setdefault(key, admin)
    return targets


def prepare(kind, user_id, project_id=None, event_id=None):
    event_id = event_id or 'ckan:' + uuid.uuid4().hex
    try:
        # Isolate an optional directory lookup from the submitting transaction.
        with model.Session.begin_nested():
            keys = list(_recipients(event_id))
    except Exception as exc:
        log.warning('Colab reviewer lookup failed: %s', type(exc).__name__)
        return None
    if not keys:
        return None
    return dict(event_id=event_id, kind=kind, user_id=user_id,
                project_id=project_id, ckan_reviewer_keys=keys)


def manager_submitted(profile):
    if (profile.profile_type == 'manager' and getattr(profile, 'email_verified', False)
            and profile.manager_decision is None):
        # A double-click on the verification link must not duplicate mail.
        stamp = profile.responsibilities_accepted_at or profile.created
        enqueue(prepare('manager_access', profile.user_id,
                        event_id='pm:%s:%s' % (profile.user_id, stamp)))


def enqueue(notice):
    """Call after commit only. A failed mail service never undoes a request."""
    if not notice:
        return
    try:
        tk.enqueue_job(deliver, args=[notice], title='Colab review notification',
                       rq_kwargs={'retry': Retry(max=2)})
    except Exception as exc:
        log.warning('Colab queue unavailable, delivering directly: %s', type(exc).__name__)
        try:
            deliver(notice)
        except Exception as error:
            log.warning('Colab fallback delivery failed: %s', type(error).__name__)


def _pending(notice):
    kind, user_id, project_id = notice['kind'], notice['user_id'], notice['project_id']
    if kind == 'manager_access':
        profile = db.get_citizen_scientist(user_id)
        if (not profile or profile.profile_type != 'manager' or not profile.email_verified
                or profile.manager_decision is not None):
            return None
        org = model.Group.get(profile.org_id) if profile.org_id else None
        return (org.title or org.name) if org else profile.org_name_requested or ''
    project = db.get_project(project_id)
    if not project:
        return None
    if kind == 'project_review' and project.status != 'pending':
        return None
    if kind == 'join_request':
        member = db.project_member(project_id, user_id)
        if not member or member.status != 'pending':
            return None
    if kind == 'manager_join_request' and not model.Session.query(db.CsJoinRequest.id).filter_by(
            project_id=project_id, user_id=user_id, requested_role='project_manager',
            status='pending').first():
        return None
    return project.title


def _send(admin, notice, applicant, detail):
    lang = notify._recipient_language(admin.id)
    lang = lang if lang in COPY else 'en'
    words, kind = COPY[lang], notice['kind']
    subject = '[IHP-WINS] ' + words[kind]
    message = words['applicant'] + ': ' + (applicant.fullname or applicant.name)
    if detail:
        label = words['organization' if kind == 'manager_access' else 'project']
        message += '\n' + label + ': ' + detail
    params = {'tab': TABS[kind]}
    if kind == 'manager_access':
        params['q'] = applicant.name
    base = tk.config['ckan.site_url'].rstrip('/')
    if lang != 'en':
        base += '/' + lang
    url = base + '/colab/admin?' + urlencode(params)
    if kind == 'project_review':
        url = base + '/colab/admin/citizen-science/projects/' + str(notice['project_id'])
    html = email_templates.render_notification(
        subject=subject, message=message, cta_label=words['cta'], cta_url=url,
        footer_note=words['footer'], language=lang, brand_name=BRAND[lang]['brand'],
        support_label=BRAND[lang]['support'], site_url=tk.config['ckan.site_url'].rstrip('/'))
    return notify.notify_user(admin.id, subject, message + '\n\n' + url, html)


def deliver(notice):
    """Re-check permissions and pending status. Retry only failed addresses."""
    db.ensure_mappers()
    detail = _pending(notice)
    applicant = model.User.get(notice['user_id'])
    if detail is None or not applicant:
        return
    directory = _recipients(notice['event_id'])
    failed = 0
    try:
        redis = connect_to_redis()
    except Exception:
        redis = None
    for key in notice['ckan_reviewer_keys']:
        admin = directory.get(key)
        if not admin:
            continue
        receipt = 'csunesco:review-mail:' + key
        try:
            if redis and not redis.set(receipt, 'sending', nx=True, ex=300):
                continue
        except Exception:
            redis = None
        try:
            sent = _send(admin, notice, applicant, detail)
        except Exception as exc:
            log.warning('Colab reviewer mail failed: %s', type(exc).__name__)
            sent = False
        if not sent:
            failed += 1
        if redis:
            try:
                if sent:
                    redis.setex(receipt, 7 * 86400, 'sent')
                else:
                    redis.delete(receipt)
            except Exception:
                log.warning('Colab delivery receipt unavailable')
    if failed:
        raise RuntimeError('Colab reviewer deliveries failed: %d' % failed)

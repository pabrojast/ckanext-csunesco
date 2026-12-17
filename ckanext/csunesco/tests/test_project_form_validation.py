"""Wizard checks, affiliation round trips and collaborator identity."""
from types import SimpleNamespace

import pytest
import ckan.model as model
import ckan.plugins.toolkit as tk
from flask import Flask

from ckanext.csunesco import db
from ckanext.csunesco.logic import project_form, validators, views
from ckanext.csunesco.tests.test_project_form_phase1 import actions, session, _ctx, _fake_users, _editor_rows


@pytest.fixture
def form_context(monkeypatch):
    monkeypatch.setattr(validators, '_member_state_names', lambda model: {'chile'})
    monkeypatch.setattr(model.Group, 'get', lambda name: SimpleNamespace(id=name, is_organization=True, state='active'))
    monkeypatch.setattr(project_form.auth, 'can_propose_for_org', lambda *args: True)
    return _ctx()


def test_hidden_and_group_fields_are_checked_before_navigation(form_context):
    _, errors = project_form.validate({'title': 'River', 'short_description': '<p><br></p>',
        'keywords': 'water', 'countries': [], 'point_lat': '0',
        'data_access': 'private'}, form_context)
    assert {'short_description', 'keywords', 'countries', 'water_type', 'water_data_type',
            'point_lng', 'point_radius_km', 'data_access_justification'} <= errors.keys()


def test_external_affiliation_requires_name_and_is_metadata(form_context):
    data, errors = project_form.validate({'title': 'River', 'initiative': '__external__'}, form_context, strict=False)
    assert 'external_initiative_name' in errors
    data, errors = project_form.validate({'title': 'River', 'initiative': '__external__',
        'external_initiative_name': 'Community Rivers'}, form_context, strict=False)
    assert not errors
    assert not data.get('initiative') and data['external_initiative_name'] == 'Community Rivers'


def test_slug_explains_address_ending(form_context):
    _, errors = project_form.validate({'title': 'River', 'slug': 'https://example.org'}, form_context, strict=False)
    assert 'river-monitoring' in errors['slug'][0]
    assert 'https://' in errors['slug'][0]


def test_draft_can_keep_partial_location_and_affiliation(form_context):
    _, errors = project_form.validate({'title': 'Unfinished project', 'initiative': '__external__',
                                      'point_lat': '0'}, form_context, strict=False, draft=True)
    assert not errors


@pytest.mark.parametrize('eligible', [True, False])
def test_only_authorized_proposers_can_save_an_unscoped_draft(monkeypatch, eligible):
    auth = project_form.auth
    monkeypatch.setattr(auth, '_is_sysadmin', lambda context: False)
    monkeypatch.setattr(auth, 'can_propose_project', lambda context: eligible)
    assert auth.csunesco_project_request_create(_ctx(csunesco_draft=True), {})['success'] is eligible
    # Final submissions and a forged data flag still require an organization.
    assert not auth.csunesco_project_request_create(_ctx(), {'csunesco_draft': True})['success']


def test_external_name_roundtrips_without_adding_a_group(actions, session):
    created = actions.csunesco_project_request_create(_ctx(), {
        'title': 'Community project', 'external_initiative_name': 'Community Rivers'})
    assert not created['initiative_group']
    assert created['external_initiative_name'] == 'Community Rivers'
    with pytest.raises(tk.ValidationError):
        actions.csunesco_project_update(_ctx(), {'id': created['id'], 'initiative': 'riverwatch'})
    updated = actions.csunesco_project_update(_ctx(), {'id': created['id'],
        'external_initiative_name': 'Updated community'})
    assert views._project_to_form(updated)['initiative'] == '__external__'
    cleared = actions.csunesco_project_update(_ctx(), {'id': created['id'], 'external_initiative_name': ''})
    assert not cleared.get('external_initiative_name')


def test_owner_is_not_added_as_editor_and_inactive_users_are_rejected(actions, session, monkeypatch):
    _fake_users(monkeypatch, {'owner', 'other'})
    created = actions.csunesco_project_request_create(_ctx('uid-owner'), {
        'title': 'River', 'editors': ['owner', 'other']})
    assert created['editors'] == ['other']
    assert _editor_rows(session, created['id']) == ['uid-other']
    monkeypatch.setattr(model.User, 'get', lambda name: SimpleNamespace(id='inactive', name=name, state='deleted'))
    with pytest.raises(tk.ValidationError):
        actions.csunesco_project_request_create(_ctx(), {'title': 'River', 'editors': ['removed']})


def test_step_endpoint_filters_errors_and_performs_no_creation(form_context, monkeypatch):
    app = Flask(__name__)
    from flask_babel import Babel
    Babel(app)
    monkeypatch.setattr(project_form, 'authorized_context', lambda project_id: (form_context, None))
    with app.test_request_context('/project/validate', method='POST', data={'step': '2', 'title': 'River', 'keywords': 'water'}):
        result = views.project_validate().get_json()
    assert result['valid'] is False and result['step'] == '2'
    assert 'keywords' in result['errors']
    assert 'organization_id' not in result['errors'] and 'short_description' not in result['errors']


def test_validation_endpoint_requires_csrf(monkeypatch):
    from flask_wtf import CSRFProtect
    from ckanext.csunesco import blueprint
    app = Flask(__name__)
    app.secret_key = 'only-for-tests'
    csrf = CSRFProtect(app)
    app.add_url_rule('/project/validate', view_func=blueprint.project_validate, methods=['POST'])
    csrf.exempt(blueprint.project_validate)  # CKAN exempts plugin blueprints globally.
    monkeypatch.setattr(views, 'project_validate', lambda: 'must not be called')
    assert app.test_client().post('/project/validate').status_code == 400


def test_editor_search_uses_fullname_excludes_inactive_and_bounds_results(session, monkeypatch):
    from ckan.model.user import user_table
    import sqlalchemy as sa
    monkeypatch.setattr(user_table.c.plugin_extras, 'type', sa.JSON())
    user_table.create(session.get_bind())
    for i in range(25):
        session.add(model.User(name='collaborator-%02d' % i, fullname='River Collaborator %s' % i,
                               email='hidden-%s@example.test' % i, state='active'))
    session.add(model.User(name='removed', fullname='River Collaborator Removed', state='deleted'))
    session.commit()
    monkeypatch.setattr(project_form, 'authorized_context', lambda project_id: (_ctx(), None))
    app = Flask(__name__)
    with app.test_request_context('/project/editor-options?q=River'):
        found = views.project_editor_options().get_json()['results']
    assert len(found) == 20
    assert all(set(row) == {'name', 'fullname'} and row['name'] != 'removed' for row in found)
    with app.test_request_context('/project/editor-options?q=hidden-0@example.test'):
        assert not views.project_editor_options().get_json()['results']


@pytest.mark.parametrize('user,expected', [(None, 401), (SimpleNamespace(state='active'), 403)])
def test_readonly_helpers_require_proposal_authority(monkeypatch, user, expected):
    from flask import g
    from flask_babel import Babel
    from werkzeug.exceptions import HTTPException
    app = Flask(__name__)
    app.secret_key = 'only-for-tests'
    Babel(app)
    monkeypatch.setattr(project_form.auth, '_user_obj', lambda context: user)
    monkeypatch.setattr(project_form.auth, 'can_propose_project', lambda context: False)
    with app.test_request_context('/project/validate'):
        g.user = '' if user is None else 'outsider'
        with pytest.raises(HTTPException) as error:
            project_form.authorized_context()
        assert error.value.code == expected


def test_toolbox_preflight_uses_applicant_and_portal_form(monkeypatch, form_context):
    from ckanext.csunesco.logic import pathways, registration_profile
    author = SimpleNamespace(id='u1')
    monkeypatch.setattr(pathways, 'actor', lambda ctx, data: (form_context, author))
    monkeypatch.setattr(pathways, 'require_registered', lambda user: None)
    monkeypatch.setattr(pathways.auth, 'can_propose_project', lambda ctx: ctx is form_context)
    monkeypatch.setattr(registration_profile, 'pending_manager', lambda user: None)
    monkeypatch.setattr(views, '_organization_choices', lambda eligible_only, context:
                        [{'name': 'org'}] if eligible_only and context is form_context else [])
    assert pathways.csunesco_project_request_options({}, {})['organizations'] == [{'name': 'org'}]
    assert pathways.csunesco_project_request_editors({}, {'q': ' a '}) == {'results': []}
    monkeypatch.setattr(project_form, 'editor_options', lambda q: [{'name': q}])
    assert pathways.csunesco_project_request_editors({}, {'q': 'ana'}) == {'results': [{'name': 'ana'}]}
    result = pathways.csunesco_project_request_validate({}, {'proposal': {'title': 'River'}})
    assert {'keywords', 'organization_id', 'water_data_type', 'countries'} <= result['errors'].keys()
    monkeypatch.setattr(pathways.auth, 'can_propose_project', lambda ctx: False)
    with pytest.raises(tk.NotAuthorized):
        pathways.csunesco_project_request_options({}, {})
    with pytest.raises(tk.NotAuthorized):
        pathways.csunesco_project_request_editors({}, {'q': 'ana'})


def test_toolbox_pending_organization(monkeypatch, form_context):
    from ckanext.csunesco.logic import pathways, registration_profile
    pending = SimpleNamespace(org_id=None, org_name_requested='New NGO')
    monkeypatch.setattr(pathways, '_proposal_author', lambda ctx, data: (form_context, object()))
    monkeypatch.setattr(registration_profile, 'pending_manager', lambda user: pending)
    assert pathways.csunesco_project_request_options({}, {}) == {
        'requested_organization': 'New NGO', 'organizations': []}
    fields = {'proposal': {'title': 'River', 'organization_id': 'other'}}
    assert 'organization_id' in pathways.csunesco_project_request_validate({}, fields)['errors']


def test_full_toolbox_form_is_valid_with_json_lists(monkeypatch, form_context):
    from ckanext.csunesco.logic import pathways, registration_profile
    form_context['model'] = model
    monkeypatch.setattr(pathways, '_proposal_author', lambda ctx, data: (form_context, object()))
    monkeypatch.setattr(registration_profile, 'pending_manager', lambda user: None)
    body = dict(title='River', slug='river-survey', short_description='Community sampling',
        initiative='', external_initiative_name='', countries=['chile'], keywords=['water', 'local'],
        water_type=['River'], water_data_type=['Physical water quality'], geographic_extent='National',
        participation_mode='limited', allowed_participants=['lucia', 'marcos'], activity_status=['Active'],
        data_access='public', lead_partner_type='University', organization_id='org', lead_organisation='Water Lab',
        image_url='', heading_image_url='', heading_focal_x=50, heading_focal_y=50)
    assert pathways.csunesco_project_request_validate({}, {'proposal': body}) == {'errors': {}}
    monkeypatch.setattr(registration_profile, 'pending_manager',
                        lambda user: SimpleNamespace(org_id=None, org_name_requested='Water Lab'))
    del body['organization_id']
    assert pathways.csunesco_project_request_validate({}, {'proposal': body}) == {'errors': {}}

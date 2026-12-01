"""T3 enabled on the host but no server running (DVW-36)."""
import errno
import os
import time

import pytest

from app.activity import ActivityObserver, WorkspaceActivity
from app.activity_history import ActivityHistory
from app.config import Settings
from app.docker_inspect import DockerInspector
from app.models import Workspace
from app.stopper import Stopper
from app.t3_envs import t3_enabled
from tests.test_activity import mature, sample, signals, tick, ws
from tests.test_activity_inspector import container
from tests.test_resolver import _inspector

# What every released client accepts (tui/dvw_tui/client.py before DVW-36).
OLD_STATES = {'active', 'idle', 'always-on', 'unknown', 'stopped'}
OLD_REASONS = {'tmux', 'cursor', 'vscode', 'terminal', 'agent', 't3'}


def enable(root, ws_id='w'):
    f = root / ws_id / 'aicoding' / 'enabled'
    f.parent.mkdir(parents=True, exist_ok=True)
    f.touch()
    return f


# ---- the host file ---------------------------------------------------------

def test_enabled_follows_the_file(t3_envs):
    assert t3_enabled(t3_envs, 'w') == (False, None)
    f = enable(t3_envs)
    assert t3_enabled(t3_envs, 'w') == (True, None)
    f.unlink()
    assert t3_enabled(t3_envs, 'w') == (False, None)


def test_default_root_and_switching_the_check_off(monkeypatch):
    monkeypatch.delenv('CATALOG_T3_ENVS_DIR')
    monkeypatch.setenv('HOME', '/home/someone')
    assert str(Settings().t3_envs_root) == '/home/someone/devpod/t3-envs'
    assert Settings(t3_envs_dir='').t3_envs_root is None
    assert t3_enabled(None, 'w') == (False, None)


@pytest.mark.parametrize('ws_id', ['.', '..', '', 'a/b', '../w', '/etc', 'w\n', 'w\0'])
def test_traversal_is_impossible_and_blocks(t3_envs, ws_id, monkeypatch):
    enable(t3_envs / 'x', '..')      # <root>/aicoding/enabled, what '.' would reach
    monkeypatch.setattr(os, 'lstat', lambda *a, **k: pytest.fail('touched the filesystem'))
    assert t3_enabled(t3_envs, ws_id) == (None, 't3 enabled file: unsafe workspace id')


def test_dots_inside_an_id_are_fine(t3_envs):
    enable(t3_envs, '..a.b')
    assert t3_enabled(t3_envs, '..a.b') == (True, None)


@pytest.mark.parametrize('code', [errno.EACCES, errno.EIO, errno.ELOOP, errno.ESTALE,
                                  errno.ENOTDIR])
def test_every_other_stat_error_is_unknown(t3_envs, monkeypatch, code):
    def broken(*a, **k):
        raise OSError(code, 'secret detail')
    monkeypatch.setattr(os, 'lstat', broken)
    enabled, why = t3_enabled(t3_envs, 'w')
    assert enabled is None and why.startswith('t3 enabled file: ') and 'secret' not in why


def test_a_file_where_a_folder_belongs_is_unknown(t3_envs):
    (t3_envs / 'w').touch()
    assert t3_enabled(t3_envs, 'w') == (None, 't3 enabled file: NotADirectoryError')


@pytest.mark.parametrize('make', [
    lambda f: f.mkdir(), lambda f: os.mkfifo(f), lambda f: f.symlink_to('/nowhere'),
    lambda f: f.symlink_to(__file__)])
def test_only_a_regular_file_counts(t3_envs, make):
    f = t3_envs / 'w' / 'aicoding' / 'enabled'
    f.parent.mkdir(parents=True)
    make(f)
    assert t3_enabled(t3_envs, 'w') == (None, 't3 enabled file: not a regular file')


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores permissions')
def test_unreadable_folder_is_unknown(t3_envs):
    enable(t3_envs)
    (t3_envs / 'w').chmod(0)
    try:
        assert t3_enabled(t3_envs, 'w') == (None, 't3 enabled file: PermissionError')
    finally:
        (t3_envs / 'w').chmod(0o700)


# ---- the inspector, which both the pass and the recheck use ----------------

def test_inspector_reports_enabled_per_workspace(monkeypatch, t3_envs):
    enable(t3_envs)
    s, absent = _inspector([container()], monkeypatch).activity_many(['w', 'other'])
    assert s.t3_enabled is True and absent.t3_enabled is False


def test_inspector_stat_error_becomes_the_diagnosis(monkeypatch, t3_envs):
    (t3_envs / 'w').touch()
    s, = _inspector([container()], monkeypatch).activity_many(['w'])
    assert s.t3_enabled is None and s.diagnosis == 't3 enabled file: NotADirectoryError'


def test_probe_note_and_stat_error_are_both_kept(monkeypatch, t3_envs):
    (t3_envs / 'w').touch()
    s, = _inspector([container(partial=True)], monkeypatch).activity_many(['w'])
    assert s.diagnosis == 'partial probe report; t3 enabled file: NotADirectoryError'


async def test_file_written_between_the_pass_and_the_stop_blocks_it(monkeypatch, t3_envs):
    """The real inspector, observer and stopper, with the file as the only change."""
    inspector = _inspector([container()], monkeypatch)
    stops = []
    monkeypatch.setattr(DockerInspector, 'stop_container',
                        lambda self, cid, grace: stops.append(cid))
    observer = ActivityObserver(enforce=True)
    w = Workspace(id='w', repo='r', branch='main')
    stopper = Stopper(observer, inspector, enforce=True)
    base = time.monotonic()

    def observe_an_hour():
        for age in range(3600, -1, -30):
            s, = inspector.activity_many(['w'])
            s.sampled_at = None
            observer.update([w], [s], now=base - age)
        stopper._clock = lambda: base
        assert observer.views([w], now=base)[0].remaining_seconds == 0

    observe_an_hour()
    f = enable(t3_envs)
    stopper._clock = time.monotonic
    await stopper.run_pass([w])
    view = observer.views([w])[0]
    assert stops == [] and view.t3 == 'down' and view.state != 'idle'

    f.unlink()
    observer.reset('w')
    base = time.monotonic()
    observe_an_hour()
    stopper._clock = time.monotonic
    await stopper.run_pass([w])
    assert stops == ['c']            # the file was the only thing in the way


async def test_stat_error_at_the_final_recheck_blocks_the_stop(monkeypatch, t3_envs):
    inspector = _inspector([container()], monkeypatch)
    stops = []
    monkeypatch.setattr(DockerInspector, 'stop_container',
                        lambda self, cid, grace: stops.append(cid))
    observer = ActivityObserver(enforce=True)
    w = Workspace(id='w', repo='r', branch='main')
    base = time.monotonic()
    for age in range(3600, -1, -30):
        observer.update([w], [sample()], now=base - age)
    (t3_envs / 'w').touch()
    await Stopper(observer, inspector, enforce=True).run_pass([w])
    assert stops == [] and observer.views([w])[0].state == 'unknown'


# ---- the observer ----------------------------------------------------------

def test_reads_as_t3_down_not_idle():
    r = tick(ActivityObserver(), 0, [sample(t3_enabled=True)])
    assert r.t3 == 'down' and r.always_on is False
    assert r.state == 'unknown' and r.idle_seconds is None and r.remaining_seconds is None


@pytest.mark.parametrize('servers', [0, None])
def test_enabling_drops_earned_credit_without_the_unknown_tolerance(servers):
    o = ActivityObserver()
    mature(o)
    tick(o, 3630, [sample(t3_enabled=True, signals=signals(t3_servers=servers))])
    assert tick(o, 3660).remaining_seconds == 3600


@pytest.mark.parametrize('kw', [{'t3_enabled': None}, {'t3_enabled': None, 'note': 'x'}])
def test_unreadable_is_never_idle(kw):
    o = ActivityObserver()
    for t in range(0, 7200, 30):
        r = tick(o, t, [sample(**kw)])
        assert r.state == 'unknown' and r.t3 == 'unknown' and r.remaining_seconds is None


def test_a_sample_that_never_measured_the_file_cannot_be_idle():
    from app.activity import ActivitySample
    s = sample()
    r = tick(ActivityObserver(), 0, [ActivitySample(
        'w', s.container_id, s.started_at, True, s.signals)])
    assert r.state == 'unknown'


def test_session_activity_still_shows_while_t3_is_down():
    r = tick(ActivityObserver(), 0, [sample(t3_enabled=True, signals=signals(agents=1))])
    assert (r.state, r.reasons, r.t3) == ('active', ['agent'], 'down')


@pytest.mark.parametrize('always_on, kw, state, t3', [
    (True, {}, 'always-on', 'off'),
    (True, {'signals': signals(t3_servers=1)}, 'always-on', 'running'),
    (True, {'t3_enabled': True}, 'always-on', 'down'),
    (False, {'signals': signals(t3_servers=1)}, 'always-on', 'running'),
    (False, {'t3_enabled': True}, 'unknown', 'down'),
    (False, {}, 'idle', 'off'),
    (False, {'running': False, 't3_enabled': True}, 'stopped', 'down'),
    (False, {'t3_enabled': True, 'signals': signals(t3_servers=None)}, 'unknown', 'unknown'),
])
def test_flag_and_t3_are_reported_separately(always_on, kw, state, t3):
    r = tick(ActivityObserver(), 0, [sample(**kw)], workspace=ws(always_on=always_on))
    assert (r.always_on, r.state, r.t3) == (always_on, state, t3)


def test_view_without_an_observation_still_names_the_flag():
    v, = ActivityObserver().views([ws(always_on=True)])
    assert (v.always_on, v.state, v.t3) == (True, 'always-on', 'unknown')


def test_history_explains_t3_and_flag_changes(tmp_path):
    h = ActivityHistory(tmp_path / 'h.jsonl')
    o = ActivityObserver(history=h)
    tick(o, 0, [sample(signals=signals(t3_servers=1))])
    tick(o, 30, [sample(t3_enabled=True)])
    tick(o, 60, [sample(t3_enabled=True)])
    tick(o, 90, [sample(t3_enabled=True)], workspace=ws(always_on=True))
    tick(o, 120, workspace=ws(always_on=True))
    tick(o, 150)
    assert [(e.state, e.t3, e.always_on) for e in h.tail()] == [
        ('always-on', 'running', False), ('unknown', 'down', False),
        ('always-on', 'down', True), ('always-on', 'off', True), ('idle', 'off', False)]


def test_a_changed_t3_error_is_one_event_even_when_the_state_stays_unknown(tmp_path):
    h = ActivityHistory(tmp_path / 'h.jsonl')
    o = ActivityObserver(history=h)
    failed = dict(signals={}, note='no probe report')
    denied = dict(t3_enabled=None, t3_error='t3 enabled file: PermissionError')
    steps = [dict(failed), {**failed, **denied}, {**failed, **denied}, None,
             {**failed, **denied}, denied, dict(failed)]
    for i, kw in enumerate(steps):      # None: a pass without any sample
        tick(o, i * 30, [] if kw is None else [sample(**kw)])
    assert [(e.state, e.note) for e in h.tail()] == [
        ('unknown', 'no probe report'),
        ('unknown', 'no probe report; t3 enabled file: PermissionError'),
        ('unknown', 'no probe report')]


def test_history_written_before_these_fields_still_reads(tmp_path):
    path = tmp_path / 'h.jsonl'
    path.write_text('{"at":1,"workspace_id":"w","event":"change","state":"idle"}\n')
    e, = ActivityHistory(path).tail()
    assert e.t3 is None and e.always_on is None


# ---- wire compatibility ----------------------------------------------------

def test_new_states_stay_inside_what_old_clients_accept():
    fields = WorkspaceActivity.model_fields
    assert set(fields['state'].annotation.__args__) == OLD_STATES
    assert set(fields['reasons'].annotation.__args__[0].__args__) == OLD_REASONS


def test_activity_endpoint_serves_the_separate_fields(client, store):
    from app.deps import get_activity_observer
    o = ActivityObserver()
    client.app.dependency_overrides[get_activity_observer] = lambda: o
    client.post('/v1/workspaces', json={'id': 'w', 'repo': 'r', 'branch': 'main'})
    o.update(store.list_workspaces(), [sample(t3_enabled=True)])
    row, = client.get('/v1/containers/activity').json()
    assert (row['state'], row['reasons'], row['t3'], row['always_on']) == (
        'unknown', [], 'down', False)


# ---- the stored flag -------------------------------------------------------

def test_recreate_snapshot_patch_keeps_the_flag(client):
    client.post('/v1/workspaces', json={'id': 'w', 'repo': 'r', 'branch': 'main'})
    client.patch('/v1/workspaces/w', json={'always_on': True})
    r = client.patch('/v1/workspaces/w', json={'uid': 'u2', 'devpod_state': {'uid': 'u2'}})
    assert r.json()['always_on'] is True
    assert client.post('/v1/workspaces/w/touch').json()['always_on'] is True
    assert client.get('/v1/workspaces/w').json()['always_on'] is True


def test_delete_then_create_returns_the_flag_off(client):
    """Why `dvw rm` announces the loss."""
    body = {'id': 'w', 'repo': 'r', 'branch': 'main'}
    client.post('/v1/workspaces', json=body)
    client.patch('/v1/workspaces/w', json={'always_on': True})
    client.delete('/v1/workspaces/w')
    assert client.post('/v1/workspaces', json=body).json()['always_on'] is False

import pytest

from app import agent_cli


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(agent_cli, 'call', lambda m, p, **kw: seen.append((m, p, kw)) or (200, {}))
    return seen


@pytest.mark.parametrize('argv,expected', [
    (['jobs', '--status', 'shortlisted', '--min-score', '4'], ('GET', '/jobs')),
    (['prepare', '7'], ('POST', '/jobs/7/prepare')),
    (['submit', '3'], ('POST', '/runs/3/submit')),
    (['approve', '7', '--resume', '1', '--cover', '2'], ('POST', '/jobs/7/approve')),
    (['batch', '--status', 'shortlisted', '--min-score', '4', '--limit', '2'], ('POST', '/batch')),
])
def test_commands_map_to_the_local_api(calls, argv, expected):
    agent_cli.run(argv)
    assert calls[-1][:2] == expected


def test_submit_confirms_the_same_run_and_batch_previews_by_default(calls):
    agent_cli.run(['submit', '3'])
    assert calls[-1][2]['body'] == {'confirm_run_id': 3}
    agent_cli.run(['batch', '--status', 'shortlisted', '--min-score', '4', '--limit', '2'])
    assert calls[-1][2]['body']['execute'] is False


def test_unreachable_tracker_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(agent_cli, 'base_url', lambda: 'http://127.0.0.1:9')
    with pytest.raises(SystemExit) as e:
        agent_cli.main(['info'])
    assert e.value.code == 2 and 'not reachable' in capsys.readouterr().out

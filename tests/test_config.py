import os
from contextlib import contextmanager

from ado_plugin.config import Config, QueryWatch, parse_query_watches


@contextmanager
def env(**kw):
    old = {k: os.environ.get(k) for k in kw}
    try:
        for k, v in kw.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_defaults_and_base_url():
    with env(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG="myorg", ADO_PROJECTS=None,
             PLUGIN_EVENTS=None):
        cfg = Config.from_env()
    assert cfg.ado_org == "myorg"
    assert cfg.base_url == "https://dev.azure.com/myorg"
    assert cfg.projects == ()
    assert cfg.plugin_events == ("workitems", "pullrequests", "pipelines")
    assert cfg.plugin_name == "azuredevops" and cfg.plugin_title == "Azure DevOps"
    assert not cfg.plugin_enabled


def test_org_required_to_serve():
    with env(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG=None):
        try:
            Config.from_env()
            assert False, "expected SystemExit without ADO_ORG"
        except SystemExit:
            pass


def test_projects_and_disabled_tools_csv():
    with env(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG="myorg", ADO_PROJECTS="Web, Platform ,",
             ADO_PLUGIN_DISABLED_TOOLS="wi_create,pr_comment"):
        cfg = Config.from_env()
    assert cfg.projects == ("Web", "Platform")
    assert cfg.disabled_tools == ("wi_create", "pr_comment")


def test_read_only_is_off_by_default_and_on_for_anything_but_a_plain_no():
    base = dict(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG="myorg")
    with env(**base, ADO_PLUGIN_READ_ONLY=None):
        assert Config.from_env().read_only is False
    for off in ("", " ", "0", "false", "False", "no", "off"):
        with env(**base, ADO_PLUGIN_READ_ONLY=off):
            assert Config.from_env().read_only is False, off
    for on in ("1", "true", "TRUE", "yes", "on", "enabled", "ture"):
        with env(**base, ADO_PLUGIN_READ_ONLY=on):
            assert Config.from_env().read_only is True, on


def test_pat_required_to_serve_but_not_for_check():
    with env(ADO_PAT=None, MCP_BEARER_TOKEN="b", ADO_ORG="myorg"):
        try:
            Config.from_env()
            assert False, "expected SystemExit"
        except SystemExit:
            pass


def test_bearer_required_to_serve_not_for_check():
    with env(ADO_PAT="pat", MCP_BEARER_TOKEN=None, ADO_ORG="myorg"):
        try:
            Config.from_env()
            assert False, "expected SystemExit"
        except SystemExit:
            pass
        # check tolerates a missing bearer token
        cfg = Config.from_env(require_bearer=False)
        assert cfg.ado_pat == "pat" and cfg.bearer_token == ""


def test_mentions_are_opt_in_and_have_their_own_interval():
    base = dict(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG="myorg")
    with env(**base, PLUGIN_EVENTS=None, PLUGIN_MENTIONS_POLL_SECONDS=None):
        cfg = Config.from_env()
    assert "mentions" not in cfg.plugin_events and cfg.plugin_mentions_poll_seconds == 60
    with env(**base, PLUGIN_EVENTS="workitems, Mentions", PLUGIN_MENTIONS_POLL_SECONDS="300"):
        cfg = Config.from_env()
    assert cfg.plugin_events == ("workitems", "mentions")
    assert cfg.plugin_mentions_poll_seconds == 300


def test_query_watches_from_json():
    raw = """[
      {"name": "stale-features", "title": " Waits too long ", "project": "Web",
       "wiql": " SELECT [System.Id] FROM WorkItems WHERE [System.State] = 'Defined' "},
      {"name": "mine", "wiql": "q", "on": "change", "poll_seconds": 120,
       "fields": ["Custom.Release", " System.AreaPath "]}
    ]"""
    base = dict(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG="myorg")
    with env(**base, PLUGIN_WIQL_WATCHERS=raw, PLUGIN_WIQL_POLL_SECONDS="600"):
        cfg = Config.from_env()
    assert cfg.plugin_query_watches == (
        QueryWatch(name="stale-features", title="Waits too long", project="Web", on="enter",
                   wiql="SELECT [System.Id] FROM WorkItems WHERE [System.State] = 'Defined'",
                   poll_seconds=600),                       # the shared interval
        QueryWatch(name="mine", wiql="q", on="change", poll_seconds=120,
                   fields=("Custom.Release", "System.AreaPath")))
    assert cfg.plugin_query_watches[0].event_type == "workitem.query.stale-features"
    with env(**base, PLUGIN_WIQL_WATCHERS=None, PLUGIN_WIQL_POLL_SECONDS=None):
        assert Config.from_env().plugin_query_watches == ()
    saved = parse_query_watches(
        '[{"name": "team", "saved": " Shared Queries/Web team/Stale ", "project": "Web"}]')[0]
    assert saved == QueryWatch(name="team", saved="Shared Queries/Web team/Stale", project="Web")
    assert parse_query_watches("  ") == ()
    assert parse_query_watches('[{"name": "a", "wiql": "q"}]')[0].poll_seconds == 300


def test_query_watches_refuse_a_mistake_and_name_the_entry():
    ok = '{"name": "a", "wiql": "q"}'
    for raw, expected in [
        ("[{]", "not valid JSON"),
        ('{"name": "a", "wiql": "q"}', "must be a JSON list of objects"),
        ('["a"]', "must be a JSON list of objects"),
        ('[{"wiql": "q"}]', "entry 1: name must be"),
        ('[{"name": "Stale Features", "wiql": "q"}]', "entry 1 (Stale Features): name must be"),
        ('[{"name": "' + "a" * 41 + '", "wiql": "q"}]', "name must be"),
        (f'[{ok}, {ok}]', "entry 2 (a): the name is used twice"),
        ('[{"name": "a"}]', "entry 1 (a): wiql is missing"),
        ('[{"name": "a", "wiql": "  "}]', "wiql is missing"),
        ('[{"name": "a", "query": "q"}]', "entry 1 (a): unknown key query"),
        ('[{"name": "a", "wiql": "q", "saved": "x", "project": "Web"}]', "give wiql or saved, not both"),
        ('[{"name": "a", "saved": "x"}]', "a saved query needs its project"),
        ('[{"name": "a", "saved": 5, "project": "Web"}]', "wiql and saved must be text"),
        ('[{"name": "a", "wiql": "q", "on": "update"}]', 'on must be "enter" or "change"'),
        ('[{"name": "a", "wiql": "q", "poll_seconds": 0}]', "poll_seconds must be"),
        ('[{"name": "a", "wiql": "q", "poll_seconds": "60"}]', "poll_seconds must be"),
        ('[{"name": "a", "wiql": "q", "poll_seconds": true}]', "poll_seconds must be"),
        ('[{"name": "a", "wiql": "q", "project": 5}]', "project must be text"),
        ('[{"name": "a", "wiql": "q", "fields": "System.State"}]', "fields must be a list"),
        ('[{"name": "a", "wiql": "q", "fields": ["System.State", ""]}]', "fields must be a list"),
        ("[" + ", ".join('{"name": "q%d", "wiql": "q"}' % i for i in range(41)) + "]",
         "at most 40 queries"),
    ]:
        try:
            parse_query_watches(raw)
            assert False, f"expected SystemExit for {raw[:60]}"
        except SystemExit as e:
            assert str(e).startswith("PLUGIN_WIQL_WATCHERS: ") and expected in str(e), (raw[:60], e)
    assert len(parse_query_watches(
        "[" + ", ".join('{"name": "q%d", "wiql": "q"}' % i for i in range(40)) + "]")) == 40


def test_plugin_toggle_and_poll_overrides():
    with env(ADO_PAT="pat", MCP_BEARER_TOKEN="b", ADO_ORG="myorg", AGENTS_OPERATOR_URL="http://hub",
             AGENTS_OPERATOR_PLUGIN_TOKEN="tok", PLUGIN_WORKITEMS_POLL_SECONDS="30"):
        cfg = Config.from_env()
    assert cfg.plugin_enabled
    assert cfg.plugin_workitems_poll_seconds == 30

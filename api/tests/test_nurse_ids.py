"""Nurses are shown by staff_id only (Jonathan, 2026-12-08), replacing the
display names added on 2026-11-11. The sample staff list carries no names; a
staff list that does have a name column still validates, but the name never
reaches a page, the roster or the assistant. Everything keys on staff_id."""
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from core import data_source, ops_derive, security, simulation_data
from core.pipeline import job
from routers.datasets import _validate
from core.datasets import get_schema
from tests import pipeline_fixtures as fx

PACK_STAFF = fx.PACK / "staff_list.csv"


def _pack():
    return pd.read_csv(PACK_STAFF)


def _with_names(staff: pd.DataFrame) -> pd.DataFrame:
    named = staff.copy()
    named.insert(1, "name", [f"Person {i}" for i in range(len(named))])
    return named


def test_the_sample_staff_list_has_ids_and_no_names():
    staff = _pack()
    filled = staff[~staff["is_vacant"].astype(bool)]
    assert len(filled) == 23
    assert "name" not in staff.columns
    assert filled["staff_id"].notna().all() and filled["staff_id"].is_unique


def test_a_name_column_still_validates_but_is_optional():
    schema = get_schema("staff_list")
    assert "name" not in schema.required_columns
    with_names = _validate(_with_names(_pack()), schema)
    without = _validate(_pack(), schema)
    assert with_names["schema_valid"] and without["schema_valid"]
    assert with_names["extra_columns"] == [] and without["missing_expected"] == []


def test_the_pack_generator_writes_the_same_columns():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "make_demo_pack", fx.REPO / "scripts" / "make_demo_pack.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert not hasattr(mod, "STAFF_NAMES")
    assert mod.STAFF_COLS == list(_pack().columns)


def test_names_in_a_staff_list_are_never_shown():
    staff = _with_names(_pack())
    assert list(ops_derive.display_names(staff)) == list(staff["staff_id"].astype(str))
    assert ops_derive.display_name({"staff_id": "PN001", "name": "Ann Lee"}) == "PN001"
    assert ops_derive.display_name({"staff_id": "PN001"}) == "PN001"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "open")
    monkeypatch.setenv("DEMO_INSECURE", "1")
    for limiter in security.LIMITS.values():
        limiter._hits.clear()

    async def offline(filename):
        raise data_source.FetchError("offline in tests", http_status=503)
    monkeypatch.setattr(data_source, "fetch_raw", offline)
    import main
    return TestClient(main.app)


@pytest.fixture()
def finished_run(monkeypatch):
    from ai import config as ai_config
    monkeypatch.setattr(ai_config, "configured", lambda: False)
    monkeypatch.setattr(job, "_STATE", job._State())
    saved_uploaded, saved_meta = dict(simulation_data._UPLOADED), dict(simulation_data._META)
    fx.reset()
    fx.seed_all()
    job.start(source="sample")
    assert job.wait(300)
    yield job.status()
    fx.reset()
    simulation_data._UPLOADED.clear()
    simulation_data._UPLOADED.update(saved_uploaded)
    simulation_data._META.update(saved_meta)


def test_ids_reach_the_staff_overview_the_roster_and_the_assistant(client, finished_run):
    assert finished_run["results_ready"] is True
    staff = _pack()
    ids = set(staff.loc[~staff["is_vacant"].astype(bool), "staff_id"])

    rows = client.get("/api/staff/overview").json()["staff"]
    assert {r["staff_id"] for r in rows} == ids
    assert all(r.get("name", r["staff_id"]) == r["staff_id"] for r in rows)

    plan = client.get("/api/optimization/last").json()
    roster = plan["staff"]["roster"]
    assert roster and all(r.get("name", r["staff_id"]) == r["staff_id"] for r in roster)
    assert {r["staff_id"] for r in roster} == ids

    pool = client.get("/api/optimization/staff-pool").json()["staff"]
    assert all(s.get("name", s["staff_id"]) == s["staff_id"] for s in pool)

    # The assistant reads the roster by id.
    from ai import tools
    tools_get = lambda path: client.get(path).json()  # noqa: E731
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tools, "_get", tools_get)
        out = tools.execute("get_optimization", {})
    assert {r["nurse"] for r in out["roster"]} <= ids

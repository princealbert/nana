"""用量记账：计价、汇总、预算告警与 CSV。"""
from app import db, usage


def _record(conn, tokens, model="doubao-seed-2-1-lite-260915"):
    return usage.record(conn, household_id="hh_default", scan_id="sc_test", provider="ark",
                        model=model, usage={"prompt_tokens": tokens, "completion_tokens": 100},
                        image_count=8, latency_ms=12000, request_id="req_x")


def test_cost_matches_ark_price():
    assert usage.cost_of("doubao-seed-2-1-lite-260915", 1_000_000, 0) == 0.8
    assert usage.cost_of("doubao-seed-2-1-lite-260915", 0, 1_000_000) == 2.7
    assert usage.cost_of("doubao-seed-2-1-pro-260915", 100_000, 0) == 0.6
    # 未知模型走默认价，不报错
    assert usage.cost_of("some-unknown-model", 1_000_000, 0) == 0.8


def test_record_and_summary(client):
    with db.get_conn() as conn:
        row = _record(conn, 10_000)
        conn.commit()
    assert row["cost_cny"] == 0.0083  # 10000*0.8/1e6 + 100*2.7/1e6
    with db.get_conn() as conn:
        s = usage.summary(conn, days=7)
    assert s["calls"] == 1 and s["scans"] == 1
    assert s["input_tokens"] == 10_000
    assert s["today"]["calls"] == 1
    assert s["by_model"][0]["model"] == "doubao-seed-2-1-lite-260915"
    assert s["recent"][0]["request_id"] == "req_x"
    assert len(s["by_day"]) == 7


def test_budget_warning_and_over(client, monkeypatch):
    monkeypatch.setattr(usage.config, "DAILY_BUDGET_CNY", 0.01)
    with db.get_conn() as conn:
        _record(conn, 10_000)
        conn.commit()
        s = usage.summary(conn, days=1)
    assert s["today"]["over_budget"] is True
    assert s["today"]["used_ratio"] > 1


def test_csv_export_has_bom_and_rows(client):
    with db.get_conn() as conn:
        _record(conn, 1_000)
        conn.commit()
        data = usage.csv_bytes(conn, days=7)
    text = data.decode("utf-8-sig")
    assert text.splitlines()[0].startswith("时间,scan_id,模型")
    assert "doubao-seed-2-1-lite-260915" in text

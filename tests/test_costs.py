"""Tests for acquisition-cost bookkeeping (integer cents).

Covers:
* manual cost entry on source UTXOs (spent ones included), idempotent replay,
  conflicting value rejection, change-UTXO rejection and strict validation
* per-confirmation-txid cost views: only the confirmed version's inputs count,
  floor-proportional change allocation, remainder (fee included) on the spend
* change UTXOs carrying their allocated cost into later withdrawals
* incomplete reporting that names only missing *source* UTXO ids while the
  withdrawal still settles normally; backfill makes old orders queryable
* additive migration on an old SQLite volume and no unrelated-withdrawal scans
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from wallet.app import create_app
from wallet.db import _SCHEMA


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "wallet.db"
    app = create_app(db)
    with TestClient(app) as c:
        yield c


def add_utxo(c: TestClient, txid_byte: str, vout: int, amount: int,
             address: str = "bcrt1qwallet") -> dict:
    r = c.post("/api/utxos", json={
        "txid": txid_byte * 32, "vout": vout, "amount_sats": amount,
        "address": address,
    })
    assert r.status_code == 201, r.text
    return r.json()


def withdraw(c: TestClient, inputs: list[int], to_amount: int, fee: int,
             change_address: str | None = "bcrt1qchange"):
    body = {
        "to_address": "bcrt1qrecipient",
        "to_amount_sats": to_amount,
        "fee_sats": fee,
        "input_utxo_ids": inputs,
    }
    if change_address is not None:
        body["change_address"] = change_address
    return c.post("/api/withdrawals", json=body)


def set_cost(c: TestClient, utxo_id: int, cost: int):
    return c.put(f"/api/utxos/{utxo_id}/cost", json={"cost_cents": cost})


def cost_view(c: TestClient, txid: str):
    return c.get(f"/api/withdrawals/by-txid/{txid}/cost")


def confirm(c: TestClient, withdrawal_id: str, txid_byte: str) -> dict:
    r = c.post(f"/api/withdrawals/{withdrawal_id}/confirm",
               json={"txid": txid_byte * 32})
    assert r.status_code == 200, r.text
    return r.json()


def two_order_chain(c: TestClient):
    """Order A spends source 1 (10 000 sats) -> change 3 (2 000 sats).

    Order B spends change 3 plus source 2 (5 000 sats), inputs total 7 000,
    payment 6 000, fee 500, change 4 (500 sats).
    """
    add_utxo(c, "aa", 0, 10_000)
    add_utxo(c, "bb", 1, 5_000)
    a = withdraw(c, [1], 7_000, 1_000).json()
    res_a = confirm(c, a["id"], "cc")
    change_3 = res_a["confirmation"]["change_utxo"]["utxo_id"]
    assert change_3 == 3
    b = withdraw(c, [change_3, 2], 6_000, 500).json()
    res_b = confirm(c, b["id"], "dd")
    change_4 = res_b["confirmation"]["change_utxo"]["utxo_id"]
    return a, b, change_3, change_4


# ---------------------------------------------------------------------------
# manual cost entry
# ---------------------------------------------------------------------------
class TestCostEntry:
    def test_first_entry_201_and_replay_returns_original_200(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r1 = set_cost(client, 1, 1_000)
        assert r1.status_code == 201
        first = r1.json()
        assert first["replayed"] is False
        assert first["cost"]["cost_cents"] == 1_000
        assert first["cost"]["cost_source"] == "manual"
        assert first["cost"]["origin"] == "synthetic"

        r2 = set_cost(client, 1, 1_000)
        assert r2.status_code == 200
        second = r2.json()
        assert second["replayed"] is True
        # Same stored row, same timestamps: the original result is replayed.
        assert second["cost"] == first["cost"]

    def test_different_value_is_rejected(self, client):
        add_utxo(client, "aa", 0, 10_000)
        set_cost(client, 1, 1_000)
        r = set_cost(client, 1, 999)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "cost_already_set"
        # Stored value untouched.
        again = set_cost(client, 1, 1_000).json()
        assert again["cost"]["cost_cents"] == 1_000

    def test_spent_source_utxo_can_still_be_priced(self, client):
        add_utxo(client, "aa", 0, 10_000)
        w = withdraw(client, [1], 9_000, 1_000, change_address=None).json()
        confirm(client, w["id"], "cc")
        assert client.get("/api/utxos/1").json()["status"] == "spent"
        r = set_cost(client, 1, 500)
        assert r.status_code == 201
        assert r.json()["cost"]["cost_cents"] == 500

    def test_change_utxo_rejects_manual_cost(self, client):
        add_utxo(client, "aa", 0, 10_000)
        w = withdraw(client, [1], 7_000, 1_000).json()
        res = confirm(client, w["id"], "cc")
        change_id = res["confirmation"]["change_utxo"]["utxo_id"]
        r = set_cost(client, change_id, 123)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "change_utxo_cost_derived"

    def test_unknown_utxo_404(self, client):
        r = set_cost(client, 999, 100)
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "utxo_not_found"

    @pytest.mark.parametrize("bad", [-1, 1.5, "100", None])
    def test_cost_must_be_non_negative_strict_integer(self, client, bad):
        add_utxo(client, "aa", 0, 10_000)
        r = client.put("/api/utxos/1/cost", json={"cost_cents": bad})
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "validation_error"

    def test_zero_cost_allowed(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = set_cost(client, 1, 0)
        assert r.status_code == 201
        assert r.json()["cost"]["cost_cents"] == 0

    def test_extra_field_forbidden(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = client.put("/api/utxos/1/cost",
                       json={"cost_cents": 100, "source": "manual"})
        assert r.status_code == 422

    def test_cost_entry_appends_ledger_and_replay_does_not(self, client):
        add_utxo(client, "aa", 0, 10_000)
        set_cost(client, 1, 1_000)
        set_cost(client, 1, 1_000)  # replay
        ops = [e["op"] for e in client.get("/api/ledger").json()]
        assert ops.count("utxo_cost_set") == 1

    def test_failed_write_rolls_back_cost_and_ledger(self, client, monkeypatch):
        add_utxo(client, "aa", 0, 10_000)
        import sqlite3

        import wallet.service as service_mod

        original = service_mod.WalletService._ledger

        def explode(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(service_mod.WalletService, "_ledger",
                            staticmethod(explode))
        with pytest.raises(sqlite3.OperationalError):
            set_cost(client, 1, 1_000)
        monkeypatch.setattr(service_mod.WalletService, "_ledger",
                            staticmethod(original))

        # Neither the cost row nor a ledger entry survived the rollback:
        # retrying the same value is a fresh 201, not a replay.
        retry = set_cost(client, 1, 1_000)
        assert retry.status_code == 201
        assert retry.json()["replayed"] is False
        ops = [e["op"] for e in client.get("/api/ledger").json()]
        assert ops.count("utxo_cost_set") == 1


# ---------------------------------------------------------------------------
# cost view by confirmation txid
# ---------------------------------------------------------------------------
class TestCostView:
    def test_unknown_txid_404(self, client):
        r = cost_view(client, "ff" * 32)
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "confirmation_txid_not_found"

    def test_missing_data_reports_only_source_ids_and_settles(self, client):
        _a, _b, change_3, _change_4 = two_order_chain(client)
        # Both orders already confirmed (settlement is unaffected by cost data).
        va = cost_view(client, "cc" * 32).json()
        assert va["status"] == "incomplete"
        assert va["missing_source_utxo_ids"] == [1]
        assert va["total_input_cost_cents"] is None
        assert va["spend_cost_cents"] is None
        assert va["change_cost_cents"] is None

        vb = cost_view(client, "dd" * 32).json()
        assert vb["status"] == "incomplete"
        # Change 3 is expanded to its ancestor source coin 1; no change ids.
        assert vb["missing_source_utxo_ids"] == [1, 2]
        assert change_3 not in vb["missing_source_utxo_ids"]
        # Known per-input costs are still surfaced, aggregates stay null.
        by_id = {i["utxo_id"]: i for i in vb["inputs"]}
        assert by_id[change_3]["cost_cents"] is None
        assert by_id[change_3]["origin"] == "change"
        assert by_id[2]["origin"] == "synthetic"

    def test_complete_allocation_floor_rule_and_fee_in_spend(self, client):
        two_order_chain(client)
        set_cost(client, 1, 1_000)
        set_cost(client, 2, 300)

        va = cost_view(client, "cc" * 32).json()
        assert va["status"] == "complete"
        assert va["missing_source_utxo_ids"] == []
        assert va["total_input_sats"] == 10_000
        assert va["total_input_cost_cents"] == 1_000
        # floor(1000 * 2000 / 10000) = 200; remainder 800 (incl. 1000 sats fee)
        assert va["change_cost_cents"] == 200
        assert va["spend_cost_cents"] == 800
        assert va["fee_sats"] == 1_000
        kinds = {o["kind"]: o for o in va["outputs"]}
        assert kinds["payment"]["cost_cents"] == 800
        assert kinds["change"]["amount_sats"] == 2_000
        assert kinds["change"]["cost_cents"] == 200

        vb = cost_view(client, "dd" * 32).json()
        assert vb["status"] == "complete"
        # Change 3 carries the 200 cents allocated by order A.
        by_id = {i["utxo_id"]: i for i in vb["inputs"]}
        assert by_id[3]["cost_cents"] == 200
        assert by_id[3]["cost_source"] == "derived"
        assert by_id[2]["cost_cents"] == 300
        assert by_id[2]["cost_source"] == "manual"
        assert vb["total_input_cost_cents"] == 500
        # floor(500 * 500 / 7000) = 35; spend keeps 465 (fee included).
        assert vb["change_cost_cents"] == 35
        assert vb["spend_cost_cents"] == 465
        assert 35 + 465 == 500

    def test_backfill_makes_old_orders_queryable_without_rescan(self, client):
        two_order_chain(client)
        assert cost_view(client, "cc" * 32).json()["status"] == "incomplete"
        assert cost_view(client, "dd" * 32).json()["status"] == "incomplete"
        set_cost(client, 1, 1_000)
        # Order A is complete as soon as its own source is priced.
        va = cost_view(client, "cc" * 32).json()
        assert va["status"] == "complete"
        # B still needs source 2; change 3 is already resolvable now.
        vb = cost_view(client, "dd" * 32).json()
        assert vb["status"] == "incomplete"
        assert vb["missing_source_utxo_ids"] == [2]
        set_cost(client, 2, 300)
        vb = cost_view(client, "dd" * 32).json()
        assert vb["status"] == "complete"
        assert vb["change_cost_cents"] == 35

    def test_only_confirmed_version_inputs_count(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        v2 = client.post(f"/api/withdrawals/{v1['id']}/bump", json={
            "fee_sats": 2_500, "fee_floor_sats": 2_000,
            "topup_utxo_id": 2, "change_address": "bcrt1qchange"}).json()
        # Old v1 confirms first: only UTXO 1 is spent; UTXO 2 is released.
        confirm(client, v1["id"], "cc")
        set_cost(client, 1, 1_000)
        set_cost(client, 2, 999)  # must NOT influence the view at all
        view = cost_view(client, "cc" * 32).json()
        assert view["version"] == v1["version"]
        assert [i["utxo_id"] for i in view["inputs"]] == [1]
        assert view["total_input_sats"] == 10_000
        assert view["total_input_cost_cents"] == 1_000
        assert view["change_cost_cents"] == 200
        # The unconfirmed v2 txid is not a lookup key.
        assert v2["confirm_txid"] is None

    def test_zero_change_order_has_no_change_cost(self, client):
        add_utxo(client, "aa", 0, 10_000)
        w = withdraw(client, [1], 9_000, 1_000, change_address=None).json()
        confirm(client, w["id"], "cc")
        set_cost(client, 1, 700)
        view = cost_view(client, "cc" * 32).json()
        assert view["status"] == "complete"
        assert view["change_sats"] == 0
        assert view["change_cost_cents"] == 0
        assert view["spend_cost_cents"] == 700
        assert [o["kind"] for o in view["outputs"]] == ["payment"]

    def test_deep_change_lineage_is_followed_to_ancestor_sources(self, client):
        # Source 1 (10 000 sats) -> order 1 -> change 2 (5 000 sats), which is
        # spent by order 2 creating change 3 (2 000 sats), spent again by
        # order 3 creating change 4 (1 000 sats).
        add_utxo(client, "aa", 0, 10_000)
        w1 = withdraw(client, [1], 4_000, 1_000).json()
        c1 = confirm(client, w1["id"], "cc")
        chg2 = c1["confirmation"]["change_utxo"]["utxo_id"]
        w2 = withdraw(client, [chg2], 2_500, 500).json()
        c2 = confirm(client, w2["id"], "dd")
        chg3 = c2["confirmation"]["change_utxo"]["utxo_id"]
        w3 = withdraw(client, [chg3], 800, 200).json()
        confirm(client, w3["id"], "ee")

        # Every order names only source 1 as missing, never the change ids.
        for txid in ("cc", "dd", "ee"):
            view = cost_view(client, txid * 32).json()
            assert view["status"] == "incomplete"
            assert view["missing_source_utxo_ids"] == [1]

        set_cost(client, 1, 10_000)
        v1 = cost_view(client, "cc" * 32).json()
        # floor(10000 * 5000 / 10000) = 5000 on change 2; spend keeps 5000.
        assert v1["change_cost_cents"] == 5_000
        v2 = cost_view(client, "dd" * 32).json()
        # change 2 carries 5000 cents; floor(5000 * 2000 / 5000) = 2000.
        assert v2["change_cost_cents"] == 2_000
        v3 = cost_view(client, "ee" * 32).json()
        # change 3 carries 2000 cents; floor(2000 * 1000 / 2000) = 1000.
        assert v3["change_cost_cents"] == 1_000
        assert v3["spend_cost_cents"] == 1_000
        assert v3["inputs"][0]["cost_source"] == "derived"

    def test_floor_remainder_accumulates_in_spend(self, client):
        # input 10 sats, payment 6, fee 1, change 3; cost 100 cents.
        # floor(100 * 3 / 10) = 30 on the change; the 70-cent remainder
        # (including the fee's share) stays with the spend.
        add_utxo(client, "bb", 1, 10)
        w2 = withdraw(client, [1], 6, 1).json()
        assert w2["change_sats"] == 3
        confirm(client, w2["id"], "ee")
        set_cost(client, 1, 100)
        view = cost_view(client, "ee" * 32).json()
        assert view["change_cost_cents"] == 30
        assert view["spend_cost_cents"] == 70

    def test_view_does_not_touch_unrelated_withdrawals(self, client, monkeypatch):
        _a, _b, _, _ = two_order_chain(client)
        # An unrelated third order whose inputs must never be inspected.
        add_utxo(client, "ee", 0, 4_000)
        w3 = withdraw(client, [5], 2_000, 500).json()
        confirm(client, w3["id"], "ff")
        set_cost(client, 5, 777)

        import wallet.service as service_mod

        seen: list[int] = []
        original = service_mod.WalletService._resolve_utxo_cost

        def tracked(self, conn, utxo_id, resolved, missing, visiting=None):
            seen.append(utxo_id)
            return original(self, conn, utxo_id, resolved, missing, visiting)

        monkeypatch.setattr(service_mod.WalletService,
                            "_resolve_utxo_cost", tracked)
        set_cost(client, 1, 1_000)
        set_cost(client, 2, 300)
        cost_view(client, "dd" * 32).json()
        # Order B's ancestry is UTXOs 3 (-> 1) and 2; UTXO 5 never appears.
        assert 5 not in seen
        assert set(seen) <= {2, 3, 1}


# ---------------------------------------------------------------------------
# old SQLite volume: additive migration
# ---------------------------------------------------------------------------
def test_old_volume_without_cost_table_opens_and_works(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    # Build a schema exactly like an old volume, then drop the new artefacts.
    conn.executescript(_SCHEMA)
    conn.execute("DROP TABLE IF EXISTS utxo_costs")
    conn.execute("DROP INDEX IF EXISTS idx_change_outputs_utxo")
    # Seed some old-book data directly.
    conn.execute(
        "INSERT INTO utxos (txid, vout, amount_sats, address, created_at) "
        "VALUES (?, 0, 10000, 'w', '2026-01-01T00:00:00.000Z')",
        ("aa" * 32,),
    )
    conn.execute(
        "INSERT INTO withdrawals (id, root_id, version, to_address, to_amount_sats, "
        "fee_sats, change_sats, change_address, status, created_at) "
        "VALUES ('w1', 'r1', 1, 'r', 7000, 1000, 2000, 'ch', 'confirmed', "
        "'2026-01-01T00:01:00.000Z')"
    )
    conn.execute(
        "INSERT INTO withdrawal_inputs (withdrawal_id, utxo_id, role, amount_sats) "
        "VALUES ('w1', 1, 'base', 10000)")
    conn.execute(
        "INSERT INTO utxos (txid, vout, amount_sats, address, created_at) "
        "VALUES (?, 1, 2000, 'ch', '2026-01-01T00:02:00.000Z')", ("cc" * 32,))
    conn.execute(
        "INSERT INTO change_outputs (withdrawal_id, change_index, address, "
        "amount_sats, utxo_id, created_at) VALUES ('w1', 1, 'ch', 2000, 2, "
        "'2026-01-01T00:02:00.000Z')")
    conn.execute(
        "INSERT INTO spends (utxo_id, withdrawal_id, spent_at) "
        "VALUES (1, 'w1', '2026-01-01T00:02:00.000Z')")
    conn.execute(
        "UPDATE withdrawals SET confirm_txid = ?, confirmed_at = "
        "'2026-01-01T00:02:00.000Z' WHERE id = 'w1'", ("cc" * 32,))
    conn.commit()
    conn.close()

    app = create_app(db_path)  # additive migration runs here
    with TestClient(app) as c:
        # Old data is intact and the spent source coin can be priced.
        assert c.get("/api/utxos/1").json()["status"] == "spent"
        r = c.put("/api/utxos/1/cost", json={"cost_cents": 1_000})
        assert r.status_code == 201
        view = c.get(f"/api/withdrawals/by-txid/{'cc' * 32}/cost").json()
        assert view["status"] == "complete"
        assert view["withdrawal_id"] == "w1"
        assert view["change_cost_cents"] == 200
        assert view["spend_cost_cents"] == 800

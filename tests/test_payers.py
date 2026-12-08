from types import SimpleNamespace

from hpp import payers


def test_key_ignores_case_and_punctuation():
    a = payers.key("Blue Cross  Blue Shield Of Texas.", "PPO")
    assert a == payers.key("blue cross blue shield of texas", "ppo")


def rule(a, b):
    lab = payers.rule_label(a, b)
    return (lab["payer"], lab["type"]) if lab else None


def test_rules_handle_the_obvious_names():
    assert rule("Superior", "Star Kids KM") == ("Superior HealthPlan", "medicaid_managed")
    assert rule("Superior", "Chip KM") == ("Superior HealthPlan", "chip")
    assert rule("Blue Cross Blue Shield Of Texas", "Traditional") == (
        "Blue Cross Blue Shield of Texas", "commercial")
    assert rule("Blue Cross Blue Shield Of Texas", "Blue Advantage HMO")[1] == "commercial"
    assert rule("Triwest", "VA MM") == ("TriWest Healthcare Alliance", "va_tricare")
    assert rule("Beech Street", "PPO") == ("MultiPlan", "rental_network")
    assert rule("Healthsmart", "Preferred")[1] == "rental_network"
    assert rule("Coventry", "First Health") is None                # not sure who pays, LLM decides
    assert rule("Community First Health Plan", "HMO") == ("Community First Health Plans", "commercial")
    assert rule("Allwell", "Superior Medicare Advantage") == ("Wellcare by Allwell", "medicare_advantage")
    assert rule("Medicare", "Traditional") == ("Medicare", "medicare")


def test_rules_leave_unclear_names_for_the_llm():
    assert rule("Aetna", "New Business") is None
    assert rule("Five Point Credit Union", "PPO") is None
    assert rule("Christus Health", "HIX") is None          # no known brand
    assert rule("United Healthcare", "All Payer") is None


class FakeClient:
    """Stands in for anthropic.Anthropic(); answers like the real tool call does."""
    def __init__(self, answer):
        self.answer, self.calls = answer, 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        assert kw["tool_choice"]["name"] == "record_labels"
        n = len(kw["messages"][0]["content"].splitlines())
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"labels": self.answer(n)})])


def test_llm_label_aligns_by_number_and_rejects_bad_types():
    client = FakeClient(lambda n: [{"n": 2, "payer": "Aetna", "type": "commercial", "confident": True},
                                   {"n": 1, "payer": "X", "type": "not_a_type", "confident": True}])
    got = payers.llm_label([("x", "y"), ("Aetna", "New Business"), ("z", "w")], client)
    assert got[0] == {"payer": "x", "type": "unknown", "confident": False}    # bad type
    assert got[1]["type"] == "commercial"
    assert got[2]["confident"] is False                                     # missing answer


def test_label_all_uses_map_then_rules_then_llm(tmp_path):
    names = [{"payer_name": "Superior", "plan_name": "Star KM", "rows": "100"},
             {"payer_name": "Aetna", "plan_name": "New Business", "rows": "50"},
             {"payer_name": "Odd Payer", "plan_name": "X", "rows": "10"}]
    manual = {"payer_name": "Odd Payer", "plan_name": "X", "payer": "Odd", "type": "other",
              "confident": "True", "source": "manual", "rows": "1"}
    m = {payers.key("Odd Payer", "X"): manual}
    client = FakeClient(lambda n: [{"n": i, "payer": "Aetna", "type": "commercial", "confident": False}
                                   for i in range(1, n + 1)])
    stats = payers.label_all(names, m, client, log=lambda *_: None)
    assert stats == {"already_mapped": 1, "rule": 1, "llm": 1}
    assert m[payers.key("Odd Payer", "X")]["source"] == "manual"            # manual fix kept
    assert client.calls == 1

    path = tmp_path / "map.csv"
    payers.save_map(m, path)
    again = payers.load_map(path)
    assert len(again) == 3
    assert payers.label_all(names, again, None, log=lambda *_: None)["already_mapped"] == 3


def test_evaluate_counts_sure_rows_and_confidence():
    test = [{"payer_name": "a", "plan_name": "b", "type": "chip", "sure": "yes"},
            {"payer_name": "c", "plan_name": "d", "type": "commercial", "sure": "no"}]
    labels = [{"type": "chip", "confident": True}, {"type": "unknown", "confident": False}]
    r = payers.evaluate(test, labels)
    assert (r["type_match"], r["sure_match"], r["confident_right"], r["confident_total"]) == (1, 1, 1, 1)
    assert r["misses"][0]["got"] == "unknown"


def test_test_set_file_is_valid():
    rows = payers.read_csv(payers.Path(__file__).parent.parent / "config" / "payer_test_set.csv")
    assert len(rows) == 15 and all(r["type"] in payers.TYPES for r in rows)


def test_extract_names_reads_parquet_from_s3():
    import boto3
    import pyarrow as pa
    import pyarrow.parquet as pq
    from moto import mock_aws

    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-2")
        s3.create_bucket(Bucket="test-bucket", CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
        t = pa.table({"payer_name": ["Aetna", "Aetna", "Cigna", None], "plan_name": ["PPO", "PPO", None, "x"],
                      "gross_charge": [1.0, 2.0, 3.0, 4.0]})
        buf = pa.BufferOutputStream()
        pq.write_table(t, buf, row_group_size=2)
        key = "curated/prices/system=a/f.parquet"
        s3.put_object(Bucket="test-bucket", Key=key, Body=buf.getvalue().to_pybytes())
        names = payers.extract_names(s3, "test-bucket")
    assert names == [{"payer_name": "Aetna", "plan_name": "PPO", "rows": 2},
                     {"payer_name": "Cigna", "plan_name": "", "rows": 1}]

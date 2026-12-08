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
    """Stands in for anthropic.Anthropic(); answers like the real tool calls do.
    answer(n) gives the type labels; names(lines) gives the clean names (default: first word)."""
    def __init__(self, answer, names=None):
        self.answer, self.names, self.calls = answer, names, []
        self.messages = self

    def create(self, **kw):
        tool = kw["tool_choice"]["name"]
        self.calls.append(tool)
        text = kw["messages"][0]["content"]
        if tool == "record_brands":
            lines = text.split("PAYER NAMES:\n")[1].splitlines()
            first_word = lambda x: x.split(". ", 1)[1].split(" (")[0].split()[0]  # noqa: E731
            pick = self.names or first_word
            labels = [{"n": i, "payer": pick(ln), "confident": True} for i, ln in enumerate(lines, 1)]
        else:
            labels = self.answer(len(text.splitlines()))
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"labels": labels})])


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
    assert stats == {"manual": 1, "rule": 1, "brand_llm": 1, "llm": 1}
    assert m[payers.key("Odd Payer", "X")]["source"] == "manual"            # manual fix kept
    assert client.calls == ["record_brands", "record_labels"]

    path = tmp_path / "map.csv"
    payers.save_map(m, path)
    again = payers.load_map(path)
    assert len(again) == 3
    stats = payers.label_all(names, again, None, log=lambda *_: None)
    assert stats == {"manual": 1, "already_mapped": 2, "left": 0}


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


def test_same_payer_name_gets_one_clean_name_and_overrides_win():
    names = [{"payer_name": "DELL STAR", "plan_name": "KM", "rows": "30"},
             {"payer_name": "DELL STAR", "plan_name": "Kids", "rows": "20"},
             {"payer_name": "DELL CHIP", "plan_name": "KM", "rows": "10"},
             {"payer_name": "Odd", "plan_name": "Y", "rows": "5"}]
    client = FakeClient(lambda n: [{"n": i, "payer": "ignored", "type": "medicaid_managed", "confident": True}
                                   for i in range(1, n + 1)],
                        names=lambda line: "Dell Children's Health Plan")
    brands, m = {}, {}
    overrides = [{"payer_name": "Odd", "plan_name": "Y", "payer": "Odd Co", "type": "other"}]
    payers.label_all(names, m, client, log=lambda *_: None, brands=brands, overrides=overrides)
    assert {m[payers.key("DELL STAR", p)]["payer"] for p in ["KM", "Kids"]} == {"Dell Children's Health Plan"}
    assert m[payers.key("DELL CHIP", "KM")]["payer"] == "Dell Children's Health Plan"
    odd = m[payers.key("Odd", "Y")]
    assert (odd["source"], odd["payer"], odd["rows"]) == ("manual", "Odd Co", "5")
    assert payers.inconsistent_names(m) == {}
    assert client.calls == ["record_brands", "record_labels"]          # one names call covers both DELL names


def test_holdout_and_overrides_files_are_valid():
    root = payers.Path(__file__).parent.parent / "config"
    hold = payers.read_csv(root / "payer_holdout_set.csv")
    over = payers.read_csv(root / "payer_overrides.csv")
    assert len(hold) == 40 and all(r["type"] in payers.TYPES for r in hold + over)
    assert all(r["sure"] in ("yes", "no") for r in hold)


def test_falls_back_when_a_model_refuses_a_forced_tool():
    class Picky(FakeClient):
        def create(self, **kw):
            if kw["tool_choice"]["type"] == "tool":
                raise RuntimeError("400 tool_choice: type tool is not supported for this model")
            assert "Answer only by calling the record_labels tool" in kw["system"]
            return super().create(**{**kw, "tool_choice": {"name": "record_labels"}})

    chip = {"payer": "x", "type": "chip", "confident": True}
    client = Picky(lambda n: [{"n": i, **chip} for i in range(1, n + 1)])
    got = payers.llm_label([("a", "b"), ("c", "d")], client, model="picky-model")
    got_again = payers.llm_label([("a", "b")], client, model="picky-model")      # remembers, no forced try
    assert [g["type"] for g in got + got_again] == ["chip", "chip", "chip"]
    assert client.calls == ["record_labels", "record_labels"]


def test_missing_tool_answer_becomes_unknown():
    class Chatty(FakeClient):
        def create(self, **kw):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="I think it is commercial")])

    got = payers.llm_label([("a", "b")], Chatty(None), model="chatty")
    assert got == [{"payer": "a", "type": "unknown", "confident": False}]

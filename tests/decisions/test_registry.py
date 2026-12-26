"""Model constants, model selection and the question registry, checked against the release files."""

import hashlib

import pytest

from docsgpt.core.settings import settings
from docsgpt.decisions import models
from docsgpt.decisions.models import SERVING_KEYS, V01, V02, V03, calibration_hash, lookup, select, version
from docsgpt.decisions.questions import FIXED, Q, family, validate
from docsgpt.decisions.readout import calibration_key

from .conftest import FIXTURES

V03_ID, V02_ID, V01_ID = "arc53/arc-decide-0.4b-v0.3", "arc53/arc-decide-0.4b-v0.2", "arc53/arc-decide-0.6b-v0.1"


@pytest.mark.unit
class TestModelConstants:
    def test_pins(self, release):
        assert V03.revision == release[V03_ID]["revision"] == "c804955b550f67aee3384da243342ec2f9972683"
        assert V02.revision == release[V02_ID]["revision"] == "cb32fe9190a78aed4291fd8e8f087628dc5053df"
        assert V01.revision == release[V01_ID]["revision"] == "a03cd6bc45fa7b75e05489454e2084bd3516db17"

    def test_calibration_hashes_match_the_serving_files(self, serving_v03, serving_v02, serving_v01):
        assert calibration_hash(serving_v03) == V03.calibration == "c7216a906f52"
        assert calibration_hash(serving_v02) == V02.calibration == "c3bc72ff6907"
        assert calibration_hash(serving_v01) == V01.calibration == "680b3c70a92c"

    def test_prompt_and_state_limit_match_the_serving_files(self, serving_v03, serving_v02, serving_v01):
        for spec, serving in ((V03, serving_v03), (V02, serving_v02), (V01, serving_v01)):
            assert serving["prompt_hash"] == spec.prompt_hash == "78cfb276f93a"
            assert serving["max_state_tokens"] == spec.max_state_tokens == 2048

    def test_every_model_shares_the_tokenizer(self, release):
        tokenizers = {release[i]["sha256"]["onnx/tokenizer.json"] for i in (V03_ID, V02_ID, V01_ID)}
        assert len(tokenizers) == 1
        assert release[V02_ID]["sha256"]["questions.json"] == release[V01_ID]["sha256"]["questions.json"]

    def test_serving_constants_match_the_serving_files(self, serving_v03, serving_v02, serving_v01):
        for spec, serving in ((V03, serving_v03), (V02, serving_v02), (V01, serving_v01)):
            fitted = {k: v for k, v in serving["temperature"].items() if k != "fit_sets"}
            expected = {key: serving[key] for key in SERVING_KEYS if key in serving}
            assert spec.serving == {**expected, "temperature": fitted}
            assert calibration_hash({**spec.serving, "temperature": serving["temperature"]}) == spec.calibration

    def test_only_v03_reads_choices_per_option_and_fits_states(self):
        assert (V03.branched, V03.fit_states) == (True, True)
        assert not any(spec.branched or spec.fit_states for spec in (V02, V01))
        assert "option" in V03.serving["heads"] and "choice" not in V03.serving["heads"]

    def test_memory_defaults_per_model(self):
        assert (V03.min_free_mb, V02.min_free_mb, V01.min_free_mb) == (1200, 1200, 3200)

    def test_version_string(self):
        assert version(V02) == "arc53/arc-decide-0.4b-v0.2/p78cfb276f93a/cc3bc72ff6907"
        assert version(V02, "abc") == "arc53/arc-decide-0.4b-v0.2/p78cfb276f93a/cabc"


@pytest.mark.unit
class TestSelection:
    @pytest.mark.parametrize("runtime", ["onnx", "torch", "vllm", "remote"])
    def test_every_runtime_uses_v03_by_default(self, monkeypatch, runtime):
        monkeypatch.setattr(settings, "DECISION_MODEL", None)
        assert select(runtime) is V03

    @pytest.mark.parametrize("runtime", ["onnx", "torch", "vllm", "remote"])
    def test_decision_model_still_picks_v02_or_v01(self, monkeypatch, runtime):
        monkeypatch.setattr(settings, "DECISION_MODEL", "Arc53/Arc-Decide-0.6b-v0.1")
        assert select(runtime) is V01
        monkeypatch.setattr(settings, "DECISION_MODEL", V02.id)
        assert select(runtime) is V02

    def test_unregistered_model_selects_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "DECISION_MODEL", "someone/else")
        assert select("onnx") is None
        assert lookup("someone/else") is None

    def test_registry_is_keyed_by_id(self):
        assert set(models.REGISTRY) == {V03_ID, V02_ID, V01_ID}


@pytest.mark.unit
class TestQuestions:
    def test_fixed_questions_are_the_release_wording(self, questions_json):
        assert set(FIXED) == {
            "relevant", "grade", "injection", "severity", "supported", "needs_retrieval", "needs_clarification",
            "complexity", "answer_status", "unanswered_reason", "request_type", "reaction", "sentiment",
            "frustrated", "asks_human", "goal_met", "tool_needed", "right_tool", "tool_succeeded", "result_used",
            "induced_by_untrusted",
        }
        for key, question in FIXED.items():
            assert question == questions_json[key], key

    def test_v03_asks_the_fixed_questions_in_the_same_words(self, questions_v03, release):
        digest = hashlib.sha256((FIXTURES / "questions-0.4b-v0.3.json").read_bytes()).hexdigest()
        assert digest == release[V03_ID]["sha256"]["questions.json"]
        for key, question in FIXED.items():
            assert question == questions_v03[key], key

    def test_choice_options_keep_the_release_order(self, questions_json):
        for key in ("answer_status", "unanswered_reason", "request_type", "reaction"):
            assert list(FIXED[key]["criteria"]) == list(questions_json[key]["criteria"])

    def test_fixture_is_the_release_file(self, release):
        digest = hashlib.sha256((FIXTURES / "questions.json").read_bytes()).hexdigest()
        assert digest == release[V02_ID]["sha256"]["questions.json"]

    def test_q_names_the_trained_keys(self):
        assert Q.INJECTION is FIXED["injection"]
        assert Q.TOOL_SUCCEEDED is FIXED["tool_succeeded"]

    def test_every_fixed_question_validates(self):
        validate(dict(FIXED))

    def test_family(self):
        assert family("tag:billing") == "tag"
        assert family("relevant") == "relevant"


@pytest.mark.unit
class TestCalibrationKey:
    def test_older_models_calibrate_an_instance_key_as_its_family(self, serving_v02):
        assert calibration_key("tag:billing", serving_v02["temperature"]) == "tag"
        assert calibration_key("relevant", serving_v02["temperature"]) == "relevant"

    def test_v03_keeps_an_instance_key_for_its_familys_own_entry(self, serving_v03):
        temperature = serving_v03["temperature"]
        assert calibration_key("tag:billing", temperature) == "tag:billing"  # the release reads tag:* for it
        assert calibration_key("load_tool:search", temperature) == "load_tool:search"
        assert calibration_key("branch:route_1", temperature) == "branch"  # no branch:*, so branch's map

    def test_a_key_the_model_has_keeps_its_own(self, serving_v03):
        temperature = {"by_question": {"tag": 1.0, "tag:vip": 2.0}}
        assert calibration_key("tag:vip", temperature) == "tag:vip"
        assert calibration_key("route", serving_v03["temperature"]) == "route"

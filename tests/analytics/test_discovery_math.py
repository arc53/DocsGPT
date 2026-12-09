"""The numpy side of topic discovery: grouping question vectors, matching groups across runs, and trends."""

from __future__ import annotations

import numpy as np
import pytest

from docsgpt.analytics import discovery, trends

pytestmark = pytest.mark.unit


def _blob(rng: np.random.Generator, centre: np.ndarray, n: int, spread: float = 0.05) -> np.ndarray:
    """``n`` unit vectors scattered tightly around ``centre``."""
    points = centre + rng.normal(scale=spread, size=(n, centre.size))
    return points / np.linalg.norm(points, axis=1, keepdims=True)


def _axis(dim: int, i: int) -> np.ndarray:
    v = np.zeros(dim)
    v[i] = 1.0
    return v


@pytest.fixture
def rng():
    return np.random.default_rng(7)


class TestGroup:
    def test_finds_tight_groups_and_leaves_scattered_questions_out(self, rng):
        dim = 32
        install = _blob(rng, _axis(dim, 0), 14)
        billing = _blob(rng, _axis(dim, 1), 11)
        noise = _blob(rng, rng.normal(size=dim), 1, spread=0.0)
        noise = np.vstack([noise] + [_blob(rng, rng.normal(size=dim), 1, spread=0.0) for _ in range(5)])
        vectors = np.vstack([install, billing, noise])
        conversations = [f"c{i}" for i in range(len(vectors))]

        groups = discovery.group(vectors, conversations, similarity=0.8, min_conversations=10)

        found = sorted(sorted(g.tolist()) for g in groups)
        assert found == [list(range(14)), list(range(14, 25))]

    def test_a_group_needs_enough_distinct_conversations(self, rng):
        dim = 16
        vectors = _blob(rng, _axis(dim, 0), 12)
        # twelve questions, but only three conversations asked them
        conversations = [f"c{i % 3}" for i in range(12)]
        assert discovery.group(vectors, conversations, similarity=0.8, min_conversations=10) == []
        assert len(discovery.group(vectors, conversations, similarity=0.8, min_conversations=3)) == 1

    def test_is_deterministic_and_handles_nothing(self, rng):
        dim = 16
        vectors = np.vstack([_blob(rng, _axis(dim, 0), 10), _blob(rng, _axis(dim, 1), 10)])
        conversations = [f"c{i}" for i in range(20)]
        first = discovery.group(vectors, conversations, similarity=0.8, min_conversations=5)
        second = discovery.group(vectors, conversations, similarity=0.8, min_conversations=5)
        assert [g.tolist() for g in first] == [g.tolist() for g in second]
        assert discovery.group(np.zeros((0, dim)), [], similarity=0.8, min_conversations=5) == []

    def test_unnormalised_input_is_normalised(self, rng):
        dim = 16
        vectors = _blob(rng, _axis(dim, 0), 10) * 7.5
        groups = discovery.group(vectors, [f"c{i}" for i in range(10)], similarity=0.8, min_conversations=10)
        assert len(groups) == 1 and len(groups[0]) == 10


class TestCentroidsAndAssign:
    def test_centroid_is_the_normalised_mean(self):
        vectors = np.array([[1.0, 0.0], [0.0, 1.0]])
        centre = discovery.centroid(vectors)
        assert np.allclose(centre, [2 ** -0.5, 2 ** -0.5])

    def test_assign_picks_the_closest_centre_above_the_threshold(self):
        centres = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
        vectors = np.array([[0.9, 0.1, 0.0], [0.1, 0.95, 0.0], [0.0, 0.0, 1.0]])
        index, similarity = discovery.assign(vectors, centres, threshold=0.8)
        assert index.tolist() == [0, 1, -1]
        assert similarity[0] > 0.98 and similarity[2] == pytest.approx(0.0)

    def test_assign_without_centres_assigns_nothing(self):
        index, similarity = discovery.assign(np.ones((2, 3)), np.zeros((0, 3)), threshold=0.5)
        assert index.tolist() == [-1, -1] and similarity.tolist() == [0.0, 0.0]


class TestMatch:
    def test_each_new_group_keeps_the_most_similar_old_id_once(self):
        old = {"a": np.array([1.0, 0.0, 0.0]), "b": np.array([0.0, 1.0, 0.0])}
        new = np.array([[0.98, 0.2, 0.0], [0.97, 0.24, 0.0], [0.0, 0.0, 1.0]])
        matched = discovery.match(new, old, threshold=0.85)
        # both of the first two are close to "a"; the closer one takes it, the other is new, as is the third
        assert matched == ["a", None, None]

    def test_nothing_old_means_everything_is_new(self):
        assert discovery.match(np.eye(2), {}, threshold=0.5) == [None, None]


class TestTrends:
    def test_a_clear_rise_over_a_steady_baseline_is_rising(self):
        assert trends.classify(40, [10, 12, 9, 11, 10, 8, 12, 10], min_count=10) == "rising"

    def test_small_numbers_never_rise(self):
        assert trends.classify(6, [1, 0, 1, 2, 1, 0, 1, 1], min_count=10) == "steady"

    def test_a_drop_from_a_real_baseline_is_falling(self):
        assert trends.classify(3, [20, 22, 18, 21, 19, 20, 23, 20], min_count=10) == "falling"

    def test_a_topic_that_mostly_stops_is_falling_from_half_the_minimum(self):
        """About ten a week down to two: the drop is well past the usual spread, even under ten a week."""
        assert trends.classify(2, [9, 10, 9, 11, 10, 9, 10], min_count=10) == "falling"
        # a few a week dropping to none is within the usual spread
        assert trends.classify(0, [3, 4, 3, 2, 4], min_count=10) == "steady"

    def test_noise_is_steady(self):
        assert trends.classify(13, [10, 12, 9, 11, 10, 8, 12, 10], min_count=10) == "steady"

    def test_too_little_history_is_steady(self):
        assert trends.classify(50, [5], min_count=10) == "steady"

    def test_change_against_the_baseline(self):
        assert trends.change(15, [10, 10]) == pytest.approx(0.5)
        assert trends.change(5, []) is None
        assert trends.change(5, [0, 0]) is None


class TestCentring:
    def test_removing_the_common_direction_separates_what_raw_vectors_bunch_together(self):
        common = np.array([10.0, 0.0, 0.0])
        a = common + np.array([0.0, 1.0, 0.0])
        b = common + np.array([0.0, 0.0, 1.0])
        raw = discovery.normalise(np.vstack([a, b]))
        assert float(raw[0] @ raw[1]) > 0.98
        centred = discovery.centre(np.vstack([a, b]), common)
        assert float(centred[0] @ centred[1]) == pytest.approx(0.0, abs=1e-6)

    def test_reference_mean_embeds_the_fixed_questions(self):
        seen = []

        def embed(texts):
            seen.append(list(texts))
            return [[1.0, float(i)] for i, _ in enumerate(texts)]

        mean = discovery.reference_mean(embed)
        (texts,) = seen
        assert texts == list(discovery.REFERENCE_QUESTIONS)
        assert mean[0] == pytest.approx(1.0) and mean[1] == pytest.approx((len(texts) - 1) / 2)

    def test_a_higher_centre_threshold_drops_loose_members(self, rng):
        dim = 16
        tight = _blob(rng, _axis(dim, 0), 10, spread=0.02)
        loose = _blob(rng, _axis(dim, 0) + 0.9 * _axis(dim, 1), 3, spread=0.02)
        vectors = np.vstack([tight, loose])
        conversations = [f"c{i}" for i in range(13)]
        (lenient,) = discovery.group(vectors, conversations, similarity=0.6, min_conversations=10)
        (strict,) = discovery.group(vectors, conversations, similarity=0.6, min_conversations=10,
                                    assign_similarity=0.95)
        assert len(lenient) == 13 and strict.tolist() == list(range(10))

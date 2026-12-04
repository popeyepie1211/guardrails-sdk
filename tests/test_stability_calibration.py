import numpy as np
import pytest

from guardrail_ai.metrics.stability import PSI


def test_psi_on_identical_and_shifted_distributions():
    reference = np.array([0., 0.25, 0.5, 1.])
    assert PSI.compute_psi(reference, reference, bins=2) == 0
    shifted = PSI.compute_psi(reference, [0., 0., 0.25, 1.], bins=2)
    assert shifted == pytest.approx(0.25 * np.log(3) / (1 + 2e-6))


@pytest.mark.parametrize('values, counts', [
    ([-1., 0., 0.5, 1.], [1, 1, 2, 0]),
    ([0., 0.5, 1., 2.], [0, 1, 2, 1]),
    ([-2., -1., 2., 3.], [2, 0, 0, 2]),
])
def test_psi_conserves_mass_including_tails_and_reference_edges(values, counts):
    probability = PSI._proportions(np.array(values), np.array([0., 0.5, 1.]))
    exact = np.where(np.array(counts) == 0, 1e-6, np.array(counts) / len(values))
    np.testing.assert_allclose(probability, exact / exact.sum())
    assert probability.sum() == pytest.approx(1)
    assert PSI.compute_psi([0., 0.5, 1.], values, bins=2) > 0


def test_psi_constant_reference_separates_equality_from_both_tails():
    ref = [5., 5., 5.]
    assert PSI.compute_psi(ref, [5., 5.]) == 0
    assert PSI.compute_psi(ref, [4.99, 5.01]) > PSI.compute_psi(ref, [4.99, 5., 5.01]) > 0


def test_psi_handles_finite_values_across_the_float_range():
    maximum = np.finfo(float).max
    assert PSI.compute_psi([-maximum, 0., maximum], [-maximum, 0., maximum]) == 0


@pytest.mark.parametrize('invalid', [[], [np.nan], [np.inf], [[1., 2.]]])
def test_psi_rejects_invalid_input(invalid):
    with pytest.raises(ValueError, match='finite one-dimensional'):
        PSI.compute_psi([1., 2.], invalid)

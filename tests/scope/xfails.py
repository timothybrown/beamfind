"""Accept exactly one known oracle finding at its recorded step."""

import pytest

REPLUG = (
    "Open Questions 29: rule 19 ignores a Single across a USB replug of the same scope"
)


def assert_no_findings(findings):
    # Keep the list intact, independent of pytest's assertion rewriting.
    if findings != []:
        raise AssertionError(findings)


def finding_xfail(finding, reason):
    return pytest.mark.xfail(
        strict=True,
        reason=reason,
        # An async bench may wrap the assertion in a task group.
        raises=pytest.RaisesGroup(
            pytest.RaisesExc(AssertionError, check=lambda e: e.args == ([finding],)),
            flatten_subgroups=True,
            allow_unwrapped=True,
        ),
    )


def stopped_xfail(step, reason=REPLUG):
    return finding_xfail(
        f"Rule 19 at {step}: scope_capture on-screen stopped warning disagrees"
        " with the acquisition history",
        reason,
    )

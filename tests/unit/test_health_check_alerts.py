"""Which changes a run emails to the alert list, and what the email says."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from gateway.services.health_checks._alerts import (
    deployment_name,
    diff_alerts,
    render_health_alert,
    render_unavailable_alert,
)
from gateway.services.health_checks._probe import HealthCheckOffering, ProbeOutcome
from gateway.services.health_checks._summary import FailureStreak
from gateway.services.mail import MailMessage

_AT = datetime(2026, 10, 16, 9, 1, tzinfo=UTC)
_DEPLOYMENT = "us.otari.example"


def _outcome(
    selector: str, status: Literal["pass", "fail", "skip"], status_code: int | None = None, error: str | None = None
) -> ProbeOutcome:
    provider = selector.partition(":")[0]
    return ProbeOutcome(
        HealthCheckOffering(selector, provider, False, True, provider, selector.partition(":")[2]),
        status,
        status_code,
        error,
        10,
    )


def _alert_message(
    alerted: list[str],
    outcomes: list[ProbeOutcome],
    down_for: dict[str, FailureStreak] | None = None,
    *,
    deployment: str = _DEPLOYMENT,
) -> MailMessage:
    change = diff_alerts(alerted, outcomes, {o.target.selector for o in outcomes})
    return render_health_alert(
        change,
        outcomes,
        down_for=down_for or {},
        checked_at=_AT,
        deployment=deployment,
        health_link="https://us.otari.example/health-checks",
        asset_root=None,
    )


def _render(
    alerted: list[str], outcomes: list[ProbeOutcome], down_for: dict[str, FailureStreak] | None = None
) -> tuple[str, str]:
    message = _alert_message(alerted, outcomes, down_for)
    return message.subject, message.text


def test_a_model_that_stops_answering_is_emailed_once() -> None:
    outcomes = [_outcome("acme:fast", "pass"), _outcome("acme:retired", "fail", 404)]

    first = diff_alerts([], outcomes, {"acme:fast", "acme:retired"})
    second = diff_alerts(first.alerted, outcomes, {"acme:fast", "acme:retired"})

    assert [o.target.selector for o in first.failing] == ["acme:retired"]
    assert first.alerted == ("acme:retired",)
    assert not second


def test_a_model_that_answers_again_is_emailed_and_forgotten() -> None:
    change = diff_alerts(["acme:fast"], [_outcome("acme:fast", "pass")], {"acme:fast"})

    assert [o.target.selector for o in change.recovered] == ["acme:fast"]
    assert change.alerted == ()


def test_a_model_left_out_of_a_run_keeps_its_state() -> None:
    """A reasoning model on a run that leaves them out is neither failing nor recovered."""
    change = diff_alerts(["mistral:magistral"], [_outcome("acme:fast", "pass")], {"acme:fast", "mistral:magistral"})

    assert not change
    assert change.alerted == ("mistral:magistral",)


def test_a_model_no_longer_offered_is_dropped_without_an_email() -> None:
    change = diff_alerts(["acme:gone"], [_outcome("acme:fast", "pass")], {"acme:fast"})

    assert not change
    assert change.alerted == ()


def test_a_provider_with_nothing_answering_is_called_down() -> None:
    subject, text = _render(
        [], [_outcome("flakyco:a", "fail", 503, "upstream overloaded"), _outcome("flakyco:b", "fail", 503)]
    )

    assert subject == "Otari health on us.otari.example: flakyco is down"
    assert "flakyco: 0 of 2 models answer" in text
    assert "  flakyco:a  HTTP 503 · upstream overloaded" in text
    assert "https://us.otari.example/health-checks" in text


def test_a_provider_with_some_models_failing_names_how_many() -> None:
    subject, text = _render([], [_outcome("acme:fast", "pass"), _outcome("acme:retired", "fail", 404)])

    assert subject.endswith(": 1 model on acme stopped answering")
    assert "acme: 1 of 2 models answer" in text


def test_failures_and_recoveries_share_one_email() -> None:
    subject, text = _render(
        ["acme:fast"],
        [_outcome("acme:fast", "pass"), _outcome("bedrock:claude", "fail", 404), _outcome("bedrock:nova", "pass")],
    )

    assert subject.endswith(": 1 model on bedrock stopped answering; acme is answering again")
    assert text.index("Stopped answering") < text.index("Answering again")
    assert "found 1 model that stopped answering and 1 model that answers again." in text


def test_failures_on_several_providers_name_them() -> None:
    outcomes = [_outcome(f"{p}:m", "fail", 500) for p in ("a", "b", "c", "d", "e")]

    subject, _ = _render([], outcomes)

    assert subject.endswith(": a, b, c and 2 more providers are down")


def test_a_down_provider_leads_the_subject() -> None:
    subject, _ = _render(
        [],
        [
            _outcome("acme:fast", "pass"),
            _outcome("acme:retired", "fail", 404),
            _outcome("zeta:a", "fail", 503),
            _outcome("other:a", "pass"),
            _outcome("other:b", "fail", 500),
        ],
    )

    assert subject.endswith(": zeta is down; models stopped answering on acme and other")


def test_a_long_list_of_models_is_cut_short() -> None:
    outcomes = [_outcome(f"acme:m{i:02}", "fail", 404) for i in range(13)]

    _, text = _render([], outcomes)

    assert "  acme:m09" in text
    assert "acme:m10" not in text
    assert "  and 3 more" in text


def test_an_alert_names_the_deployment_it_is_about() -> None:
    assert deployment_name("https://eu.otari.example/ui/?edge=a") == "eu.otari.example"
    assert deployment_name("") == "this deployment"


def test_a_recovery_says_how_long_the_model_was_out() -> None:
    _, text = _render(
        ["flakyco:a"],
        [_outcome("flakyco:a", "pass")],
        {"flakyco:a": FailureStreak(_AT - timedelta(hours=3), 4)},
    )

    assert "  flakyco:a  failed for 3 hours, 4 runs in a row" in text


def test_the_health_alert_carries_a_machine_readable_event() -> None:
    message = _alert_message(
        ["acme:slow"],
        [
            _outcome("acme:fast", "fail", 404, "gone"),
            _outcome("acme:slow", "pass"),
            _outcome("acme:quick", "pass"),
        ],
        {"acme:slow": FailureStreak(_AT - timedelta(hours=2), 3)},
    )

    event = message.event
    assert event is not None
    assert event["schema"] == "otari.operator_event.v1"
    uuid.UUID(event["event_id"])  # A valid UUID, not merely a string.
    assert event["type"] == "health_change"
    assert event["severity"] == "warning"
    assert event["occurred_at"].endswith("+00:00")
    assert event["deployment"] == _DEPLOYMENT
    assert [entry["selector"] for entry in event["data"]["failing"]] == ["acme:fast"]
    assert event["data"]["failing"][0] == {
        "selector": "acme:fast",
        "provider": "acme",
        "status_code": 404,
        "error": "gone",
    }
    assert [entry["selector"] for entry in event["data"]["recovered"]] == ["acme:slow"]
    assert event["data"]["recovered"][0] == {
        "selector": "acme:slow",
        "provider": "acme",
        "failed_since": (_AT - timedelta(hours=2)).isoformat(),
        "failed_runs": 3,
    }


def test_the_event_and_the_text_cannot_drift_apart() -> None:
    outcomes = [
        _outcome("acme:fast", "fail", 404),
        _outcome("bedrock:nova", "fail"),
        _outcome("acme:slow", "pass"),
    ]
    change = diff_alerts(["acme:slow"], outcomes, {"acme:slow"})
    message = _alert_message(["acme:slow"], outcomes, {"acme:slow": FailureStreak(_AT - timedelta(days=1), 6)})
    event = message.event
    assert event is not None

    in_text = {o.target.selector for o in (*change.failing, *change.recovered)}
    in_event = {entry["selector"] for entry in event["data"]["failing"]} | {
        entry["selector"] for entry in event["data"]["recovered"]
    }
    assert in_event == in_text
    for selector in in_event:
        assert selector in message.text


def test_the_event_id_is_deterministic_across_re_renders_of_one_change() -> None:
    """A failed send is re-rendered by the next run, under a new run id.

    The consumer dedupes retries by event_id, so the two renders of one diff
    must produce the same id: the run id is deliberately not part of the hash.
    """
    outcomes = [_outcome("acme:fast", "fail", 404)]

    first = _alert_message([], outcomes).event
    again = _alert_message([], outcomes).event
    assert first is not None and again is not None
    assert first["event_id"] == again["event_id"]

    other_selectors = _alert_message([], [_outcome("acme:slow", "fail", 404)]).event
    other_deployment = _alert_message([], outcomes, deployment="eu.otari.example").event
    assert other_selectors is not None and other_deployment is not None
    assert other_selectors["event_id"] != first["event_id"]
    assert other_deployment["event_id"] != first["event_id"]


def test_the_event_severity_follows_what_broke() -> None:
    recovery_only = _alert_message(["acme:slow"], [_outcome("acme:slow", "pass")]).event
    partial = _alert_message([], [_outcome("acme:fast", "pass"), _outcome("acme:retired", "fail", 404)]).event
    down = _alert_message([], [_outcome("flakyco:a", "fail", 503), _outcome("flakyco:b", "fail", 503)]).event

    assert recovery_only is not None and partial is not None and down is not None
    assert recovery_only["severity"] == "info"
    assert partial["severity"] == "warning"
    assert down["severity"] == "critical"


def _unavailable(deployment: str = _DEPLOYMENT) -> MailMessage:
    return render_unavailable_alert(
        "acme:retired",
        "model retired upstream",
        deployment=deployment,
        providers_link="https://us.otari.example/admin/hosted-providers",
        health_link="https://us.otari.example/health-checks",
        asset_root=None,
    )


def test_the_unavailable_alert_carries_its_event() -> None:
    message = _unavailable()
    event = message.event
    assert event is not None
    assert event["schema"] == "otari.operator_event.v1"
    uuid.UUID(event["event_id"])
    assert event["type"] == "model_unavailable"
    assert event["severity"] == "warning"
    assert event["occurred_at"].endswith("+00:00")
    assert event["deployment"] == _DEPLOYMENT
    assert event["data"] == {"selector": "acme:retired", "refusal": "model retired upstream"}


def test_the_unavailable_event_id_is_keyed_on_deployment_and_selector() -> None:
    first = _unavailable().event
    again = _unavailable().event
    elsewhere = _unavailable(deployment="eu.otari.example").event

    assert first is not None and again is not None and elsewhere is not None
    assert first["event_id"] == again["event_id"]  # Same inputs, same id.
    assert elsewhere["event_id"] != first["event_id"]

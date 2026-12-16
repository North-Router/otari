"""Which changes a run emails to the alert list, and what the email says."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from email import message_from_string
from email.message import Message
from typing import Literal

from gateway.services.health_checks._alerts import (
    deployment_name,
    diff_alerts,
    render_health_alert,
    render_unavailable_alert,
)
from gateway.services.health_checks._probe import HealthCheckOffering, ProbeOutcome
from gateway.services.health_checks._summary import FailureStreak
from gateway.services.mail import MailEnvelope, MailMessage
from gateway.services.mail.transports import build_mime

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
    failing_streaks: dict[str, FailureStreak] | None = None,
    checked_at: datetime = _AT,
) -> MailMessage:
    change = diff_alerts(alerted, outcomes, {o.target.selector for o in outcomes})
    return render_health_alert(
        change,
        outcomes,
        down_for=down_for or {},
        failing_streaks=failing_streaks or {},
        checked_at=checked_at,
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
        "failed_since": None,  # No streak given, and the event says so rather than guessing.
        "failed_runs": None,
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
        _outcome("acme:fast", "fail", 404, "gone"),
        _outcome("bedrock:nova", "fail", 503, "overloaded"),
        _outcome("acme:slow", "pass"),
    ]
    message = _alert_message(["acme:slow"], outcomes, {"acme:slow": FailureStreak(_AT - timedelta(days=1), 6)})
    event = message.event
    assert event is not None

    failing = event["data"]["failing"]
    recovered = event["data"]["recovered"]
    assert {entry["selector"] for entry in failing} == {"acme:fast", "bedrock:nova"}
    assert {entry["selector"] for entry in recovered} == {"acme:slow"}
    for entry in failing:
        assert entry["selector"] in message.text
        assert f"HTTP {entry['status_code']}" in message.text
        assert entry["error"] in message.text
    for entry in recovered:
        assert entry["selector"] in message.text
        assert f"{entry['failed_runs']} runs in a row" in message.text


def test_the_event_id_is_deterministic_across_re_renders_of_one_change() -> None:
    """A failed send is re-rendered by the next run, under a new run id.

    The consumer dedupes retries by event_id, so the two renders of one diff
    must produce the same id: the hash anchors on the streak start, which the
    retries of one outage share, and leaves out both the run id and
    failed_runs, which move across retries. The second render is at a later
    clock time to prove the clock does not leak into the anchor.
    """
    outcomes = [_outcome("acme:fast", "fail", 404)]
    streaks = {"acme:fast": FailureStreak(_AT - timedelta(hours=1), 1)}

    first = _alert_message([], outcomes, failing_streaks=streaks).event
    again = _alert_message([], outcomes, failing_streaks=streaks, checked_at=_AT + timedelta(minutes=5)).event
    assert first is not None and again is not None
    assert first["event_id"] == again["event_id"]

    other_selectors = _alert_message([], [_outcome("acme:slow", "fail", 404)]).event
    other_deployment = _alert_message([], outcomes, deployment="eu.otari.example").event
    assert other_selectors is not None and other_deployment is not None
    assert other_selectors["event_id"] != first["event_id"]
    assert other_deployment["event_id"] != first["event_id"]


def test_a_retry_of_one_outage_keeps_one_event_id() -> None:
    """The next run re-renders the same failure with a longer streak.

    Same streak start, one more failed run: still the one outage, so the same
    event_id, and the consumer drops the re-send as a retry.
    """
    outcomes = [_outcome("acme:fast", "fail", 404)]
    since = _AT - timedelta(hours=2)

    first = _alert_message([], outcomes, failing_streaks={"acme:fast": FailureStreak(since, 1)}).event
    again = _alert_message([], outcomes, failing_streaks={"acme:fast": FailureStreak(since, 3)}).event

    assert first is not None and again is not None
    assert first["data"]["failing"][0]["failed_runs"] == 1
    assert again["data"]["failing"][0]["failed_runs"] == 3
    assert first["event_id"] == again["event_id"]


def test_a_flapping_model_gets_a_new_event_id_for_each_outage() -> None:
    """Fail, recover, fail again: two outages, so two ids.

    The streak start is what tells them apart: the second failure starts a new
    streak with a new start, where a hash of the selectors alone gave both
    outages one id and let a dedupe-by-id consumer drop the second, real one.
    """
    failing = [_outcome("acme:fast", "fail", 404)]

    first = _alert_message([], failing, failing_streaks={"acme:fast": FailureStreak(_AT - timedelta(hours=3), 1)}).event
    recovery = _alert_message(
        ["acme:fast"], [_outcome("acme:fast", "pass")], {"acme:fast": FailureStreak(_AT - timedelta(hours=3), 1)}
    ).event
    again = _alert_message([], failing, failing_streaks={"acme:fast": FailureStreak(_AT - timedelta(hours=1), 1)}).event

    assert first is not None and recovery is not None and again is not None
    assert [entry["selector"] for entry in recovery["data"]["recovered"]] == ["acme:fast"]
    assert first["event_id"] != again["event_id"]


def test_a_recovery_with_no_readable_streak_never_collides_with_another() -> None:
    """A recovery re-render reads no streak: the pass that began it ended the streak it recovers from.

    Hashing that as a fixed ``[selector, null]`` anchor would give two distinct
    such recoveries of one selector one id, and a dedupe-by-id consumer would
    drop the second, real one. Anchoring on the render time instead makes the
    renders differ: a duplicate alarm, the safe direction.
    """
    outcomes = [_outcome("acme:fast", "pass")]

    first = _alert_message(["acme:fast"], outcomes).event
    again = _alert_message(["acme:fast"], outcomes, checked_at=_AT + timedelta(minutes=5)).event

    assert first is not None and again is not None
    # The data shape is unchanged: no streak read means failed_since stays null.
    assert first["data"]["recovered"][0]["failed_since"] is None
    assert first["event_id"] != again["event_id"]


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


def test_each_unavailable_event_gets_its_own_id() -> None:
    """A model switched off, re-enabled, and refused again weeks later is a new event.

    Nothing re-renders this alert, so a deterministic id would carry no dedupe
    benefit: a dedupe-by-id consumer would only drop the second, real refusal.
    """
    first = _unavailable().event
    again = _unavailable().event

    assert first is not None and again is not None
    assert first["event_id"] != again["event_id"]
    uuid.UUID(first["event_id"])
    uuid.UUID(again["event_id"])


def test_the_event_survives_the_wire_end_to_end() -> None:
    """Render, assemble, serialize, reparse: the attached JSON is exactly the event.

    Pins that everything in the event's data is JSON-serializable end to end,
    not merely comparable as a Python dict.
    """
    message = _alert_message(
        ["acme:slow"],
        [
            _outcome("acme:fast", "fail", 404, "gone"),
            _outcome("acme:slow", "pass"),
        ],
        {"acme:slow": FailureStreak(_AT - timedelta(hours=2), 3)},
        failing_streaks={"acme:fast": FailureStreak(_AT - timedelta(minutes=30), 1)},
    )
    envelope = MailEnvelope(
        to="ops@example.com",
        sender_email="otari@example.com",
        sender_name="Otari",
        message=message,
    )

    reparsed = message_from_string(build_mime(envelope).as_string())

    parts = reparsed.get_payload()
    assert isinstance(parts, list)
    (attachment,) = [
        part for part in parts if isinstance(part, Message) and part.get_content_type() == "application/json"
    ]
    payload = attachment.get_payload(decode=True)
    assert isinstance(payload, bytes)
    assert json.loads(payload.decode("utf-8")) == message.event

"""Which offerings take a data location: a hosted provider's, a pinned region's, a config
instance's own, and nothing else's."""

from gateway.services.merged_catalog_service import DataLocations

LOCATIONS = DataLocations(
    hosted={"berlin": ("DE", "US"), "legacy@eu": ("DE",)},
    regions={"berlin@virginia": ("US",)},
)

DECLARED = DataLocations(hosted={}, regions={}, deployment={"home_lab": ("CA",)})


def test_a_hosted_offering_is_its_providers() -> None:
    assert LOCATIONS.of("berlin", "hosted") == ["DE", "US"]
    assert LOCATIONS.of("legacy@eu", "hosted") == ["DE"]


def test_an_offering_pinned_to_a_region_is_that_regions_whichever_key_the_catalog_names() -> None:
    assert LOCATIONS.of("berlin@virginia", "hosted") == ["US"]
    assert LOCATIONS.of("berlin@virginia", "organization") == ["US"]


def test_an_instance_nothing_hosted_declares_takes_no_location() -> None:
    # An organization's key or a ``providers:`` instance that shares a hosted provider's name is not that provider.
    assert LOCATIONS.of("berlin", "organization") == []
    assert LOCATIONS.of("berlin", "deployment") == []
    assert LOCATIONS.of("legacy@eu", "organization") == []
    assert LOCATIONS.of("nebius", "hosted") == []


def test_a_providers_instance_named_like_a_region_takes_no_location() -> None:
    assert LOCATIONS.of("berlin@virginia", "deployment") == []


def test_a_config_instance_takes_the_location_its_own_entry_declares() -> None:
    assert DECLARED.of("home_lab", "deployment") == ["CA"]


def test_a_config_instance_that_declares_no_location_takes_none() -> None:
    assert DECLARED.of("other_box", "deployment") == []
    # The deployment's declaration never leaks into the hosted or organization branches.
    assert DECLARED.of("home_lab", "hosted") == []
    assert DECLARED.of("home_lab", "organization") == []
